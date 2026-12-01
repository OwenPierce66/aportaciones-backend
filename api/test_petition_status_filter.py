from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api import models as ms

User = get_user_model()


class PetitionStatusFilterTests(TestCase):
    """En PETICIONES se filtra por Aprobadas / En proceso; sin ninguna salen todas."""

    def setUp(self):
        cache.clear()
        self.reader = User.objects.create_user(email="lector@example.com", password="x", username="lector")
        author = User.objects.create_user(email="autora@example.com", password="x", username="autora")
        task = lambda title, pch, categories: ms.Task.objects.create(  # noqa: E731
            user=author, title=title, pch=pch, categories=categories,
        )
        # Una petición nueva no lleva etiqueta de estado: está en proceso.
        self.new_petition = task("Bache en mi calle", "peticiones", "Calles")
        self.revoked = task("Luminaria", "peticiones", "Calles, Procesando")
        self.approved = task("Parque limpio", "peticiones", "Parques, aprobada")
        self.podcast_pending = task("Entrevista", "peticiones", "Grabar Podcast, Procesando")
        self.podcast_approved = task("Entrevista 2", "peticiones", "Grabar Podcast, aprobada")
        self.tip = task("Comer bien", "consejos", "Salud")
        self.client = APIClient()
        self.client.force_authenticate(self.reader)

    def ids(self, url_name="task-list-create", **params):
        response = self.client.get(reverse(url_name), params)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data
        items = data.get("results", data) if isinstance(data, dict) else data
        return {str(item["id"]) for item in items}

    def expected(self, *tasks):
        return {str(task.id) for task in tasks}

    def test_without_status_every_petition_is_listed(self):
        self.assertEqual(self.ids(pch="peticiones"), self.expected(
            self.new_petition, self.revoked, self.approved, self.podcast_pending, self.podcast_approved,
        ))

    def test_approved_lists_only_approved_petitions(self):
        self.assertEqual(self.ids(pch="peticiones", status="Aprobada"), self.expected(
            self.approved, self.podcast_approved,
        ))

    def test_in_process_includes_new_petitions_without_the_tag(self):
        expected = self.expected(self.new_petition, self.revoked, self.podcast_pending)
        self.assertEqual(self.ids(pch="peticiones", status="Procesando"), expected)
        self.assertEqual(self.ids(pch="peticiones", status="En proceso"), expected)

    def test_status_combines_with_a_category(self):
        self.assertEqual(self.ids(pch="peticiones", status="Procesando", category="Calles"), self.expected(
            self.new_petition, self.revoked,
        ))
        self.assertEqual(self.ids(pch="peticiones", status="Aprobada", category="Grabar Podcast"), self.expected(
            self.podcast_approved,
        ))

    def test_in_process_never_lists_tips_or_stories(self):
        self.assertNotIn(str(self.tip.id), self.ids(status="Procesando"))

    def test_shared_petitions_follow_the_same_status(self):
        sharer = User.objects.create_user(email="comparte@example.com", password="x", username="comparte")
        shared_new = ms.SharedTask.objects.create(task=self.new_petition, shared_by=sharer)
        shared_approved = ms.SharedTask.objects.create(task=self.approved, shared_by=sharer)
        self.assertEqual(
            self.ids("shared-task-list-create", pch="peticiones", status="Procesando"),
            self.expected(shared_new),
        )
        self.assertEqual(
            self.ids("shared-task-list-create", pch="peticiones", status="Aprobada"),
            self.expected(shared_approved),
        )
