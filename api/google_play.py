"""Cobro con Google Play (app de Android).

Google exige su sistema de cobro para lo que se paga dentro de la app de Android y no admite
montos libres: hay niveles fijos. La web sigue con Stripe y monto libre (api/subscriptions.py).

Una compra:
1. La app pide empezarla (start_*): se crea el registro local pendiente.
2. La app compra con Google Play y le pasa el id de ese registro como obfuscatedProfileId (y
   un hash del usuario como obfuscatedAccountId). Google los devuelve al verificar la compra.
3. La app manda el token de la compra (confirm_*): aquí se le pregunta a la Google Play
   Developer API con la cuenta de servicio, se revisa que la compra sea de ese registro, de esa
   persona y de ese producto, se da lo comprado y se confirma (acknowledge) la compra: Google
   reembolsa sola la que no se confirma en 3 días.
4. Renovaciones, cancelaciones y reembolsos llegan por las notificaciones en tiempo real
   (RTDN, por Pub/Sub; handle_notification). Si no llegan, una suscripción que parece vencida
   se vuelve a leer de Google al consultarla (refresh_lapsed).

Productos, con estos mismos ids en Play Console (precios en MXN):
- Suscripción "suscripcion_mensual" con tres planes base mensuales que se renuevan solos:
  "mensual-29", "mensual-49" y "mensual-99". Solo para uno mismo: Google deja una sola
  suscripción activa por producto y cuenta de Google.
- Productos únicos consumibles:
  - "regalo_mes_29", "regalo_mes_49", "regalo_mes_99": un mes de suscripción para OTRO perfil.
    No se renueva; para seguir se vuelve a pagar cuando termina.
  - "apoyo_20", "apoyo_50", "apoyo_100": apoyo único a una petición.
"""
import hashlib
import json
import logging
import time
import uuid
from datetime import timedelta
from urllib.parse import quote

import jwt
import requests
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import PetitionSupport, Subscription
from .petition_supports import notify_support_paid
from .subscriptions import after_status_change
from .earnings import record_play_gift, reverse_play

logger = logging.getLogger(__name__)

PLAY = Subscription.PROVIDER_GOOGLE_PLAY
MXN = Subscription.CURRENCY_MXN

SUBSCRIPTION_PRODUCT = "suscripcion_mensual"
# Nivel (pesos al mes) → plan base de la suscripción, y plan → centavos.
SUBSCRIPTION_TIERS = {29: "mensual-29", 49: "mensual-49", 99: "mensual-99"}
SUBSCRIPTION_PLANS = {plan: tier * 100 for tier, plan in SUBSCRIPTION_TIERS.items()}
GIFT_TIERS = {29: "regalo_mes_29", 49: "regalo_mes_49", 99: "regalo_mes_99"}
GIFT_PRODUCTS = {product: tier * 100 for tier, product in GIFT_TIERS.items()}
SUPPORT_TIERS = {20: "apoyo_20", 50: "apoyo_50", 100: "apoyo_100"}
SUPPORT_PRODUCTS = {product: tier * 100 for tier, product in SUPPORT_TIERS.items()}

API_ROOT = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
SCOPE = "https://www.googleapis.com/auth/androidpublisher"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
TIMEOUT_SECONDS = 15
# Una suscripción que parece vencida se vuelve a preguntar a Google a lo más cada 30 minutos.
RECHECK_AFTER = timedelta(minutes=30)
RECHECK_BATCH = 5

# subscriptionState (subscriptionsv2) → estado local, con los mismos nombres que Stripe.
SUBSCRIPTION_STATES = {
    "SUBSCRIPTION_STATE_PENDING": Subscription.STATUS_PENDING,
    "SUBSCRIPTION_STATE_ACTIVE": "active",
    # Google sigue dando acceso mientras reintenta el cobro.
    "SUBSCRIPTION_STATE_IN_GRACE_PERIOD": "active",
    # Apagó la renovación: tiene lo pagado hasta expiryTime (is_active lo corta en esa fecha).
    "SUBSCRIPTION_STATE_CANCELED": "active",
    "SUBSCRIPTION_STATE_ON_HOLD": "past_due",
    "SUBSCRIPTION_STATE_PAUSED": "paused",
    "SUBSCRIPTION_STATE_EXPIRED": "canceled",
    "SUBSCRIPTION_STATE_PENDING_PURCHASE_CANCELED": "canceled",
}
# purchaseState de un producto único.
PRODUCT_PURCHASED, PRODUCT_CANCELED, PRODUCT_PENDING = 0, 1, 2


class PlayUnavailable(Exception):
    """El backend no tiene la cuenta de servicio de Google Play."""


class PlayError(Exception):
    """Google Play no respondió como se esperaba (red, permisos o una caída)."""


class InvalidPurchase(Exception):
    """La compra no existe o no es de ese registro, de esa persona o de ese producto."""


def play_configured():
    return bool(
        settings.GOOGLE_PLAY_PACKAGE_NAME
        and (settings.GOOGLE_PLAY_SERVICE_ACCOUNT_JSON or settings.GOOGLE_PLAY_SERVICE_ACCOUNT_FILE)
    )


def account_id_for(user):
    """Lo que se le pasa a Google como obfuscatedAccountId: identifica a la persona sin datos suyos."""
    return hashlib.sha256(f"aportaciones:{user.pk}".encode()).hexdigest()


def manage_url(local):
    """Donde la persona apaga o vuelve a prender la renovación (solo la suscripción automática)."""
    if local.provider != PLAY or local.play_product_id != SUBSCRIPTION_PRODUCT:
        return None
    return (
        "https://play.google.com/store/account/subscriptions"
        f"?sku={SUBSCRIPTION_PRODUCT}&package={settings.GOOGLE_PLAY_PACKAGE_NAME}"
    )


# ── Llamadas a la Google Play Developer API ─────────────────────────────────

_token_cache = {"token": None, "expires_at": 0.0}


def _service_account():
    raw = settings.GOOGLE_PLAY_SERVICE_ACCOUNT_JSON
    if not raw and settings.GOOGLE_PLAY_SERVICE_ACCOUNT_FILE:
        try:
            with open(settings.GOOGLE_PLAY_SERVICE_ACCOUNT_FILE, encoding="utf-8") as file:
                raw = file.read()
        except OSError as exc:
            raise PlayUnavailable() from exc
    if not raw:
        raise PlayUnavailable()
    try:
        info = json.loads(raw)
        return info["client_email"], info["private_key"], info.get("token_uri") or DEFAULT_TOKEN_URI
    except (ValueError, KeyError, TypeError) as exc:
        logger.error("La cuenta de servicio de Google Play no es un JSON válido")
        raise PlayUnavailable() from exc


def _access_token():
    """Token OAuth de la cuenta de servicio (JWT firmado con su llave), guardado hasta que caduca."""
    now = time.time()
    if _token_cache["token"] and _token_cache["expires_at"] - 60 > now:
        return _token_cache["token"]
    email, private_key, token_uri = _service_account()
    assertion = jwt.encode(
        {"iss": email, "scope": SCOPE, "aud": token_uri, "iat": int(now), "exp": int(now) + 3600},
        private_key,
        algorithm="RS256",
    )
    try:
        response = requests.post(
            token_uri,
            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise PlayError("Sin respuesta de Google al pedir el token") from exc
    if response.status_code != 200:
        logger.error("Google rechazó la cuenta de servicio de Play: %s %s", response.status_code, response.text[:300])
        raise PlayError("Google rechazó la cuenta de servicio")
    data = response.json()
    _token_cache.update(token=data["access_token"], expires_at=now + int(data.get("expires_in", 3600)))
    return _token_cache["token"]


def _call(method, path, payload=None):
    url = f"{API_ROOT}/{settings.GOOGLE_PLAY_PACKAGE_NAME}/{path}"
    try:
        response = requests.request(
            method, url, headers={"Authorization": f"Bearer {_access_token()}"}, json=payload, timeout=TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise PlayError(f"Sin respuesta de Google Play ({method} {path.split('/tokens/')[0]})") from exc
    if response.status_code == 401:
        _token_cache.update(token=None, expires_at=0.0)
    # 400/404/410: el token no existe, no es de esta app o de ese producto, o ya caducó.
    if response.status_code in (400, 404, 410):
        logger.warning("Google Play no reconoce la compra: %s %s", response.status_code, response.text[:300])
        raise InvalidPurchase("Google Play no reconoce la compra")
    if not response.ok:
        logger.error("Google Play respondió %s: %s", response.status_code, response.text[:300])
        raise PlayError(f"Google Play respondió {response.status_code}")
    return response.json() if response.content else {}


def get_subscription(token):
    return _call("GET", f"purchases/subscriptionsv2/tokens/{quote(token, safe='')}")


def get_product(product_id, token):
    return _call("GET", f"purchases/products/{quote(product_id, safe='')}/tokens/{quote(token, safe='')}")


def _acknowledge(kind, product_id, token):
    """Confirma la compra para que Google no la reembolse. La app también la confirma al
    terminarla: si esta llamada falla no se pierde nada."""
    try:
        _call("POST", f"purchases/{kind}/{quote(product_id, safe='')}/tokens/{quote(token, safe='')}:acknowledge", {})
    except (PlayError, InvalidPurchase):
        logger.warning("No se pudo confirmar en Google Play la compra de %s", product_id)


def cancel_renewal(local):
    """Apaga la renovación de una suscripción automática (al borrar la cuenta)."""
    if local.play_product_id != SUBSCRIPTION_PRODUCT or not local.play_purchase_token:
        return
    try:
        _call("POST", f"purchases/subscriptions/{SUBSCRIPTION_PRODUCT}/tokens/{quote(local.play_purchase_token, safe='')}:cancel", {})
    except InvalidPurchase:
        # Ya no existe en Google: no hay nada que cobrar.
        return


# ── Empezar una compra ──────────────────────────────────────────────────────

def start_subscription(*, subscriber, recipient, tier):
    """Registro pendiente de la suscripción (para uno mismo) o del mes de regalo (para otro).

    Devuelve (registro, product_id, base_plan_id o None). Lanza ValueError si el nivel no existe.
    """
    if subscriber.pk == recipient.pk:
        plan = SUBSCRIPTION_TIERS.get(tier)
        if not plan:
            raise ValueError("Elige uno de los niveles de la suscripción.")
        product_id, amount_cents, auto_renew = SUBSCRIPTION_PRODUCT, SUBSCRIPTION_PLANS[plan], True
    else:
        plan = None
        product_id = GIFT_TIERS.get(tier)
        if not product_id:
            raise ValueError("Elige uno de los niveles del mes de regalo.")
        amount_cents, auto_renew = GIFT_PRODUCTS[product_id], False
    local = Subscription.objects.create(
        subscriber=subscriber,
        recipient=recipient,
        amount_cents=amount_cents,
        currency=MXN,
        auto_renew=auto_renew,
        provider=PLAY,
        play_product_id=product_id,
    )
    return local, product_id, plan


def start_support(*, supporter, task, tier):
    """Registro pendiente de un apoyo a una petición. Lanza ValueError si el nivel no existe."""
    product_id = SUPPORT_TIERS.get(tier)
    if not product_id:
        raise ValueError("Elige uno de los montos del apoyo.")
    local = PetitionSupport.objects.create(
        task=task,
        supporter=supporter,
        amount_cents=SUPPORT_PRODUCTS[product_id],
        currency=MXN,
        provider=PLAY,
        play_product_id=product_id,
    )
    return local, product_id


# ── Confirmar una compra ────────────────────────────────────────────────────

def _ensure_token_free(local, token):
    """Un token de compra solo vale para un registro (que no se cobre una vez y se dé dos)."""
    if not token or len(token) > 512:
        raise InvalidPurchase("Falta el token de la compra")
    taken = (
        Subscription.objects.filter(play_purchase_token=token).exclude(pk=local.pk).exists()
        or PetitionSupport.objects.filter(play_purchase_token=token).exclude(pk=local.pk).exists()
    )
    if taken or (local.play_purchase_token and local.play_purchase_token != token):
        raise InvalidPurchase("Esa compra ya está registrada")


def _check_owner(local, user, profile_id, account_id):
    if profile_id != str(local.pk) or account_id != account_id_for(user):
        raise InvalidPurchase("La compra no es de este registro")


def confirm_subscription(local, token):
    """Verifica y aplica la compra de una suscripción o de un mes de regalo."""
    if local.provider != PLAY:
        raise InvalidPurchase("No es una compra de Google Play")
    _ensure_token_free(local, token)
    if local.play_product_id == SUBSCRIPTION_PRODUCT:
        data = get_subscription(token)
        ids = data.get("externalAccountIdentifiers") or {}
        _check_owner(local, local.subscriber, ids.get("obfuscatedExternalProfileId"), ids.get("obfuscatedExternalAccountId"))
        return _apply_subscription(local, data, token)
    data = get_product(local.play_product_id, token)
    _check_owner(local, local.subscriber, data.get("obfuscatedExternalProfileId"), data.get("obfuscatedExternalAccountId"))
    return _apply_gift(local, data, token)


def confirm_support(local, token):
    """Verifica y aplica la compra de un apoyo a una petición."""
    if local.provider != PLAY:
        raise InvalidPurchase("No es una compra de Google Play")
    _ensure_token_free(local, token)
    data = get_product(local.play_product_id, token)
    _check_owner(local, local.supporter, data.get("obfuscatedExternalProfileId"), data.get("obfuscatedExternalAccountId"))
    return _apply_support(local, data, token)


def _apply_subscription(local, data, token):
    line = (data.get("lineItems") or [{}])[0]
    product_id = line.get("productId")
    plan = (line.get("offerDetails") or {}).get("basePlanId")
    if product_id != SUBSCRIPTION_PRODUCT or plan not in SUBSCRIPTION_PLANS:
        raise InvalidPurchase("La compra no es de la suscripción mensual")
    state = data.get("subscriptionState")
    with transaction.atomic():
        local = Subscription.objects.select_for_update().get(pk=local.pk)
        was_active = local.is_active
        local.play_purchase_token = token
        local.play_order_id = line.get("latestSuccessfulOrderId") or data.get("latestOrderId") or local.play_order_id
        local.amount_cents = SUBSCRIPTION_PLANS[plan]
        local.currency = MXN
        local.status = SUBSCRIPTION_STATES.get(state, local.status)
        local.current_period_end = parse_datetime(line.get("expiryTime") or "") or local.current_period_end
        local.auto_renew = bool((line.get("autoRenewingPlan") or {}).get("autoRenewEnabled"))
        local.play_checked_at = timezone.now()
        local.save()
    after_status_change(local, was_active)
    if data.get("acknowledgementState") == "ACKNOWLEDGEMENT_STATE_PENDING" and local.is_active:
        _acknowledge("subscriptions", product_id, token)
    return local


def _apply_gift(local, data, token):
    state = data.get("purchaseState")
    just_paid = False
    with transaction.atomic():
        local = Subscription.objects.select_for_update().get(pk=local.pk)
        was_active = local.is_active
        local.play_purchase_token = token
        local.play_order_id = data.get("orderId") or local.play_order_id
        if local.status == Subscription.STATUS_PENDING:
            if state == PRODUCT_PURCHASED:
                # El mes cuenta desde que el pago se completa (un pago en efectivo tarda días).
                local.status = "active"
                local.current_period_end = timezone.now() + relativedelta(months=1)
                just_paid = True
            elif state == PRODUCT_CANCELED:
                local.status = "canceled"
        local.play_checked_at = timezone.now()
        local.save()
        if just_paid:
            record_play_gift(local, data)
    after_status_change(local, was_active)
    if state == PRODUCT_PURCHASED and data.get("acknowledgementState") == 0:
        _acknowledge("products", local.play_product_id, token)
    return local


def _apply_support(local, data, token):
    state = data.get("purchaseState")
    just_paid = False
    with transaction.atomic():
        local = PetitionSupport.objects.select_for_update(of=("self",)).select_related("task__user", "supporter").get(pk=local.pk)
        local.play_purchase_token = token
        local.play_order_id = data.get("orderId") or local.play_order_id
        if local.status == PetitionSupport.STATUS_PENDING:
            if state == PRODUCT_PURCHASED:
                local.status = PetitionSupport.STATUS_PAID
                local.paid_at = timezone.now()
                just_paid = True
            elif state == PRODUCT_CANCELED:
                local.status = PetitionSupport.STATUS_EXPIRED
        local.save()
    if just_paid:
        notify_support_paid(local)
    if state == PRODUCT_PURCHASED and data.get("acknowledgementState") == 0:
        _acknowledge("products", local.play_product_id, token)
    return local


# ── Mantener al día las suscripciones automáticas ───────────────────────────

def refresh_subscription(local):
    """Vuelve a leer de Google una suscripción automática (renovación, cancelación...)."""
    if local.provider != PLAY or local.play_product_id != SUBSCRIPTION_PRODUCT or not local.play_purchase_token:
        return local
    try:
        data = get_subscription(local.play_purchase_token)
    except InvalidPurchase:
        # Google ya no la tiene (caducó hace mucho): terminó.
        was_active = local.is_active
        Subscription.objects.filter(pk=local.pk).update(status="canceled", auto_renew=False, play_checked_at=timezone.now())
        local.refresh_from_db()
        return after_status_change(local, was_active)
    return _apply_subscription(local, data, local.play_purchase_token)


def refresh_lapsed(queryset):
    """Las suscripciones automáticas de `queryset` que parecen vencidas se vuelven a leer de
    Google: puede que se hayan renovado y la notificación no haya llegado."""
    if not play_configured():
        return
    now = timezone.now()
    lapsed = (
        queryset.filter(
            provider=PLAY,
            play_product_id=SUBSCRIPTION_PRODUCT,
            status__in=Subscription.ACTIVE_STATUSES,
            current_period_end__lte=now,
        )
        .exclude(play_purchase_token=None)
        .filter(Q(play_checked_at__isnull=True) | Q(play_checked_at__lte=now - RECHECK_AFTER))
    )
    for local in lapsed[:RECHECK_BATCH]:
        try:
            refresh_subscription(local)
        except (PlayError, PlayUnavailable):
            Subscription.objects.filter(pk=local.pk).update(play_checked_at=now)
            logger.warning("No se pudo releer de Google Play la suscripción %s", local.pk)


# ── Notificaciones en tiempo real (RTDN) ────────────────────────────────────

def handle_notification(message):
    """Procesa una notificación ya decodificada. Devuelve el registro tocado, si hay."""
    if message.get("packageName") not in (None, settings.GOOGLE_PLAY_PACKAGE_NAME):
        return None
    if "subscriptionNotification" in message:
        return _on_subscription_token((message["subscriptionNotification"] or {}).get("purchaseToken"))
    if "oneTimeProductNotification" in message:
        notification = message["oneTimeProductNotification"] or {}
        return _on_product_token(notification.get("sku"), notification.get("purchaseToken"))
    if "voidedPurchaseNotification" in message:
        return handle_voided((message["voidedPurchaseNotification"] or {}).get("purchaseToken"))
    return None  # testNotification y otras.


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _on_subscription_token(token):
    if not token:
        return None
    data = get_subscription(token)
    local = Subscription.objects.filter(play_purchase_token=token).first() or _subscription_for_new_token(data)
    if local is None:
        logger.info("Notificación de una suscripción de Play sin registro local")
        return None
    return _apply_subscription(local, data, token)


def _subscription_for_new_token(data):
    """Registro de un token que todavía no conocemos: una compra recién hecha cuya
    confirmación no ha llegado, o una que reemplaza a otra (se volvió a suscribir)."""
    linked = data.get("linkedPurchaseToken")
    if linked:
        local = Subscription.objects.filter(play_purchase_token=linked).first()
        if local:
            return local
    ids = data.get("externalAccountIdentifiers") or {}
    local_id = _uuid_or_none(ids.get("obfuscatedExternalProfileId"))
    if local_id:
        local = Subscription.objects.filter(
            pk=local_id, provider=PLAY, play_product_id=SUBSCRIPTION_PRODUCT, play_purchase_token=None,
        ).select_related("subscriber").first()
        if local and ids.get("obfuscatedExternalAccountId") == account_id_for(local.subscriber):
            return local
    return None


def _on_product_token(product_id, token):
    if not token or not product_id:
        return None
    if product_id in GIFT_PRODUCTS:
        model, confirm, apply = Subscription, confirm_subscription, _apply_gift
    elif product_id in SUPPORT_PRODUCTS:
        model, confirm, apply = PetitionSupport, confirm_support, _apply_support
    else:
        return None
    local = model.objects.filter(play_purchase_token=token).first()
    if local:
        return apply(local, get_product(product_id, token), token)
    data = get_product(product_id, token)
    local_id = _uuid_or_none(data.get("obfuscatedExternalProfileId"))
    local = model.objects.filter(pk=local_id, provider=PLAY, play_product_id=product_id).first() if local_id else None
    if local is None:
        logger.info("Notificación de una compra de Play sin registro local (%s)", product_id)
        return None
    return confirm(local, token)


def handle_voided(token):
    """Una compra reembolsada o anulada: se quita lo que dio."""
    if not token:
        return None
    touched = None
    for local in Subscription.objects.filter(play_purchase_token=token):
        was_active = local.is_active
        local.status = "canceled"
        local.auto_renew = False
        local.save(update_fields=["status", "auto_renew", "updated_at"])
        reverse_play(local)
        touched = after_status_change(local, was_active)
    for local in PetitionSupport.objects.filter(play_purchase_token=token):
        local.status = PetitionSupport.STATUS_REFUNDED
        local.save(update_fields=["status", "updated_at"])
        touched = local
    return touched
