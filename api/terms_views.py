"""Términos de uso: la página pública y aceptarlos (las reglas están en terms.py)."""
from django.conf import settings
from django.shortcuts import render
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import terms


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def accept_terms(request):
    """Body: {version}. La app manda la que mostró: si ya cambió, hay que leer la nueva."""
    if request.data.get("version") != terms.TERMS_VERSION:
        return Response(
            {"detail": "Los términos cambiaron. Léelos otra vez.", "version": terms.TERMS_VERSION},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not terms.has_accepted(request.user):
        terms.accept(request.user)
    return Response({"terms_accepted": True, "version": terms.TERMS_VERSION})


def terms_page(request):
    """Términos de uso y normas de la comunidad, con las de protección de menores que Google
    Play pide a las apps de la categoría Social."""
    return render(request, "api/terms.html", {
        "support_email": settings.SUPPORT_EMAIL,
        "responsible_name": settings.PRIVACY_RESPONSIBLE_NAME,
        "responsible_address": settings.PRIVACY_RESPONSIBLE_ADDRESS,
        "minimum_age": terms.MINIMUM_AGE,
        # Los mismos números con los que se calcula el saldo (api/earnings.py).
        "commission_percent": settings.PROFILE_COMMISSION_PERCENT,
        "payout_min": settings.PAYOUT_MIN_MXN,
        "hold_stripe": settings.EARNINGS_HOLD_DAYS_STRIPE,
        "hold_play": settings.EARNINGS_HOLD_DAYS_PLAY,
    })
