from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api import models as ms

User = get_user_model()


class CategoriesPerPchTests(TestCase):
    """Cada tema (consejos/peticiones/historias) tiene sus propias categorías del filtro:
    una misma categoría vive en varios temas solo si se agregó con cada tema elegido."""

    def setUp(self):
        self.admin = User.objects.create_user(email="admin@example.com", password="x", username="admin", is_staff=True)
        self.client = APIClient()
        self.client.force_authenticate(self.admin)
        self.url = reverse("new-category-list-create")
        # Una migración ya crea "Grabar Podcast" en peticiones.
        self.podcast, _ = ms.NewCategory.objects.get_or_create(name="Grabar Podcast", pch="peticiones")
        ms.NewCategory.objects.exclude(pk=self.podcast.pk).delete()
        self.salud = ms.NewCategory.objects.create(name="Salud", pch="consejos")
        self.old_global = ms.NewCategory.objects.create(name="Deportes", pch="")

    def names(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return sorted(category["name"] for category in response.data)

    def test_each_pch_lists_only_its_own_categories(self):
        self.assertEqual(self.names(pch="peticiones"), ["Grabar Podcast"])
        self.assertEqual(self.names(pch="consejos"), ["Salud"])
        self.assertEqual(self.names(pch="historias"), [])

    def test_general_view_lists_every_category(self):
        self.assertEqual(self.names(), ["Deportes", "Grabar Podcast", "Salud"])

    def test_same_name_can_be_added_to_another_pch(self):
        response = self.client.post(self.url, {"name": "Salud", "pch": "historias"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.names(pch="historias"), ["Salud"])
        self.assertEqual(self.names(pch="consejos"), ["Salud"])

    def test_same_name_twice_in_the_same_pch_is_rejected(self):
        response = self.client.post(self.url, {"name": "salud", "pch": "consejos"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_a_category_needs_a_pch(self):
        for pch in ("", "otro"):
            response = self.client.post(self.url, {"name": "Cocina", "pch": pch}, format="json")
            self.assertEqual(response.status_code, 400, pch)
            self.assertIn("pch", response.data)
        self.assertFalse(ms.NewCategory.objects.filter(name="Cocina").exists())

    def test_subtheme_belongs_to_its_parent_pch(self):
        response = self.client.post(self.url, {"name": "Entrevistas", "parent": self.podcast.id, "pch": ""}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["pch"], "peticiones")
        self.assertEqual(response.data["parent"], self.podcast.id)
