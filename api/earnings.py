"""Saldo de los perfiles: lo que les toca de las suscripciones que otras personas les pagan.

Cada cobro real (el primero y cada renovación de Stripe, o un mes de regalo de Google Play) deja
un `ProfileEarning`: lo que queda después de la parte de Stripe o Google y de la comisión
(PROFILE_COMMISSION_PERCENT). Todo se lleva en pesos. La suscripción que alguien paga para sí y
los apoyos a peticiones no dan saldo: ese dinero es de quien administra la app.

El dinero no se puede pedir al momento: hay que esperar a que llegue de Stripe o Google y a que
pasen los reembolsos (EARNINGS_HOLD_DAYS_*). Un reembolso o una disputa lo descuentan, aunque ya
se haya pagado: entonces el saldo queda negativo y se compensa con lo que siga.

Con el mínimo (PAYOUT_MIN_MXN), la persona pide su pago (`EarningPayout`) y un superadministrador
le hace la transferencia por fuera y lo marca pagado. Aquí no se mueve dinero.

- Stripe: la parte que se queda sale del cargo (balance_transaction), ya convertida a pesos. Los
  cargos se leen de sus facturas pagadas cada vez que Stripe avisa de la suscripción, así que
  repetir un aviso o perder uno no duplica ni pierde nada.
- Google Play: su API no dice cuánto se queda; se usa GOOGLE_PLAY_FEE_PERCENT sobre el nivel.
"""
import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import ROUND_HALF_UP, Decimal

import stripe
from django.conf import settings
from django.core.cache import cache
from django.db.models import Case, F, IntegerField, Max, Q, Sum, Value, When
from django.utils import timezone

from . import subscriptions
from .models import EarningPayout, ProfileEarning, Subscription
from .petition_supports import to_mxn_cents
from .subscriptions import SubscriptionsUnavailable, _field

logger = logging.getLogger(__name__)

# Facturas que se revisan por suscripción (una al mes).
INVOICES_TO_CHECK = 12
# Al abrir el saldo se buscan cobros que no hayan avisado, a lo más cada tanto.
RECHECK_SECONDS = 30 * 60
RECHECK_BATCH = 5
# Estados de una disputa en los que el dinero sí se queda.
DISPUTE_WON = ("won", "warning_closed", "prevented")


# ── Cálculo ─────────────────────────────────────────────────────────────────

def commission_percent():
    return Decimal(settings.PROFILE_COMMISSION_PERCENT)


def _share(cents, percent):
    return int((Decimal(cents) * Decimal(percent) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _start_date():
    return datetime.fromisoformat(settings.EARNINGS_START_DATE).replace(tzinfo=dt_timezone.utc)


def _gives_balance(local):
    return local.subscriber_id != local.recipient_id


def _record(local, *, reference, gross_cents, currency, gross_mxn_cents, fee_cents, charged_at, hold_days):
    """El saldo de un cobro, una sola vez por cobro (`reference`)."""
    after_fee = max(gross_mxn_cents - fee_cents, 0)
    commission = _share(after_fee, commission_percent())
    earning, _ = ProfileEarning.objects.get_or_create(
        provider=local.provider,
        reference=reference,
        defaults={
            "user_id": local.recipient_id,
            "payer_id": local.subscriber_id,
            "subscription": local,
            "gross_cents": gross_cents,
            "currency": currency,
            "gross_mxn_cents": gross_mxn_cents,
            "fee_cents": fee_cents,
            "commission_cents": commission,
            "net_cents": after_fee - commission,
            "charged_at": charged_at,
            "available_at": charged_at + timedelta(days=hold_days),
        },
    )
    return earning


# ── Stripe ──────────────────────────────────────────────────────────────────

def _id(value):
    """El id de algo que Stripe manda como id o como objeto."""
    return value if isinstance(value, (str, type(None))) else _field(value, "id")


def _payment_intents(invoice):
    """Los cobros que pagaron una factura."""
    intents = []
    for item in _field(_field(invoice, "payments"), "data") or []:
        if _field(item, "status") == "paid":
            intents.append(_id(_field(_field(item, "payment"), "payment_intent")))
    return [intent for intent in intents if intent]


def _charge_of(payment_intent):
    intent = subscriptions.stripe.PaymentIntent.retrieve(
        payment_intent, api_key=subscriptions._api_key(), expand=["latest_charge.balance_transaction"],
    )
    return _field(intent, "latest_charge")


def _apply_refund(earning, charge):
    """Descuenta la parte devuelta del cargo."""
    amount, refunded = _field(charge, "amount") or 0, _field(charge, "amount_refunded") or 0
    lost = min(_share(earning.net_cents, Decimal(refunded) * 100 / amount), earning.net_cents) if amount else 0
    if lost != earning.refunded_cents:
        earning.refunded_cents = lost
        earning.save(update_fields=["refunded_cents", "updated_at"])


def _record_invoice(local, invoice):
    paid_at = _field(_field(invoice, "status_transitions"), "paid_at") or _field(invoice, "created")
    charged_at = datetime.fromtimestamp(paid_at, tz=dt_timezone.utc) if paid_at else timezone.now()
    if charged_at < _start_date():
        return
    if not _field(invoice, "livemode") and not settings.EARNINGS_COUNT_TEST_CHARGES:
        return
    for payment_intent in _payment_intents(invoice):
        if ProfileEarning.objects.filter(provider=local.provider, reference=payment_intent).exists():
            continue
        charge = _charge_of(payment_intent)
        balance = _field(charge, "balance_transaction")
        if not balance or isinstance(balance, str):
            continue  # El cargo aún no se asienta: se registra la próxima vez.
        currency = _field(balance, "currency")
        if currency not in (Subscription.CURRENCY_MXN, Subscription.CURRENCY_USD):
            logger.error("El cobro %s se asentó en %s: no se sabe convertir a pesos", payment_intent, currency)
            continue
        earning = _record(
            local,
            reference=payment_intent,
            gross_cents=_field(charge, "amount") or local.amount_cents,
            currency=_field(charge, "currency") or local.currency,
            gross_mxn_cents=to_mxn_cents(_field(balance, "amount"), currency),
            fee_cents=to_mxn_cents(_field(balance, "fee"), currency),
            charged_at=charged_at,
            hold_days=settings.EARNINGS_HOLD_DAYS_STRIPE,
        )
        _apply_refund(earning, charge)


def sync_stripe(local):
    """Registra los cobros de una suscripción de Stripe que falten. Nunca rompe a quien la llama:
    lo que no se pudo leer ahora se lee en el siguiente aviso o al abrir el saldo."""
    if local.provider != Subscription.PROVIDER_STRIPE or not local.stripe_subscription_id or not _gives_balance(local):
        return
    try:
        invoices = subscriptions.stripe.Invoice.list(
            api_key=subscriptions._api_key(),
            subscription=local.stripe_subscription_id,
            status="paid",
            limit=INVOICES_TO_CHECK,
            expand=["data.payments"],
        )
        for invoice in _field(invoices, "data") or []:
            _record_invoice(local, invoice)
    except (stripe.StripeError, SubscriptionsUnavailable):
        logger.exception("No se pudieron leer los cobros de la suscripción %s", local.pk)


def _subscription_of_invoice(invoice):
    details = _field(_field(invoice, "parent"), "subscription_details")
    # Los avisos llegan con la versión de API del webhook: en las viejas venía directo.
    return _id(_field(details, "subscription")) or _id(_field(invoice, "subscription"))


def handle_stripe_event(event):
    """Avisos de Stripe ya verificados: una factura pagada, un reembolso o una disputa."""
    event_type, obj = event["type"], event["data"]["object"]
    if event_type == "invoice.paid":
        stripe_id = _subscription_of_invoice(obj)
        local = Subscription.objects.filter(stripe_subscription_id=stripe_id).first() if stripe_id else None
        if local:
            sync_stripe(local)
    elif event_type == "charge.refunded":
        earning = _earning_of(obj)
        if earning:
            # Se relee de Stripe: los avisos pueden llegar desordenados.
            _apply_refund(earning, _charge_of(earning.reference))
    elif event_type.startswith("charge.dispute."):
        earning = _earning_of(obj)
        if earning:
            dispute = subscriptions.stripe.Dispute.retrieve(obj["id"], api_key=subscriptions._api_key())
            earning.disputed = _field(dispute, "status") not in DISPUTE_WON
            earning.save(update_fields=["disputed", "updated_at"])


def _earning_of(stripe_obj):
    reference = _id(_field(stripe_obj, "payment_intent"))
    if not reference:
        return None
    return ProfileEarning.objects.filter(provider=Subscription.PROVIDER_STRIPE, reference=reference).first()


# ── Google Play ─────────────────────────────────────────────────────────────

# purchaseType de un producto: si viene, no hubo cobro real.
PLAY_TEST_PURCHASE, PLAY_PROMO_PURCHASE = 0, 1


def record_play_gift(local, data):
    """Un mes de regalo recién pagado."""
    kind = data.get("purchaseType")
    if not _gives_balance(local) or kind == PLAY_PROMO_PURCHASE:
        return
    if kind == PLAY_TEST_PURCHASE and not settings.EARNINGS_COUNT_TEST_CHARGES:
        return
    _record(
        local,
        # El pedido puede no venir; el registro de la compra es único de todos modos.
        reference=local.play_order_id or f"gift:{local.pk}",
        gross_cents=local.amount_cents,
        currency=local.currency,
        gross_mxn_cents=to_mxn_cents(local.amount_cents, local.currency),
        fee_cents=_share(to_mxn_cents(local.amount_cents, local.currency), settings.GOOGLE_PLAY_FEE_PERCENT),
        charged_at=timezone.now(),
        hold_days=settings.EARNINGS_HOLD_DAYS_PLAY,
    )


def reverse_play(local):
    """Google reembolsó o anuló la compra."""
    ProfileEarning.objects.filter(provider=Subscription.PROVIDER_GOOGLE_PLAY, subscription=local).update(
        refunded_cents=F("net_cents"), updated_at=timezone.now(),
    )


# ── Saldo ───────────────────────────────────────────────────────────────────

_KEPT = Case(
    When(disputed=True, then=Value(0)),
    default=F("net_cents") - F("refunded_cents"),
    output_field=IntegerField(),
)


def _total(queryset, expression):
    return queryset.aggregate(total=Sum(expression))["total"] or 0


def balance(user):
    """Centavos en pesos: disponible, por liberar y ya pagado."""
    now = timezone.now()
    mine = ProfileEarning.objects.filter(user=user)
    payouts = EarningPayout.objects.filter(user=user)
    taken = _total(payouts.filter(status__in=EarningPayout.TAKEN_STATUSES), F("amount_cents"))
    return {
        "available": _total(mine.filter(available_at__lte=now), _KEPT) - taken,
        "pending": _total(mine.filter(available_at__gt=now), _KEPT),
        "paid": _total(payouts.filter(status=EarningPayout.STATUS_PAID), F("amount_cents")),
    }


def next_release(user):
    return (
        ProfileEarning.objects.filter(user=user, available_at__gt=timezone.now(), disputed=False)
        .filter(net_cents__gt=F("refunded_cents"))
        .order_by("available_at").values_list("available_at", flat=True).first()
    )


def check_missing(user):
    """Cobros de Stripe que no avisaron: suscripciones activas que le pagan y que llevan más de
    un periodo sin dejar saldo (o nunca dejaron)."""
    key = f"earnings-checked:{user.pk}"
    if not subscriptions.stripe_configured() or not cache.add(key, 1, RECHECK_SECONDS):
        return
    stale = timezone.now() - timedelta(days=32)
    subs = (
        Subscription.objects.filter(
            recipient=user, provider=Subscription.PROVIDER_STRIPE, status__in=Subscription.ACTIVE_STATUSES,
        )
        .exclude(subscriber=user).exclude(stripe_subscription_id="")
        .annotate(last_charge=Max("earnings__charged_at"))
        .filter(Q(last_charge__isnull=True) | Q(last_charge__lt=stale))
    )
    for local in subs[:RECHECK_BATCH]:
        sync_stripe(local)


# ── Cuenta donde se paga ────────────────────────────────────────────────────

CLABE_WEIGHTS = (3, 7, 1) * 6


def valid_clabe(value):
    """18 dígitos con su dígito verificador: un número mal copiado casi nunca pasa."""
    if len(value) != 18 or not value.isascii() or not value.isdigit():
        return False
    total = sum(int(digit) * weight % 10 for digit, weight in zip(value[:17], CLABE_WEIGHTS))
    return (10 - total % 10) % 10 == int(value[17])


def keep_for_accounting(user):
    """Al borrar la cuenta: lo pagado queda (monto, fecha y nombre, por obligaciones fiscales) sin
    la CLABE; lo ya pedido se queda para pagarse y lo rechazado se borra."""
    payouts = EarningPayout.objects.filter(user=user)
    payouts.filter(status__in=(EarningPayout.STATUS_REJECTED, EarningPayout.STATUS_CANCELED)).delete()
    payouts.filter(status=EarningPayout.STATUS_PAID).update(clabe="")
