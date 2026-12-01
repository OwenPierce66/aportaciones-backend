"""Rutas del cobro con Google Play (app de Android). Ver api/google_play.py."""
import base64
import hmac
import json
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import blocks
from . import google_play as gp
from .models import PetitionSupport, Subscription
from .petition_supports import support_summary
from .petition_support_views import _NOT_PETITION, _petition_for
from .subscription_serializers import PetitionSupportSerializer, SubscriptionSerializer

logger = logging.getLogger(__name__)
User = get_user_model()

_UNAVAILABLE = {"detail": "Los pagos con Google Play no están disponibles por ahora."}
_PLAY_FAILED = {"detail": "No pudimos comunicarnos con Google Play. Intenta de nuevo en un momento."}
_INVALID = {"detail": "No pudimos verificar la compra con Google Play."}
_PENDING = {"detail": "Tu pago está pendiente. Lo verás activo en cuanto Google Play lo confirme."}


def _tier(request):
    try:
        return int(request.data.get("tier"))
    except (TypeError, ValueError):
        return None


def _purchase_info(local, product_id, base_plan_id=None):
    """Lo que la app le pasa a Google Play al comprar."""
    user = local.subscriber if isinstance(local, Subscription) else local.supporter
    return {
        "product_id": product_id,
        "base_plan_id": base_plan_id,
        "obfuscated_account_id": gp.account_id_for(user),
        "obfuscated_profile_id": str(local.pk),
    }


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def play_subscription_start(request):
    """Empieza la compra de la suscripción (para uno mismo) o de un mes de regalo (para otro perfil).

    Body: {"tier": 29 | 49 | 99, "recipient_id"?: uuid}.
    """
    if not gp.play_configured():
        return Response(_UNAVAILABLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    recipient = blocks.person_or_404(request.user, request.data.get("recipient_id") or request.user.pk, is_active=True)
    blocks.require_not_blocked(request.user, recipient)
    already = Subscription.objects.filter(
        subscriber=request.user,
        recipient=recipient,
        status__in=Subscription.ACTIVE_STATUSES,
        current_period_end__gt=timezone.now(),
    ).exists()
    if already:
        return Response(
            {"detail": "Ya pagas una suscripción activa para este perfil. Puedes verla en Mis suscripciones."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        local, product_id, plan = gp.start_subscription(subscriber=request.user, recipient=recipient, tier=_tier(request))
    except ValueError as exc:
        return Response({"tier": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
    return Response(
        {"subscription": SubscriptionSerializer(local).data, **_purchase_info(local, product_id, plan)},
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def play_subscription_confirm(request, pk):
    """La app manda el token de la compra; se verifica con Google y se activa."""
    local = get_object_or_404(Subscription, pk=pk, subscriber=request.user, provider=Subscription.PROVIDER_GOOGLE_PLAY)
    try:
        local = gp.confirm_subscription(local, str(request.data.get("purchase_token") or ""))
    except gp.PlayUnavailable:
        return Response(_UNAVAILABLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except gp.InvalidPurchase:
        return Response(_INVALID, status=status.HTTP_400_BAD_REQUEST)
    except gp.PlayError:
        logger.exception("No se pudo verificar con Google Play la suscripción %s", local.pk)
        return Response(_PLAY_FAILED, status=status.HTTP_502_BAD_GATEWAY)
    data = SubscriptionSerializer(local).data
    if local.status == Subscription.STATUS_PENDING:
        return Response({**_PENDING, "subscription": data}, status=status.HTTP_202_ACCEPTED)
    return Response({"subscription": data})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def play_support_start(request, task_id):
    """Empieza la compra de un apoyo a una petición. Body: {"tier": 20 | 50 | 100}."""
    task = _petition_for(request, task_id)
    if task is None:
        return Response(_NOT_PETITION, status=status.HTTP_400_BAD_REQUEST)
    if not gp.play_configured():
        return Response(_UNAVAILABLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    try:
        local, product_id = gp.start_support(supporter=request.user, task=task, tier=_tier(request))
    except ValueError as exc:
        return Response({"tier": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
    return Response(
        {"support": PetitionSupportSerializer(local).data, **_purchase_info(local, product_id)},
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def play_support_confirm(request, pk):
    local = get_object_or_404(
        PetitionSupport.objects.select_related("task"),
        pk=pk, supporter=request.user, provider=Subscription.PROVIDER_GOOGLE_PLAY,
    )
    try:
        local = gp.confirm_support(local, str(request.data.get("purchase_token") or ""))
    except gp.PlayUnavailable:
        return Response(_UNAVAILABLE, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except gp.InvalidPurchase:
        return Response(_INVALID, status=status.HTTP_400_BAD_REQUEST)
    except gp.PlayError:
        logger.exception("No se pudo verificar con Google Play el apoyo %s", local.pk)
        return Response(_PLAY_FAILED, status=status.HTTP_502_BAD_GATEWAY)
    body = {
        "support": PetitionSupportSerializer(local).data,
        "support_total": support_summary(local.task.petition_supports.all(), request.user),
    }
    if local.status == PetitionSupport.STATUS_PENDING:
        return Response({**_PENDING, **body}, status=status.HTTP_202_ACCEPTED)
    return Response(body)


@csrf_exempt
@require_POST
def play_notifications(request):
    """Notificaciones en tiempo real de Google Play (Pub/Sub push).

    URL de la suscripción push: https://<backend>/api/play/notifications/?token=<GOOGLE_PLAY_RTDN_TOKEN>.
    Pub/Sub reintenta mientras no se responda 2xx: solo se pide reintento si Google Play falló.
    """
    expected = settings.GOOGLE_PLAY_RTDN_TOKEN
    if not expected or not hmac.compare_digest(request.GET.get("token", ""), expected):
        return HttpResponse(status=403)
    try:
        envelope = json.loads(request.body)
        message = json.loads(base64.b64decode(envelope["message"]["data"]))
    except (ValueError, KeyError, TypeError):
        logger.warning("Notificación de Google Play con un formato inesperado")
        return HttpResponse(status=204)
    try:
        gp.handle_notification(message)
    except (gp.PlayError, gp.PlayUnavailable):
        logger.exception("Falló una notificación de Google Play")
        return HttpResponse(status=503)
    except gp.InvalidPurchase:
        logger.warning("Notificación de Google Play de una compra que no se pudo verificar")
    return HttpResponse(status=204)
