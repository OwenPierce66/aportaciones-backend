from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api import models as ms

User = get_user_model()


class FeedTopicsTests(TestCase):
    """Temas elegidos la primera vez y el modo "Mis temas" del Inicio."""

    def setUp(self):
        self.user = User.objects.create_user(email="nuevo@example.com", password="x", username="nuevo")
        self.author = User.objects.create_user(email="autor@example.com", password="x", username="autor")
        self.health = ms.Task.objects.create(user=self.author, title="Comer bien", pch="consejos", categories="Salud,Nutrición")
        self.money = ms.Task.objects.create(user=self.author, title="Ahorrar", pch="consejos", categories="Finanzas")
        self.story = ms.Task.objects.create(user=self.author, title="Mi historia", pch="historias", categories="Viajes")
        self.similar = ms.Task.objects.create(user=self.author, title="Parecida", pch="consejos", categories="Saludable")
        ms.NewCategory.objects.create(name="Deportes", description="Todo de deportes")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.url = reverse("feed-topics")

    def ids(self, params):
        data = self.client.get(reverse("task-list-create"), params).data
        items = data.get("results", data) if isinstance(data, dict) else data
        return {str(item["id"]) for item in items}

    def test_new_account_has_not_chosen(self):
        response = self.client.get(self.url, {"with_options": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data["topics"])
        names = [option["name"] for option in response.data["options"]]
        self.assertEqual(names[0], "Deportes")  # el catálogo va primero
        self.assertIn("Salud", names)
        self.assertIn("Finanzas", names)

    def test_save_cleans_and_dedupes(self):
        response = self.client.put(self.url, {"topics": ["  Salud ", "salud", "", "Historias"]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["topics"], ["Salud", "Historias"])
        self.assertEqual(self.client.get(self.url).data["topics"], ["Salud", "Historias"])
        self.assertEqual(self.client.put(self.url, {"topics": "Salud"}, format="json").status_code, 400)

    def test_skipping_saves_an_empty_list(self):
        self.client.put(self.url, {"topics": []}, format="json")
        self.assertEqual(self.client.get(self.url).data["topics"], [])
        self.assertEqual(self.ids({"my_topics": "1"}), self.ids({}))

    def test_my_topics_filters_by_category_word_or_type(self):
        self.client.put(self.url, {"topics": ["Salud", "historias"]}, format="json")
        # "Saludable" no cuenta como "Salud": la palabra va completa.
        self.assertEqual(self.ids({"my_topics": "1"}), {str(self.health.id), str(self.story.id)})
        self.assertIn(str(self.money.id), self.ids({}))

    def test_my_topics_also_filters_shared_tasks(self):
        shared_health = ms.SharedTask.objects.create(task=self.health, shared_by=self.author)
        ms.SharedTask.objects.create(task=self.money, shared_by=self.author)
        self.client.put(self.url, {"topics": ["Salud"]}, format="json")
        data = self.client.get(reverse("shared-task-list-create"), {"my_topics": "1"}).data
        items = data.get("results", data) if isinstance(data, dict) else data
        self.assertEqual({str(item["id"]) for item in items}, {str(shared_health.id)})

    def test_start_mode_defaults_to_general(self):
        self.assertEqual(self.client.get(self.url).data["start_mode"], "general")

    def test_start_mode_can_be_saved_alone_and_keeps_topics(self):
        self.client.put(self.url, {"topics": ["Salud"]}, format="json")
        response = self.client.put(self.url, {"start_mode": "temas"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data, {"topics": ["Salud"], "start_mode": "temas"})
        # Guardar solo los temas no cambia el modo de inicio.
        self.client.put(self.url, {"topics": ["Salud", "Finanzas"]}, format="json")
        data = self.client.get(self.url).data
        self.assertEqual(data["start_mode"], "temas")
        self.assertEqual(data["topics"], ["Salud", "Finanzas"])
        # Los dos juntos (elegir temas y empezar con ellos en un solo paso).
        response = self.client.put(self.url, {"topics": ["Viajes"], "start_mode": "general"}, format="json")
        self.assertEqual(response.data, {"topics": ["Viajes"], "start_mode": "general"})

    def test_start_mode_rejects_unknown_values(self):
        self.assertEqual(self.client.put(self.url, {"start_mode": "siguiendo"}, format="json").status_code, 400)
        self.assertEqual(self.client.put(self.url, {}, format="json").status_code, 400)
        self.assertEqual(self.client.get(self.url).data["start_mode"], "general")

    def test_start_mode_is_per_account(self):
        self.client.put(self.url, {"start_mode": "temas"}, format="json")
        other = APIClient()
        other.force_authenticate(self.author)
        self.assertEqual(other.get(self.url).data["start_mode"], "general")

    def test_my_topics_can_use_only_some_of_mine(self):
        import json
        self.client.put(self.url, {"topics": ["Salud", "Historias"]}, format="json")
        # Quitó "Historias" de los marcados en el Inicio: solo Salud.
        only_health = self.ids({"my_topics": "1", "topics": json.dumps(["salud"])})
        self.assertEqual(only_health, {str(self.health.id)})
        # Un tema que no es suyo no se cuela.
        self.assertEqual(self.ids({"my_topics": "1", "topics": json.dumps(["Finanzas"])}), self.ids({}))
        # Lista rota: usa todos sus temas.
        self.assertEqual(
            self.ids({"my_topics": "1", "topics": "{roto"}),
            {str(self.health.id), str(self.story.id)},
        )
