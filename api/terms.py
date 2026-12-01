"""Términos de uso: quién los aceptó y qué no se puede hacer sin aceptarlos.

Google Play pide que cada persona los acepte antes de publicar. La app los pide al crear la
cuenta o al entrar (Google, o cuando cambian), y el servidor no deja publicar sin aceptarlos:
responde 403 con `code: "terms_required"` y la app muestra la pantalla para aceptarlos.

Si los términos (templates/api/terms.html) cambian de forma importante, cambia TERMS_VERSION:
todas las personas tendrán que aceptarlos otra vez.

Aquí no se importan vistas de REST framework: este archivo se carga mientras se arma (es la
autenticación por defecto). Las rutas están en terms_views.py.
"""
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication

TERMS_VERSION = "2026-12-01"
MINIMUM_AGE = 13

# Rutas (POST, PUT o PATCH) con las que se publica o se escribe a alguien.
PUBLISHING_ROUTES = frozenset({
    "task-list-create", "task-detail", "task-tags", "story-list-create", "story-share-task",
    "task-comments", "task-comment-detail",
    "shared-task-list-create", "shared-task-detail", "shared-task-comments", "shared-task-comment-detail",
    "post-list-create", "post-detail",
    "user-recommendations", "user-me",
    "group-list", "group-detail",
    "message-list", "update-message", "create-group", "send-group-message", "update-group-message",
})
WRITES = frozenset({"POST", "PUT", "PATCH"})


class TermsRequired(PermissionDenied):
    def __init__(self):
        super().__init__({
            "detail": "Para publicar, primero acepta los términos de uso. Si no te aparecen, actualiza la app.",
            "code": "terms_required",
        })


def has_accepted(user):
    return user.terms_version == TERMS_VERSION


def accept(user):
    user.terms_version = TERMS_VERSION
    user.terms_accepted_at = timezone.now()
    user.save(update_fields=["terms_version", "terms_accepted_at"])


class TermsAwareJWTAuthentication(JWTAuthentication):
    """La sesión de siempre; para publicar, además hay que haber aceptado los términos."""

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None or request.method not in WRITES:
            return result
        match = request.resolver_match
        if match and match.url_name in PUBLISHING_ROUTES and not has_accepted(result[0]):
            raise TermsRequired()
        return result
