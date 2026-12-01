"""Mi saldo (ver y pedir el pago) y los pagos por hacer, para superadministradores."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from django.conf import settings

from . import blocks, earnings
from .models import EarningPayout, ProfileEarning
from .notifications import create_notification

User = get_user_model()

LIST_LIMIT = 50
REQUESTED_NOTIFICATION = "payout_requested"
PAID_NOTIFICATION = "payout_paid"
REJECTED_NOTIFICATION = "payout_rejected"


def money(cents):
    return f"{Decimal(cents) / 100:.2f}"


def min_payout_cents():
    return int(Decimal(settings.PAYOUT_MIN_MXN) * 100)


def _earning_status(earning, now):
    if earning.disputed:
        return "disputed"
    if earning.refunded_cents >= earning.net_cents:
        return "refunded"
    if earning.available_at > now:
        return "pending"
    return "available"


def _earning_data(earning, now, hidden):
    payer = earning.payer if earning.payer_id and earning.payer_id not in hidden else None
    return {
        "id": str(earning.pk),
        "payer": {"id": str(payer.pk), "username": payer.username or ""} if payer else None,
        "provider": earning.provider,
        # Lo que pagó, en su moneda; lo demás, en pesos.
        "amount": money(earning.gross_cents),
        "currency": earning.currency,
        "gross_mxn": money(earning.gross_mxn_cents),
        "fee_mxn": money(earning.fee_cents),
        "commission_mxn": money(earning.commission_cents),
        "net_mxn": money(0 if earning.disputed else earning.net_cents - earning.refunded_cents),
        "status": _earning_status(earning, now),
        "charged_at": earning.charged_at,
        "available_at": earning.available_at,
    }


def _payout_data(payout):
    return {
        "id": str(payout.pk),
        "amount_mxn": money(payout.amount_cents),
        "status": payout.status,
        "holder_name": payout.holder_name,
        "clabe_last4": payout.clabe[-4:],
        "reference": payout.reference,
        "note": payout.note,
        "requested_at": payout.created_at,
        "paid_at": payout.paid_at,
    }


def _summary(user):
    now = timezone.now()
    totals = earnings.balance(user)
    hidden = blocks.hidden_ids(user)
    payouts = list(EarningPayout.objects.filter(user=user)[:LIST_LIMIT])
    last = next((p for p in payouts if p.clabe and p.status != EarningPayout.STATUS_REJECTED), None)
    items = ProfileEarning.objects.filter(user=user).select_related("payer")[:LIST_LIMIT]
    return {
        "available_mxn": money(totals["available"]),
        "pending_mxn": money(totals["pending"]),
        "paid_mxn": money(totals["paid"]),
        "next_release": earnings.next_release(user),
        "commission_percent": f"{earnings.commission_percent().normalize():f}",
        "min_payout_mxn": money(min_payout_cents()),
        "can_request": (
            totals["available"] >= min_payout_cents()
            and not any(p.status == EarningPayout.STATUS_REQUESTED for p in payouts)
        ),
        # La última cuenta que usó, para no escribirla otra vez.
        "last_account": {"holder_name": last.holder_name, "clabe_last4": last.clabe[-4:]} if last else None,
        "items": [_earning_data(item, now, hidden) for item in items],
        "payouts": [_payout_data(payout) for payout in payouts],
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_earnings(request):
    earnings.check_missing(request.user)
    return Response(_summary(request.user))


def _account_from(request):
    """(titular, CLABE): la de su último pago o la que escribe."""
    if request.data.get("reuse_account") is True:
        last = (
            EarningPayout.objects.filter(user=request.user)
            .exclude(clabe="").exclude(status=EarningPayout.STATUS_REJECTED).first()
        )
        if last is None:
            raise ValidationError({"clabe": ["Escribe tu CLABE."]})
        return last.holder_name, last.clabe
    holder = " ".join(str(request.data.get("holder_name") or "").split())
    clabe = "".join(str(request.data.get("clabe") or "").split())
    errors = {}
    if len(holder) < 5 or len(holder) > 120:
        errors["holder_name"] = ["Escribe el nombre completo del titular de la cuenta."]
    if not earnings.valid_clabe(clabe):
        errors["clabe"] = ["Esa CLABE no es válida. Son 18 números: revísala en la app de tu banco."]
    if errors:
        raise ValidationError(errors)
    return holder, clabe


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def request_payout(request):
    """Pide el pago de todo el saldo disponible.

    Body: {holder_name, clabe} o {reuse_account: true}; y {is_adult: true, data_consent: true}."""
    errors = {}
    if request.data.get("is_adult") is not True:
        errors["is_adult"] = ["Para cobrar necesitas tener 18 años o más."]
    if request.data.get("data_consent") is not True:
        errors["data_consent"] = ["Acepta que usemos tu cuenta bancaria para pagarte."]
    if errors:
        raise ValidationError(errors)
    holder, clabe = _account_from(request)

    with transaction.atomic():
        # Una solicitud a la vez: dos toques seguidos no piden el saldo dos veces.
        User.objects.select_for_update().get(pk=request.user.pk)
        if EarningPayout.objects.filter(user=request.user, status=EarningPayout.STATUS_REQUESTED).exists():
            raise ValidationError({"detail": "Ya pediste tu pago: está en camino."})
        available = earnings.balance(request.user)["available"]
        if available < min_payout_cents():
            raise ValidationError({"detail": f"Puedes cobrar cuando tengas ${money(min_payout_cents())} disponibles."})
        payout = EarningPayout.objects.create(
            user=request.user, amount_cents=available, holder_name=holder, clabe=clabe,
        )
    for admin in User.objects.filter(is_superuser=True, is_active=True):
        create_notification(
            recipient=admin,
            actor=request.user,
            notification_type=REQUESTED_NOTIFICATION,
            target_type="payout",
            target_id=payout.pk,
            data={"text": f"{request.user.public_name} pidió el pago de su saldo: ${money(available)} MXN."},
            dedupe_key=f"{REQUESTED_NOTIFICATION}:{payout.pk}",
        )
    return Response(_summary(request.user), status=status.HTTP_201_CREATED)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def cancel_payout(request, pk):
    """Quien lo pidió se arrepiente (o escribió mal su cuenta): el saldo regresa."""
    with transaction.atomic():
        payout = get_object_or_404(EarningPayout.objects.select_for_update(), pk=pk, user=request.user)
        if payout.status != EarningPayout.STATUS_REQUESTED:
            raise ValidationError({"detail": "Ese pago ya se revisó."})
        payout.status = EarningPayout.STATUS_CANCELED
        payout.save(update_fields=["status", "updated_at"])
    return Response(_summary(request.user))


# ── Superadministradores ────────────────────────────────────────────────────

def _require_superuser(request):
    """Aquí se ven cuentas bancarias: no basta con ser staff."""
    if not request.user.is_superuser:
        raise PermissionDenied("Solo un superadministrador ve los pagos.")


def _admin_data(payout):
    person = payout.user
    return {
        **_payout_data(payout),
        "clabe": payout.clabe,
        "user": {
            "id": str(person.pk),
            "username": person.username or "",
            "name": f"{person.first_name} {person.last_name}".strip(),
            "is_active": person.is_active,
        } if person else None,
        # Si bajó de cero desde que lo pidió (un reembolso), no hay que pagarlo completo.
        "balance_mxn": money(earnings.balance(person)["available"]) if person else None,
    }


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def admin_payouts(request):
    from .views import StandardPagination

    _require_superuser(request)
    payouts = EarningPayout.objects.select_related("user")
    wanted = request.query_params.get("status")
    if wanted in dict(EarningPayout.STATUS_CHOICES):
        payouts = payouts.filter(status=wanted)
    # Los pendientes, del que lleva más tiempo esperando al más nuevo.
    payouts = payouts.order_by("created_at" if wanted == EarningPayout.STATUS_REQUESTED else "-created_at")
    paginator = StandardPagination()
    page = paginator.paginate_queryset(payouts, request)
    return paginator.get_paginated_response([_admin_data(payout) for payout in page])


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def admin_review_payout(request, pk):
    """{"status": "paid", "reference": "clave de rastreo"} después de transferir, o
    {"status": "rejected", "note": "motivo"}: el saldo regresa a la persona."""
    _require_superuser(request)
    new_status = request.data.get("status")
    if new_status not in (EarningPayout.STATUS_PAID, EarningPayout.STATUS_REJECTED):
        raise ValidationError({"status": "Debe ser paid o rejected."})
    reference = " ".join(str(request.data.get("reference") or "").split())[:120]
    note = " ".join(str(request.data.get("note") or "").split())[:300]
    if new_status == EarningPayout.STATUS_PAID and not reference:
        raise ValidationError({"reference": "Escribe la clave de rastreo o el folio de la transferencia."})
    if new_status == EarningPayout.STATUS_REJECTED and not note:
        raise ValidationError({"note": "Escribe el motivo: la persona lo verá."})

    with transaction.atomic():
        payout = get_object_or_404(EarningPayout.objects.select_for_update(of=("self",)).select_related("user"), pk=pk)
        if payout.status != EarningPayout.STATUS_REQUESTED:
            raise ValidationError({"detail": "Ese pago ya se revisó."})
        person = payout.user
        if new_status == EarningPayout.STATUS_PAID:
            left = earnings.balance(person)["available"] if person else 0
            if left < 0 and request.data.get("confirm_negative") is not True:
                return Response(
                    {
                        "detail": (
                            f"Hubo un reembolso o una disputa: si lo pagas completo, su saldo queda en -${money(-left)}. "
                            "Recházalo para que lo pida otra vez con lo que le toca."
                        ),
                        "code": "negative_balance",
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            payout.paid_at = timezone.now()
            payout.reference = reference
            if person is None:
                payout.clabe = ""  # Borró su cuenta: ya no hace falta.
        payout.status = new_status
        payout.note = note
        payout.reviewed_by = request.user
        payout.save(update_fields=["status", "note", "reference", "paid_at", "clabe", "reviewed_by", "updated_at"])
    if person:
        paid = new_status == EarningPayout.STATUS_PAID
        create_notification(
            recipient=person,
            actor=request.user,
            notification_type=PAID_NOTIFICATION if paid else REJECTED_NOTIFICATION,
            target_type="earnings",
            target_id=payout.pk,
            data={
                "text": (
                    f"Te enviamos ${money(payout.amount_cents)} MXN de tu saldo."
                    if paid else f"No pudimos hacer tu pago: {note}"
                ),
            },
            dedupe_key=f"payout-review:{payout.pk}",
        )
    return Response(_admin_data(payout))
