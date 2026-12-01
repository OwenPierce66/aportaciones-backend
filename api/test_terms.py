"""Términos de uso: se aceptan antes de publicar."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import get_resolver, reverse
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from api import models as ms
from api import terms

User = get_user_model()


def session_of(user):
    """Como la app: con su token (force_authenticate se salta la autenticación)."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(user).access_token}")
    return client


class TermsTests(TestCase):
    def setUp(self):
        cache.clear()  # Los límites por IP del registro.
        self.user = User.objects.create_user(username="ana", email="ana@example.com", password="test-password")
        self.client = session_of(self.user)

    def accept(self, version=terms.TERMS_VERSION):
        return self.client.post(reverse("accept-terms"), {"version": version}, format="json")

    def test_publishing_without_accepting_is_rejected_and_then_works(self):
        task = ms.Task.objects.create(user=self.user, title="T", description="x")
        other = User.objects.create_user(username="luis", email="luis@example.com", password="test-password")
        attempts = [
            ("post", reverse("post-list-create"), {"title": "t", "content": "c"}),
            ("post", reverse("task-comments", args=[task.pk]), {"text": "hola"}),
            ("post", reverse("message-list"), {"receiver": str(other.pk), "content": "hola"}),
            ("patch", reverse("user-me"), {"first_name": "Ana"}),
        ]
        for method, url, data in attempts:
            with self.subTest(url=url):
                response = getattr(self.client, method)(url, data, format="json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.data["code"], "terms_required")
                self.assertIn("términos de uso", response.data["detail"])
        self.assertFalse(ms.Postt.objects.exists())

        self.assertEqual(self.accept().status_code, 200)
        for method, url, data in attempts:
            with self.subTest(url=url):
                self.assertIn(getattr(self.client, method)(url, data, format="json").status_code, (200, 201))

    def test_reading_and_leaving_do_not_need_them(self):
        self.assertEqual(self.client.get(reverse("feed")).status_code, 200)
        self.assertEqual(self.client.get(reverse("post-list-create")).status_code, 200)
        # Reportar, bloquear y borrar la cuenta tampoco.
        other = User.objects.create_user(username="luis", email="luis@example.com", password="test-password")
        self.assertEqual(self.client.post(reverse("user-block", args=[other.pk])).status_code, 200)
        self.assertEqual(self.client.post(
            reverse("user-report-create"), {"target_type": "user", "target_id": str(other.pk), "reason": "x"}, format="json",
        ).status_code, 201)
        self.assertEqual(
            self.client.post(reverse("user-delete"), {"password": "test-password"}, format="json").status_code, 204,
        )

    def test_the_app_knows_if_they_are_accepted(self):
        me = self.client.get(reverse("user-me")).data
        self.assertFalse(me["terms_accepted"])
        self.assertEqual(me["terms_version"], terms.TERMS_VERSION)
        self.accept(me["terms_version"])
        self.assertTrue(self.client.get(reverse("user-me")).data["terms_accepted"])
        self.user.refresh_from_db()
        self.assertEqual(self.user.terms_version, terms.TERMS_VERSION)
        self.assertIsNotNone(self.user.terms_accepted_at)

    def test_an_old_version_is_not_enough(self):
        self.assertEqual(self.accept("2020-01-01").status_code, 400)
        self.user.terms_version = "2020-01-01"
        self.user.save(update_fields=["terms_version"])
        self.assertEqual(
            self.client.post(reverse("post-list-create"), {"title": "t", "content": "c"}, format="json").status_code, 403,
        )

    def test_they_can_be_accepted_when_creating_the_account(self):
        for number, (extra, accepted) in enumerate((({"accepted_terms": True}, True), ({}, False), ({"accepted_terms": False}, False))):
            response = APIClient().post(reverse("register"), {
                "email": f"nueva{number}@example.com", "username": f"nueva{number}", "password": "Una-clave-larga-9", **extra,
            }, format="json")
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(terms.has_accepted(User.objects.get(username=f"nueva{number}")), accepted)

    def test_every_publishing_route_exists(self):
        names = {name for name in get_resolver().reverse_dict if isinstance(name, str)}
        self.assertEqual(terms.PUBLISHING_ROUTES - names, set())


class TermsPageTests(TestCase):
    def get(self):
        response = APIClient().get(reverse("terms-page"))
        self.assertEqual(response.status_code, 200)
        return response

    @override_settings(SUPPORT_EMAIL="ayuda@example.com", PRIVACY_RESPONSIBLE_NAME="Persona Responsable")
    def test_has_what_google_play_asks_for(self):
        response = self.get()
        for text in (
            "Términos de uso de Aportaciones", "13 años o más", "Lo recibe quien administra Aportaciones", "Qué no está permitido", "Reportar", "Bloquear",
            # Normas de protección de menores, con su contacto.
            'id="proteccion-menores"', "CSAE", "CSAM", "mailto:ayuda@example.com", "Persona Responsable",
            reverse("privacy-policy-page"), reverse("account-deletion-page"),
        ):
            self.assertContains(response, text)

    @override_settings(SUPPORT_EMAIL="", PRIVACY_RESPONSIBLE_NAME="")
    def test_without_settings_it_points_to_the_store_listing(self):
        response = self.get()
        self.assertContains(response, "ficha de Aportaciones en Google Play")
        self.assertNotContains(response, "mailto:")

    def test_the_privacy_policy_links_to_the_child_safety_rules(self):
        response = APIClient().get(reverse("privacy-policy-page"))
        self.assertContains(response, f"{reverse('terms-page')}#proteccion-menores")
