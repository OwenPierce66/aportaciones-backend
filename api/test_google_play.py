import base64
import json
from datetime import timedelta
from unittest import mock
from urllib.parse import unquote

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import google_play as gp
from api import models as ms
from api.subscriptions import end_billing

User = get_user_model()

PACKAGE = "com.aportaciones.app"
RTDN_TOKEN = "secreto-rtdn"


def google_time(days):
    moment = timezone.now() + timedelta(days=days)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FakeResponse:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.content = json.dumps(body).encode() if body is not None else b""
        self.text = self.content.decode()
        self._body = body

    def json(self):
        return self._body


class FakePlay:
    """Google Play Developer API de mentira: guarda compras y anota cada llamada."""

    def __init__(self):
        self.subscriptions = {}
        self.products = {}
        self.calls = []

    def subscription(self, token, *, local=None, user=None, plan="mensual-49", state="SUBSCRIPTION_STATE_ACTIVE",
                     days=30, auto_renew=True, ack="ACKNOWLEDGEMENT_STATE_PENDING", linked=None):
        ids = {}
        if local is not None:
            ids = {
                "obfuscatedExternalProfileId": str(local.pk),
                "obfuscatedExternalAccountId": gp.account_id_for(user or local.subscriber),
            }
        self.subscriptions[token] = {
            "subscriptionState": state,
            "acknowledgementState": ack,
            "externalAccountIdentifiers": ids,
            "linkedPurchaseToken": linked,
            "lineItems": [{
                "productId": gp.SUBSCRIPTION_PRODUCT,
                "expiryTime": google_time(days),
                "autoRenewingPlan": {"autoRenewEnabled": auto_renew},
                "offerDetails": {"basePlanId": plan},
                "latestSuccessfulOrderId": "GPA.1234",
            }],
        }

    def product(self, product_id, token, *, local, user, state=gp.PRODUCT_PURCHASED, ack=0):
        self.products[(product_id, token)] = {
            "purchaseState": state,
            "acknowledgementState": ack,
            "consumptionState": 0,
            "orderId": "GPA.5678",
            "obfuscatedExternalProfileId": str(local.pk),
            "obfuscatedExternalAccountId": gp.account_id_for(user),
        }

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.split(f"/applications/{PACKAGE}/", 1)[1]
        self.calls.append((method, unquote(path)))
        parts = path.split("/")
        if method == "GET" and parts[1] == "subscriptionsv2":
            body = self.subscriptions.get(unquote(parts[3]))
        elif method == "GET" and parts[1] == "products":
            body = self.products.get((unquote(parts[2]), unquote(parts[4])))
        else:
            return FakeResponse(204)
        return FakeResponse(200, body) if body is not None else FakeResponse(410, {"error": "gone"})

    def acknowledged(self):
        return [path for method, path in self.calls if path.endswith(":acknowledge")]


@override_settings(
    GOOGLE_PLAY_PACKAGE_NAME=PACKAGE,
    GOOGLE_PLAY_SERVICE_ACCOUNT_JSON='{"client_email": "x@y.iam.gserviceaccount.com", "private_key": "k"}',
    GOOGLE_PLAY_RTDN_TOKEN=RTDN_TOKEN,
    STRIPE_SECRET_KEY="",
)
class GooglePlayTests(TestCase):
    def setUp(self):
        self.ana = User.objects.create_user(email="ana@example.com", password="x", username="ana")
        self.luis = User.objects.create_user(email="luis@example.com", password="x", username="luis")
        self.petition = ms.Task.objects.create(user=self.luis, title="Más parques", pch="peticiones")
        self.client = APIClient()
        self.client.force_authenticate(self.ana)

        self.play = FakePlay()
        for target, value in (
            ("api.google_play._access_token", mock.Mock(return_value="token-de-acceso")),
            ("api.google_play.requests.request", self.play.request),
        ):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    # ── ayudas ──
    def start(self, tier, recipient=None):
        body = {"tier": tier}
        if recipient:
            body["recipient_id"] = str(recipient.pk)
        return self.client.post(reverse("play-subscription-start"), body, format="json")

    def confirm(self, local_id, token):
        return self.client.post(
            reverse("play-subscription-confirm", kwargs={"pk": local_id}), {"purchase_token": token}, format="json",
        )

    def notify(self, message, token=RTDN_TOKEN):
        data = base64.b64encode(json.dumps({"packageName": PACKAGE, **message}).encode()).decode()
        return self.client.post(
            f"{reverse('play-notifications')}?token={token}",
            data=json.dumps({"message": {"data": data, "messageId": "1"}, "subscription": "x"}),
            content_type="application/json",
        )

    def profile(self, user):
        return ms.Profile.objects.get_or_create(user=user)[0]

    # ── suscripción para uno mismo ──
    def test_own_subscription_uses_the_monthly_plan_of_the_chosen_tier(self):
        response = self.start(49)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["product_id"], "suscripcion_mensual")
        self.assertEqual(response.data["base_plan_id"], "mensual-49")
        self.assertEqual(response.data["obfuscated_account_id"], gp.account_id_for(self.ana))
        local = ms.Subscription.objects.get(pk=response.data["obfuscated_profile_id"])
        self.assertEqual((local.provider, local.amount_cents, local.currency), ("google_play", 4900, "mxn"))
        self.assertTrue(local.auto_renew)
        self.assertEqual(local.status, "pending")

    def test_only_the_fixed_tiers_exist(self):
        self.assertEqual(self.start(30).status_code, 400)
        self.assertEqual(self.start(20).status_code, 400)
        self.assertEqual(self.client.post(reverse("play-subscription-start"), {}, format="json").status_code, 400)

    @override_settings(GOOGLE_PLAY_SERVICE_ACCOUNT_JSON="", GOOGLE_PLAY_SERVICE_ACCOUNT_FILE="")
    def test_without_the_service_account_play_is_unavailable(self):
        self.assertEqual(self.start(29).status_code, 503)
        self.assertFalse(self.client.get(reverse("subscription-list")).data["play_enabled"])

    def test_verified_subscription_turns_the_badge_on_and_is_acknowledged(self):
        local_id = self.start(49).data["obfuscated_profile_id"]
        local = ms.Subscription.objects.get(pk=local_id)
        self.play.subscription("tok-1", local=local)

        response = self.confirm(local_id, "tok-1")

        self.assertEqual(response.status_code, 200)
        local.refresh_from_db()
        self.assertTrue(local.is_active)
        self.assertEqual(local.play_purchase_token, "tok-1")
        self.assertEqual(local.play_order_id, "GPA.1234")
        self.assertTrue(self.profile(self.ana).subscriptionActive)
        self.assertEqual(self.play.acknowledged(), ["purchases/subscriptions/suscripcion_mensual/tokens/tok-1:acknowledge"])
        self.assertIn("sku=suscripcion_mensual", response.data["subscription"]["manage_url"])

    def test_a_purchase_made_for_another_record_is_rejected(self):
        first = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=first)
        first.status = "canceled"
        first.save()
        second_id = self.start(29).data["obfuscated_profile_id"]

        response = self.confirm(second_id, "tok-1")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(ms.Subscription.objects.get(pk=second_id).is_active)
        self.assertFalse(self.profile(self.ana).subscriptionActive)

    def test_a_purchase_of_another_person_is_rejected(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local, user=self.luis)
        self.assertEqual(self.confirm(local.pk, "tok-1").status_code, 400)

    def test_the_same_purchase_cannot_activate_two_records(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.assertEqual(self.confirm(local.pk, "tok-1").status_code, 200)
        support_id = self.client.post(
            reverse("play-support-start", kwargs={"task_id": self.petition.id}), {"tier": 20}, format="json",
        ).data["obfuscated_profile_id"]
        response = self.client.post(
            reverse("play-support-confirm", kwargs={"pk": support_id}), {"purchase_token": "tok-1"}, format="json",
        )
        self.assertEqual(response.status_code, 400)

    def test_cannot_start_a_second_subscription_while_one_is_active(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.confirm(local.pk, "tok-1")
        self.assertEqual(self.start(99).status_code, 400)

    def test_renewal_is_handled_in_google_play(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.confirm(local.pk, "tok-1")
        response = self.client.patch(
            reverse("subscription-detail", kwargs={"pk": local.pk}), {"auto_renew": False}, format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("play.google.com", response.data["manage_url"])

    # ── mes de regalo para otro perfil ──
    def test_gift_is_one_month_without_renewal_and_notifies_the_recipient(self):
        response = self.start(29, recipient=self.luis)
        self.assertEqual(response.data["product_id"], "regalo_mes_29")
        self.assertIsNone(response.data["base_plan_id"])
        local = ms.Subscription.objects.get(pk=response.data["obfuscated_profile_id"])
        self.assertFalse(local.auto_renew)
        self.play.product("regalo_mes_29", "tok-g", local=local, user=self.ana)

        self.assertEqual(self.confirm(local.pk, "tok-g").status_code, 200)

        local.refresh_from_db()
        self.assertTrue(local.is_active)
        days = (local.current_period_end - timezone.now()).days
        self.assertTrue(27 <= days <= 31, days)
        self.assertTrue(self.profile(self.luis).subscriptionActive)
        self.assertFalse(self.profile(self.ana).subscriptionActive)
        self.assertTrue(ms.Notification.objects.filter(recipient=self.luis, notification_type="subscription_gift").exists())
        self.assertEqual(self.play.acknowledged(), ["purchases/products/regalo_mes_29/tokens/tok-g:acknowledge"])
        self.assertIsNone(self.confirm(local.pk, "tok-g").data["subscription"]["manage_url"])

    def test_the_own_tier_is_not_a_gift_and_the_gift_is_not_for_oneself(self):
        self.assertEqual(self.start(29, recipient=self.luis).data["product_id"], "regalo_mes_29")
        self.assertEqual(self.start(29, recipient=self.ana).data["product_id"], "suscripcion_mensual")

    def test_pending_cash_payment_waits_without_giving_anything(self):
        local = ms.Subscription.objects.get(pk=self.start(49, recipient=self.luis).data["obfuscated_profile_id"])
        self.play.product("regalo_mes_49", "tok-g", local=local, user=self.ana, state=gp.PRODUCT_PENDING)

        response = self.confirm(local.pk, "tok-g")

        self.assertEqual(response.status_code, 202)
        local.refresh_from_db()
        self.assertEqual(local.status, "pending")
        self.assertFalse(self.profile(self.luis).subscriptionActive)
        self.assertEqual(self.play.acknowledged(), [])

        # Cuando se paga, Google avisa y el regalo se activa.
        self.play.product("regalo_mes_49", "tok-g", local=local, user=self.ana)
        self.notify({"oneTimeProductNotification": {"notificationType": 1, "purchaseToken": "tok-g", "sku": "regalo_mes_49"}})
        local.refresh_from_db()
        self.assertTrue(local.is_active)

    # ── apoyo a peticiones ──
    def test_petition_support_is_paid_once_and_notifies_the_creator(self):
        response = self.client.post(
            reverse("play-support-start", kwargs={"task_id": self.petition.id}), {"tier": 50}, format="json",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data["product_id"], "apoyo_50")
        local = ms.PetitionSupport.objects.get(pk=response.data["obfuscated_profile_id"])
        self.play.product("apoyo_50", "tok-s", local=local, user=self.ana)

        confirm = self.client.post(
            reverse("play-support-confirm", kwargs={"pk": local.pk}), {"purchase_token": "tok-s"}, format="json",
        )

        self.assertEqual(confirm.status_code, 200)
        self.assertEqual(confirm.data["support"]["status"], "paid")
        self.assertEqual(confirm.data["support_total"]["amount_mxn"], "50.00")
        self.assertEqual(ms.Notification.objects.filter(recipient=self.luis, notification_type="petition_support").count(), 1)
        # Confirmar otra vez no cobra ni avisa de nuevo.
        self.client.post(reverse("play-support-confirm", kwargs={"pk": local.pk}), {"purchase_token": "tok-s"}, format="json")
        self.assertEqual(ms.Notification.objects.filter(recipient=self.luis, notification_type="petition_support").count(), 1)

    def test_only_petitions_and_fixed_amounts_can_be_supported(self):
        tip = ms.Task.objects.create(user=self.luis, title="Un consejo", pch="consejos")
        url = reverse("play-support-start", kwargs={"task_id": tip.id})
        self.assertEqual(self.client.post(url, {"tier": 20}, format="json").status_code, 400)
        url = reverse("play-support-start", kwargs={"task_id": self.petition.id})
        self.assertEqual(self.client.post(url, {"tier": 30}, format="json").status_code, 400)

    # ── notificaciones en tiempo real ──
    def test_notifications_need_the_secret_token(self):
        self.assertEqual(self.notify({"testNotification": {}}, token="otro").status_code, 403)
        self.assertEqual(self.notify({"testNotification": {}}).status_code, 204)

    def test_renewal_notification_extends_the_period(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local, days=2)
        self.confirm(local.pk, "tok-1")
        self.play.subscription("tok-1", local=local, days=32, ack="ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED")

        self.assertEqual(self.notify({"subscriptionNotification": {"notificationType": 2, "purchaseToken": "tok-1"}}).status_code, 204)

        local.refresh_from_db()
        self.assertGreater((local.current_period_end - timezone.now()).days, 30)

    def test_purchase_notification_before_the_app_confirms_activates_the_subscription(self):
        local = ms.Subscription.objects.get(pk=self.start(99).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local, plan="mensual-99")

        self.notify({"subscriptionNotification": {"notificationType": 4, "purchaseToken": "tok-1"}})

        local.refresh_from_db()
        self.assertTrue(local.is_active)
        self.assertEqual(local.amount_cents, 9900)
        self.assertEqual(self.confirm(local.pk, "tok-1").status_code, 200)

    def test_resubscribing_moves_the_new_purchase_to_the_same_record(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.confirm(local.pk, "tok-1")
        self.play.subscription("tok-2", linked="tok-1", days=31)

        self.notify({"subscriptionNotification": {"notificationType": 4, "purchaseToken": "tok-2"}})

        local.refresh_from_db()
        self.assertEqual(local.play_purchase_token, "tok-2")
        self.assertEqual(ms.Subscription.objects.filter(subscriber=self.ana).count(), 1)

    def test_refunds_take_back_what_they_gave(self):
        sub = ms.Subscription.objects.get(pk=self.start(29, recipient=self.luis).data["obfuscated_profile_id"])
        self.play.product("regalo_mes_29", "tok-g", local=sub, user=self.ana)
        self.confirm(sub.pk, "tok-g")
        support = ms.PetitionSupport.objects.get(pk=self.client.post(
            reverse("play-support-start", kwargs={"task_id": self.petition.id}), {"tier": 20}, format="json",
        ).data["obfuscated_profile_id"])
        self.play.product("apoyo_20", "tok-s", local=support, user=self.ana)
        self.client.post(reverse("play-support-confirm", kwargs={"pk": support.pk}), {"purchase_token": "tok-s"}, format="json")

        self.notify({"voidedPurchaseNotification": {"purchaseToken": "tok-g", "productType": 2}})
        self.notify({"voidedPurchaseNotification": {"purchaseToken": "tok-s", "productType": 2}})

        sub.refresh_from_db()
        support.refresh_from_db()
        self.assertFalse(sub.is_active)
        self.assertFalse(self.profile(self.luis).subscriptionActive)
        self.assertEqual(support.status, "refunded")

    def test_google_failure_asks_pubsub_to_retry(self):
        with mock.patch("api.google_play.requests.request", return_value=FakeResponse(500, {})):
            response = self.notify({"subscriptionNotification": {"notificationType": 2, "purchaseToken": "tok-1"}})
        self.assertEqual(response.status_code, 503)

    # ── sin notificaciones ──
    def test_lapsed_subscription_is_reread_from_google_when_viewed(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.confirm(local.pk, "tok-1")
        ms.Subscription.objects.filter(pk=local.pk).update(
            current_period_end=timezone.now() - timedelta(hours=1), play_checked_at=timezone.now() - timedelta(hours=2),
        )

        response = self.client.get(reverse("subscription-status", kwargs={"user_id": self.ana.pk}))

        self.assertTrue(response.data["active"])
        local.refresh_from_db()
        self.assertGreater(local.current_period_end, timezone.now())

    def test_deleting_the_account_turns_off_the_renewal_in_google_play(self):
        local = ms.Subscription.objects.get(pk=self.start(29).data["obfuscated_profile_id"])
        self.play.subscription("tok-1", local=local)
        self.confirm(local.pk, "tok-1")

        end_billing(self.ana)

        self.assertIn(("POST", "purchases/subscriptions/suscripcion_mensual/tokens/tok-1:cancel"), self.play.calls)
        local.refresh_from_db()
        self.assertEqual(local.status, "canceled")


class AccessTokenTests(TestCase):
    def test_service_account_signs_a_jwt_and_the_token_is_reused(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ).decode()
        account = json.dumps({"client_email": "play@app.iam.gserviceaccount.com", "private_key": pem})
        gp._token_cache.update(token=None, expires_at=0.0)
        self.addCleanup(gp._token_cache.update, token=None, expires_at=0.0)

        with override_settings(GOOGLE_PLAY_SERVICE_ACCOUNT_JSON=account), \
                mock.patch("api.google_play.requests.post", return_value=FakeResponse(200, {"access_token": "abc", "expires_in": 3600})) as post:
            self.assertEqual(gp._access_token(), "abc")
            self.assertEqual(gp._access_token(), "abc")

        self.assertEqual(post.call_count, 1)
        assertion = post.call_args.kwargs["data"]["assertion"]
        claims = jwt.decode(assertion, key.public_key(), algorithms=["RS256"], audience=gp.DEFAULT_TOKEN_URI)
        self.assertEqual(claims["iss"], "play@app.iam.gserviceaccount.com")
        self.assertEqual(claims["scope"], gp.SCOPE)
