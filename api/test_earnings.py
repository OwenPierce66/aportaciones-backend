"""Saldo de los perfiles: lo que les toca de lo que otras personas les pagan, y cómo se les paga."""
from datetime import timedelta
from unittest import mock

import stripe
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import account, blocks, earnings, google_play as gp
from api import models as ms
from api import subscriptions
from api.test_subscriptions import WEBHOOK_SECRET, signed_webhook, stripe_sub

User = get_user_model()
CLABE = "032180000118359719"


def invoice(intent, *, livemode=True, days_ago=0, paid=True):
    moment = int((timezone.now() - timedelta(days=days_ago)).timestamp())
    return {
        "id": f"in_{intent}", "livemode": livemode, "created": moment, "status_transitions": {"paid_at": moment},
        "payments": {"data": [{"status": "paid" if paid else "open", "payment": {"type": "payment_intent", "payment_intent": intent}}]},
    }


def charge(amount=1600, fee=358, currency="mxn", settled=None, refunded=0, balance=True):
    settled = amount if settled is None else settled
    return {"latest_charge": {
        "amount": amount, "currency": currency, "amount_refunded": refunded,
        "balance_transaction": {"amount": settled, "fee": fee, "net": settled - fee, "currency": "mxn"} if balance else "txn_x",
    }}


@override_settings(
    STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET=WEBHOOK_SECRET, SUBSCRIPTION_MXN_PER_USD="16",
    PROFILE_COMMISSION_PERCENT="10", PAYOUT_MIN_MXN="200", EARNINGS_HOLD_DAYS_STRIPE=14, EARNINGS_HOLD_DAYS_PLAY=45,
    GOOGLE_PLAY_FEE_PERCENT="15", EARNINGS_START_DATE="2020-01-01", EARNINGS_COUNT_TEST_CHARGES=False,
)
class EarningsBase(TestCase):
    def setUp(self):
        cache.clear()
        self.ana = User.objects.create_user(email="ana@example.com", password="test-password", username="ana")
        self.luis = User.objects.create_user(email="luis@example.com", password="test-password", username="luis")
        self.admin = User.objects.create_superuser(email="admin@example.com", password="test-password", username="jefe")
        self.client = APIClient()
        self.client.force_authenticate(self.luis)
        patcher = mock.patch("api.subscriptions.stripe")
        self.stripe = patcher.start()
        self.addCleanup(patcher.stop)
        self.intents = {}
        self.stripe.PaymentIntent.retrieve.side_effect = lambda intent, **_: self.intents[intent]

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def gift(self, subscriber=None, recipient=None, sub_id="sub_1", **extra):
        return ms.Subscription.objects.create(**{
            "subscriber": subscriber or self.ana, "recipient": recipient or self.luis, "amount_cents": 1600,
            "currency": "mxn", "status": "active", "stripe_subscription_id": sub_id,
            "current_period_end": timezone.now() + timedelta(days=20), **extra,
        })

    def stripe_charges(self, *pairs):
        """(factura, cargo)... como los devuelve Stripe."""
        self.stripe.Invoice.list.return_value = {"data": [item for item, _ in pairs]}
        for item, paid in pairs:
            self.intents[item["payments"]["data"][0]["payment"]["payment_intent"]] = paid

    def earn(self, cents, *, user=None, days_ago=30, reference=None, **extra):
        """Un cobro ya registrado, de `cents` para el perfil."""
        moment = timezone.now() - timedelta(days=days_ago)
        return ms.ProfileEarning.objects.create(**{
            "user": user or self.luis, "payer": self.ana, "provider": "stripe",
            "reference": reference or f"pi_{ms.ProfileEarning.objects.count()}", "gross_cents": cents, "currency": "mxn",
            "gross_mxn_cents": cents, "fee_cents": 0, "commission_cents": 0, "net_cents": cents,
            "charged_at": moment, "available_at": moment + timedelta(days=14), **extra,
        })

    def summary(self, user=None):
        response = self.as_user(user or self.luis).get(reverse("earnings"))
        self.assertEqual(response.status_code, 200)
        return response.data


class StripeEarningsTests(EarningsBase):
    def test_a_charge_leaves_the_rest_after_stripe_and_the_commission(self):
        self.stripe_charges((invoice("pi_1"), charge(amount=1600, fee=358)))
        earnings.sync_stripe(self.gift())
        earning = ms.ProfileEarning.objects.get()
        self.assertEqual((earning.user, earning.payer), (self.luis, self.ana))
        self.assertEqual((earning.gross_mxn_cents, earning.fee_cents), (1600, 358))
        # 10 % de lo que queda (12.42): 1.24 de comisión y 11.18 para el perfil.
        self.assertEqual((earning.commission_cents, earning.net_cents), (124, 1118))
        self.assertEqual(
            self.stripe.Invoice.list.call_args.kwargs,
            {"api_key": "sk_test_x", "subscription": "sub_1", "status": "paid", "limit": 12, "expand": ["data.payments"]},
        )

    def test_each_renewal_counts_once(self):
        local = self.gift()
        first = (invoice("pi_1", days_ago=31), charge())
        self.stripe_charges(first)
        earnings.sync_stripe(local)
        earnings.sync_stripe(local)
        self.stripe_charges((invoice("pi_2"), charge()), first)
        earnings.sync_stripe(local)
        self.assertEqual(set(ms.ProfileEarning.objects.values_list("reference", flat=True)), {"pi_1", "pi_2"})

    def test_dollars_use_what_stripe_settled_in_pesos(self):
        self.stripe_charges((invoice("pi_1"), charge(amount=500, currency="usd", settled=9100, fee=700)))
        earnings.sync_stripe(self.gift(currency="usd", amount_cents=500))
        earning = ms.ProfileEarning.objects.get()
        self.assertEqual((earning.gross_cents, earning.currency), (500, "usd"))
        self.assertEqual((earning.gross_mxn_cents, earning.commission_cents, earning.net_cents), (9100, 840, 7560))

    def test_what_does_not_give_balance(self):
        self.stripe_charges((invoice("pi_1"), charge()))
        earnings.sync_stripe(self.gift(subscriber=self.luis))  # La que paga para sí.
        self.stripe.Invoice.list.assert_not_called()

        local = self.gift(sub_id="sub_2")
        for item, paid in (
            (invoice("pi_test", livemode=False), charge()),
            (invoice("pi_open", paid=False), charge()),
            (invoice("pi_unsettled"), charge(balance=False)),
        ):
            self.stripe_charges((item, paid))
            earnings.sync_stripe(local)
        with override_settings(EARNINGS_START_DATE="2999-01-01"):
            self.stripe_charges((invoice("pi_old"), charge()))
            earnings.sync_stripe(local)
        self.assertFalse(ms.ProfileEarning.objects.exists())

        # El que no estaba asentado se registra después; el de prueba, solo en desarrollo.
        self.stripe_charges((invoice("pi_unsettled"), charge()))
        earnings.sync_stripe(local)
        with override_settings(EARNINGS_COUNT_TEST_CHARGES=True):
            self.stripe_charges((invoice("pi_test", livemode=False), charge()))
            earnings.sync_stripe(local)
        self.assertEqual(ms.ProfileEarning.objects.count(), 2)

    def test_a_webhook_records_the_charge_and_a_failure_does_not_break_it(self):
        local = self.gift(status="pending")
        self.stripe.Subscription.retrieve.return_value = stripe_sub()
        event = {
            "id": "evt_1", "object": "event", "type": "customer.subscription.updated",
            "data": {"object": {"id": "sub_1", "object": "subscription", "metadata": {}}},
        }
        self.stripe.Invoice.list.side_effect = stripe.APIConnectionError("sin red")
        self.assertEqual(signed_webhook(self.client, event).status_code, 200)
        local.refresh_from_db()
        self.assertEqual(local.status, "active")
        self.assertFalse(ms.ProfileEarning.objects.exists())

        self.stripe.Invoice.list.side_effect = None
        self.stripe_charges((invoice("pi_1"), charge()))
        paid = {
            "id": "evt_2", "object": "event", "type": "invoice.paid",
            "data": {"object": {
                "id": "in_1", "object": "invoice", "parent": {"subscription_details": {"subscription": "sub_1"}},
            }},
        }
        for _ in range(2):
            self.assertEqual(signed_webhook(self.client, paid).status_code, 200)
        self.assertEqual(ms.ProfileEarning.objects.count(), 1)

    def test_refunds_and_disputes_take_it_back(self):
        self.stripe_charges((invoice("pi_1"), charge()))
        earnings.sync_stripe(self.gift())
        net = ms.ProfileEarning.objects.get().net_cents

        def event(kind, **extra):
            return {"id": f"evt_{kind}", "object": "event", "type": f"charge.{kind}", "data": {"object": {
                "id": "obj_1", "object": "charge", "payment_intent": "pi_1", **extra,
            }}}

        def pending():
            return earnings.balance(self.luis)["pending"]

        self.assertEqual(pending(), net)
        self.intents["pi_1"] = charge(refunded=800)
        signed_webhook(self.client, event("refunded"))
        self.assertEqual(pending(), net - 559)  # La mitad.
        self.stripe.Dispute.retrieve.return_value = {"status": "needs_response"}
        signed_webhook(self.client, event("dispute.created"))
        self.assertEqual(pending(), 0)
        self.stripe.Dispute.retrieve.return_value = {"status": "won"}
        signed_webhook(self.client, event("dispute.closed"))
        self.assertEqual(pending(), net - 559)
        self.intents["pi_1"] = charge(refunded=1600)
        signed_webhook(self.client, event("refunded"))
        self.assertEqual(pending(), 0)
        self.assertEqual(self.summary()["items"][0]["status"], "refunded")

    def test_opening_the_balance_finds_charges_that_were_not_notified(self):
        self.gift()
        self.gift(recipient=self.luis, subscriber=self.luis, sub_id="sub_mia")
        self.stripe_charges((invoice("pi_1", days_ago=1), charge()))
        self.assertEqual(self.summary()["pending_mxn"], "11.18")
        self.summary()  # No vuelve a preguntar enseguida.
        self.assertEqual(self.stripe.Invoice.list.call_count, 1)

    def test_paying_oneself_or_a_petition_gives_no_balance(self):
        task = ms.Task.objects.create(user=self.luis, title="Petición", pch="peticiones")
        ms.PetitionSupport.objects.create(task=task, supporter=self.ana, amount_cents=10000, currency="mxn", status="paid")
        self.assertEqual(self.summary()["pending_mxn"], "0.00")
        self.assertEqual(self.summary()["available_mxn"], "0.00")


class PlayEarningsTests(EarningsBase):
    def play_gift(self, **extra):
        return self.gift(
            sub_id="", provider="google_play", play_product_id="regalo_mes_29", amount_cents=2900, status="pending",
            current_period_end=None, **extra,
        )

    def apply(self, local, token="t1", **data):
        with mock.patch("api.google_play._acknowledge"):
            return gp._apply_gift(local, {"purchaseState": gp.PRODUCT_PURCHASED, "orderId": f"GPA.{token}", **data}, token)

    def test_a_gift_month_leaves_the_rest_after_google_and_the_commission(self):
        local = self.play_gift()
        self.apply(local)
        self.apply(local)  # La notificación y la confirmación de la app llegan las dos.
        earning = ms.ProfileEarning.objects.get()
        self.assertEqual((earning.gross_mxn_cents, earning.fee_cents), (2900, 435))
        self.assertEqual((earning.commission_cents, earning.net_cents), (247, 2218))
        self.assertEqual((earning.available_at - earning.charged_at).days, 45)

    def test_test_and_promo_purchases_do_not_count(self):
        self.apply(self.play_gift(), token="prueba", purchaseType=0)
        self.apply(self.play_gift(), token="promo", purchaseType=1)
        self.assertFalse(ms.ProfileEarning.objects.exists())
        self.assertEqual(ms.Subscription.objects.filter(status="active").count(), 2)

    def test_a_pending_payment_counts_until_it_is_paid(self):
        local = self.play_gift()
        with mock.patch("api.google_play._acknowledge"):
            gp._apply_gift(local, {"purchaseState": gp.PRODUCT_PENDING}, "t1")
        self.assertFalse(ms.ProfileEarning.objects.exists())
        self.apply(local)
        self.assertEqual(ms.ProfileEarning.objects.count(), 1)

    def test_a_refund_takes_it_back(self):
        self.apply(self.play_gift())
        gp.handle_voided("t1")
        self.assertEqual(earnings.balance(self.luis)["pending"], 0)


class BalanceTests(EarningsBase):
    def test_a_charge_waits_before_it_can_be_requested(self):
        self.earn(30000, days_ago=13)
        data = self.summary()
        self.assertEqual((data["available_mxn"], data["pending_mxn"]), ("0.00", "300.00"))
        self.assertIsNotNone(data["next_release"])
        self.assertFalse(data["can_request"])
        ms.ProfileEarning.objects.update(available_at=timezone.now() - timedelta(minutes=1))
        data = self.summary()
        self.assertEqual((data["available_mxn"], data["pending_mxn"]), ("300.00", "0.00"))
        self.assertIsNone(data["next_release"])
        self.assertTrue(data["can_request"])
        self.assertEqual((data["commission_percent"], data["min_payout_mxn"]), ("10", "200.00"))

    def test_each_person_sees_only_their_own(self):
        self.earn(30000)
        self.assertEqual(self.summary(self.ana)["items"], [])
        self.assertEqual(self.summary()["items"][0]["payer"]["username"], "ana")
        self.assertEqual(APIClient().get(reverse("earnings")).status_code, 401)

    def test_a_blocked_payer_is_not_named(self):
        self.earn(30000)
        blocks.block(self.luis, self.ana)
        data = self.summary()
        self.assertIsNone(data["items"][0]["payer"])
        self.assertEqual(data["available_mxn"], "300.00")

    def test_if_who_paid_deletes_the_account_the_balance_stays(self):
        local = self.gift()
        self.earn(30000, subscription=local)
        with mock.patch("api.account._in_background"):
            account.erase_account(self.ana)
        data = self.summary()
        self.assertEqual(data["available_mxn"], "300.00")
        self.assertIsNone(data["items"][0]["payer"])

    def test_the_gift_sheet_knows_the_commission(self):
        response = self.client.get(reverse("subscription-status", args=[self.ana.pk]))
        self.assertEqual(response.data["commission_percent"], "10")

    def test_the_terms_say_the_same_numbers(self):
        body = APIClient().get(reverse("terms-page")).content.decode()
        for text in ("comisión de 10 %", "$200 disponibles", "14 días después", "y 45 si fue con Google Play"):
            self.assertIn(text, body)


class ClabeTests(TestCase):
    def test_check_digit(self):
        self.assertTrue(earnings.valid_clabe(CLABE))
        for bad in ("", "03218000011835971", "032180000118359718", "0321800001183597190", "03218000011835971a", "٠" * 18):
            self.assertFalse(earnings.valid_clabe(bad), bad)
        # Dos números cambiados de lugar casi siempre se notan.
        self.assertFalse(earnings.valid_clabe("302180000118359719"))


class PayoutTests(EarningsBase):
    BODY = {"holder_name": "Luis  Pérez López", "clabe": "0321 8000 0118 3597 19", "is_adult": True, "data_consent": True}

    def request(self, user=None, **changes):
        body = {key: value for key, value in {**self.BODY, **changes}.items() if value is not None}
        return self.as_user(user or self.luis).post(reverse("payout-request"), body, format="json")

    def review(self, payout, user=None, **body):
        return self.as_user(user or self.admin).patch(reverse("admin-payout-review", args=[payout.pk]), body, format="json")

    def test_requests_the_whole_balance_once(self):
        self.earn(30000)
        self.earn(5000, days_ago=1)  # Aún no se libera.
        response = self.request()
        self.assertEqual(response.status_code, 201, response.data)
        payout = ms.EarningPayout.objects.get()
        self.assertEqual((payout.amount_cents, payout.status), (30000, "requested"))
        self.assertEqual((payout.holder_name, payout.clabe), ("Luis Pérez López", CLABE))
        self.assertEqual(response.data["available_mxn"], "0.00")
        self.assertFalse(response.data["can_request"])
        # A la persona nunca se le devuelve su CLABE completa.
        self.assertNotIn(CLABE, str(response.data))
        self.assertEqual(response.data["payouts"][0]["clabe_last4"], "9719")

        self.earn(30000)
        self.assertEqual(self.request().status_code, 400)
        self.assertEqual(ms.EarningPayout.objects.count(), 1)
        notice = ms.Notification.objects.get(notification_type="payout_requested")
        self.assertEqual(notice.recipient, self.admin)
        self.assertNotIn(CLABE, str(notice.data))

    def test_needs_the_minimum_adulthood_consent_and_a_valid_account(self):
        self.earn(19999)
        self.assertIn("$200.00", self.request().data["detail"])
        self.earn(1)
        for changes, field in (
            ({"is_adult": None}, "is_adult"),
            ({"is_adult": "true"}, "is_adult"),
            ({"data_consent": False}, "data_consent"),
            ({"holder_name": "Lu"}, "holder_name"),
            ({"clabe": "032180000118359718"}, "clabe"),
            ({"holder_name": None, "clabe": None, "reuse_account": True}, "clabe"),
        ):
            response = self.request(**changes)
            self.assertEqual(response.status_code, 400, changes)
            self.assertIn(field, response.data)
        self.assertFalse(ms.EarningPayout.objects.exists())
        self.assertEqual(self.request().status_code, 201)

    def test_canceling_returns_the_balance(self):
        self.earn(30000)
        self.request()
        payout = ms.EarningPayout.objects.get()
        url = reverse("payout-cancel", args=[payout.pk])
        self.assertEqual(self.as_user(self.ana).delete(url).status_code, 404)
        response = self.client.delete(url)
        self.assertEqual(response.data["available_mxn"], "300.00")
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.assertEqual(self.review(payout, status="paid", reference="X1").status_code, 400)

    def test_only_superadmins_see_and_review_payouts(self):
        self.earn(30000)
        self.request()
        payout = ms.EarningPayout.objects.get()
        staff = User.objects.create_user(email="staff@example.com", password="x", username="staff", is_staff=True)
        for user in (self.luis, staff):
            self.assertEqual(self.as_user(user).get(reverse("admin-payouts")).status_code, 403)
            self.assertEqual(self.review(payout, user, status="paid", reference="X1").status_code, 403)
        listed = self.as_user(self.admin).get(reverse("admin-payouts"), {"status": "requested"}).data["results"]
        self.assertEqual((listed[0]["clabe"], listed[0]["user"]["username"], listed[0]["amount_mxn"]), (CLABE, "luis", "300.00"))

    def test_paying_it(self):
        self.earn(30000)
        self.request()
        payout = ms.EarningPayout.objects.get()
        self.assertEqual(self.review(payout, status="paid").status_code, 400)  # Falta la clave de rastreo.
        self.assertEqual(self.review(payout, status="algo").status_code, 400)
        response = self.review(payout, status="paid", reference=" MBAN0100 ")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.review(payout, status="paid", reference="otra vez").status_code, 400)
        payout.refresh_from_db()
        self.assertEqual((payout.status, payout.reference, payout.reviewed_by), ("paid", "MBAN0100", self.admin))
        data = self.summary()
        self.assertEqual((data["available_mxn"], data["paid_mxn"]), ("0.00", "300.00"))
        notice = ms.Notification.objects.get(recipient=self.luis, notification_type="payout_paid")
        self.assertIn("$300.00", notice.data["text"])

        # La siguiente vez no hay que escribir la cuenta.
        self.earn(25000)
        self.assertEqual(self.summary()["last_account"], {"holder_name": "Luis Pérez López", "clabe_last4": "9719"})
        again = self.request(holder_name=None, clabe=None, reuse_account=True)
        self.assertEqual(again.status_code, 201, again.data)
        self.assertEqual(ms.EarningPayout.objects.first().clabe, CLABE)

    def test_rejecting_returns_the_balance_and_says_why(self):
        self.earn(30000)
        self.request()
        payout = ms.EarningPayout.objects.get()
        self.assertEqual(self.review(payout, status="rejected").status_code, 400)
        self.assertEqual(self.review(payout, status="rejected", note="La cuenta no existe").status_code, 200)
        data = self.summary()
        self.assertEqual(data["available_mxn"], "300.00")
        self.assertEqual(data["payouts"][0]["note"], "La cuenta no existe")
        # La cuenta que falló no se vuelve a ofrecer.
        self.assertIsNone(data["last_account"])
        self.assertIn("La cuenta no existe", ms.Notification.objects.get(notification_type="payout_rejected").data["text"])

    def test_a_refund_after_requesting_it_is_noticed_before_paying(self):
        self.earn(10000)
        refunded = self.earn(20000)
        self.request()
        payout = ms.EarningPayout.objects.get()
        ms.ProfileEarning.objects.filter(pk=refunded.pk).update(refunded_cents=20000)
        response = self.review(payout, status="paid", reference="X1")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["code"], "negative_balance")
        self.assertIn("-$200.00", response.data["detail"])
        self.assertEqual(self.review(payout, status="rejected", note="Hubo un reembolso").status_code, 200)
        self.assertEqual(self.summary()["available_mxn"], "100.00")

    def test_a_refund_after_paying_is_taken_from_what_comes_next(self):
        first = self.earn(30000)
        self.request()
        self.review(ms.EarningPayout.objects.get(), status="paid", reference="X1")
        ms.ProfileEarning.objects.filter(pk=first.pk).update(refunded_cents=30000)
        self.assertEqual(self.summary()["available_mxn"], "-300.00")
        self.assertFalse(self.summary()["can_request"])
        self.earn(60000)
        self.assertEqual(self.summary()["available_mxn"], "300.00")

    def test_deleting_the_account_keeps_only_what_accounting_needs(self):
        self.earn(90000)
        self.request()
        paid = ms.EarningPayout.objects.get()
        self.review(paid, status="paid", reference="X1")
        self.earn(30000)
        self.request()
        rejected = ms.EarningPayout.objects.filter(status="requested").get()
        self.review(rejected, status="rejected", note="x")
        self.request()
        requested = ms.EarningPayout.objects.filter(status="requested").get()
        with mock.patch("api.account._in_background"):
            account.erase_account(self.luis)

        paid.refresh_from_db()
        self.assertEqual((paid.user, paid.clabe, paid.amount_cents, paid.holder_name), (None, "", 90000, "Luis Pérez López"))
        self.assertFalse(ms.EarningPayout.objects.filter(pk=rejected.pk).exists())
        self.assertFalse(ms.ProfileEarning.objects.exists())
        # Lo que dejó pedido se paga, y entonces se borra su cuenta de banco.
        requested.refresh_from_db()
        self.assertEqual(requested.clabe, CLABE)
        response = self.review(requested, status="paid", reference="X2")
        self.assertEqual(response.status_code, 200, response.data)
        requested.refresh_from_db()
        self.assertEqual((requested.status, requested.clabe), ("paid", ""))
