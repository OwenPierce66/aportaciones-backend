"""Bloquear personas.

Quien bloquea y la persona bloqueada dejan de verse: publicaciones, historias, comentarios,
foro, compartidas, perfil, búsqueda y avisos, y no pueden escribirse, seguirse, etiquetarse,
invitarse ni pagarse. No se avisa a nadie y se puede deshacer.

Al bloquear se quitan los seguimientos, favoritos y recomendaciones entre ambas personas, y
las suscripciones de una a la otra dejan de renovarse (nadie paga por un perfil que no ve).

Quien modera (staff) sigue viendo a quien lo bloqueó: si no, bloquear serviría para esconderse
de la moderación. Sí deja de ver a quien bloquee.

Los avisos de trabajo (moderación, grupos, pagos) llegan aunque haya un bloqueo.
"""
import logging

import stripe
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.db.models.manager import BaseManager
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import models as ms

logger = logging.getLogger(__name__)

NOT_AVAILABLE = "Esta persona no está disponible."

# Avisos que no dependen de la relación entre las dos personas.
WORK_NOTIFICATIONS = (
    "task_hidden_by_admin",
    "task_unhidden_by_admin",
    "task_approved",
    "podcast_approved",
    "podcast_invitation_response",
    "app_like_request",
    "group_join_request",
    "group_join_approved",
    "group_admin",
    "group_post_pending",
    "group_post_approved",
    "group_post_rejected",
    "petition_support",
    "petition_top_month",
    "subscription_gift",
    "payout_requested",
    "payout_paid",
    "payout_rejected",
)


def _is_authenticated(user):
    return user is not None and getattr(user, "is_authenticated", False)


def is_moderator(user):
    return bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))


def _blocked_by(user):
    return ms.UserBlock.objects.filter(blocker=user).values("blocked_id")


def _blockers_of(user):
    return ms.UserBlock.objects.filter(blocked=user).values("blocker_id")


def exclude_blocked(queryset, viewer, *fields):
    """Quita las filas cuya persona (`fields`: "user", "task__user"...) no puede ver `viewer`."""
    if not _is_authenticated(viewer):
        return queryset
    for field in fields:
        hidden = Q(**{f"{field}__in": _blocked_by(viewer)})
        if not is_moderator(viewer):
            hidden |= Q(**{f"{field}__in": _blockers_of(viewer)})
        queryset = queryset.exclude(hidden)
    return queryset


def hidden_ids(viewer):
    """Ids de las personas que `viewer` no puede ver."""
    if not _is_authenticated(viewer):
        return frozenset()
    ids = set(_blocked_by(viewer).values_list("blocked_id", flat=True))
    if not is_moderator(viewer):
        ids.update(_blockers_of(viewer).values_list("blocker_id", flat=True))
    return frozenset(ids)


def hidden_ids_for(request):
    """`hidden_ids` de quien consulta, una sola vez por petición (listas con respuestas anidadas)."""
    if request is None:
        return frozenset()
    if not hasattr(request, "_hidden_people"):
        request._hidden_people = hidden_ids(getattr(request, "user", None))
    return request._hidden_people


def are_blocked(one, other):
    """¿Hay un bloqueo entre estas dos personas, en cualquier dirección?"""
    one, other = getattr(one, "pk", one), getattr(other, "pk", other)
    if not one or not other or one == other:
        return False
    return ms.UserBlock.objects.filter(
        Q(blocker_id=one, blocked_id=other) | Q(blocker_id=other, blocked_id=one)
    ).exists()


def without_blocked(people, actor):
    """De un queryset de usuarios, a quiénes puede etiquetar, invitar o agregar `actor`."""
    return people.exclude(Q(pk__in=_blocked_by(actor)) | Q(pk__in=_blockers_of(actor)))


def require_not_blocked(actor, other):
    if are_blocked(actor, other):
        raise PermissionDenied(NOT_AVAILABLE)


def person_or_404(viewer, pk, *, allow_mine=False, **lookup):
    """El usuario `pk`, si `viewer` puede verlo. `allow_mine`: también si él mismo lo bloqueó
    (para ver su perfil y desbloquearlo)."""
    person = get_object_or_404(get_user_model(), pk=pk, **lookup)
    if not _is_authenticated(viewer) or person.pk == viewer.pk:
        return person
    if not allow_mine and ms.UserBlock.objects.filter(blocker=viewer, blocked=person).exists():
        raise Http404(NOT_AVAILABLE)
    if not is_moderator(viewer) and ms.UserBlock.objects.filter(blocker=person, blocked=viewer).exists():
        raise Http404(NOT_AVAILABLE)
    return person


class VisiblePeopleList(serializers.ListSerializer):
    """Lista que omite lo que escribieron personas que quien consulta no puede ver.

    `Meta.person_field` del serializer hijo: el campo con el id del autor."""

    def to_representation(self, data):
        # Un queryset ya precargado se usa tal cual: `.all()` lo volvería a consultar.
        rows = data.all() if isinstance(data, BaseManager) else data
        hidden = hidden_ids_for(self.context.get("request"))
        if hidden:
            field = getattr(getattr(self.child, "Meta", None), "person_field", "created_by_id")
            rows = [row for row in rows if getattr(row, field, None) not in hidden]
        return super().to_representation(rows)


# ── Bloquear y desbloquear ──────────────────────────────────────────────────

def _stop_renewals(blocker, person):
    """Las suscripciones de una persona a la otra ya no se renuevan. Devuelve cuántas de
    `blocker` no se pudieron apagar (el bloqueo se hace igual)."""
    from .subscriptions import SubscriptionsUnavailable, set_auto_renew

    failed = 0
    renewing = ms.Subscription.objects.filter(
        Q(subscriber=blocker, recipient=person) | Q(subscriber=person, recipient=blocker),
        auto_renew=True,
        status__in=ms.Subscription.ACTIVE_STATUSES,
    ).exclude(stripe_subscription_id="")  # Los meses de regalo de Google Play no se renuevan.
    for local in renewing:
        try:
            set_auto_renew(local, False)
        except (stripe.StripeError, SubscriptionsUnavailable):
            logger.exception("No se pudo apagar la renovación de %s al bloquear", local.pk)
            failed += local.subscriber_id == blocker.pk
    return failed


def block(blocker, person):
    """Bloquea y quita lo que unía a las dos personas. Devuelve lo mismo que `_stop_renewals`."""

    def between(one, other):
        return Q(**{one: blocker, other: person}) | Q(**{one: person, other: blocker})

    with transaction.atomic():
        ms.UserBlock.objects.get_or_create(blocker=blocker, blocked=person)
        # Uno por uno: las señales retiran también su aviso.
        for model, one, other in (
            (ms.Follow, "follower", "following"),
            (ms.pFavorito, "user", "perfil"),
            (ms.UserRecommendation, "recommender", "recommended"),
        ):
            for relation in model.objects.filter(between(one, other)):
                relation.delete()
    return _stop_renewals(blocker, person)


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
def user_block(request, user_id):
    """POST bloquea, DELETE desbloquea (idempotentes)."""
    person = get_object_or_404(get_user_model(), pk=user_id)
    if person.pk == request.user.pk:
        return Response({"detail": "No puedes bloquearte."}, status=status.HTTP_400_BAD_REQUEST)
    if request.method == "DELETE":
        ms.UserBlock.objects.filter(blocker=request.user, blocked=person).delete()
        return Response({"user_id": str(person.pk), "is_blocked": False})
    failed = block(request.user, person)
    return Response({"user_id": str(person.pk), "is_blocked": True, "renewals_failed": failed})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def blocked_people(request):
    """A quiénes bloqueé, de lo más reciente a lo más viejo."""
    from .serializers import latest_user_image_url

    rows = ms.UserBlock.objects.filter(blocker=request.user).select_related("blocked").prefetch_related(
        "blocked__fixed_images",
    )
    return Response([
        {
            "id": str(row.blocked_id),
            "username": row.blocked.username or "",
            "first_name": row.blocked.first_name or "",
            "last_name": row.blocked.last_name or "",
            "user_image": latest_user_image_url(row.blocked, request),
            "blocked_at": row.created_at,
        }
        for row in rows
    ])
