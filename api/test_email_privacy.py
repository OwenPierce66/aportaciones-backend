"""El correo de una persona solo lo reciben ella misma y la administración."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api import models as ms
from massaging.models import Group, GroupMembership, GroupMessage, Message

User = get_user_model()

SECRET = "correo.secreto@example.com"


class EmailPrivacyTests(TestCase):
    def setUp(self):
        # Sin nombre de usuario, como las cuentas recién creadas con Google.
        self.nameless = User.objects.create_user(email="sin.usuario@example.com", password="test-password")
        self.ana = User.objects.create_user(
            username="ana", email=SECRET, password="test-password", first_name="Ana",
        )
        self.luis = User.objects.create_user(username="luis", email="luis@example.com", password="test-password")
        self.client = APIClient()
        self.client.force_authenticate(self.luis)

        self.task = ms.Task.objects.create(user=self.ana, title="Tarea de Ana", description="ana", categories="Salud")
        self.shared = ms.SharedTask.objects.create(task=self.task, shared_by=self.ana)
        self.comment = ms.NewPeticionCommentPost.objects.create(post=self.task, created_by=self.ana, text="hola")
        ms.SharedTaskComment.objects.create(shared_task=self.shared, created_by=self.ana, text="hola")
        self.post = ms.Postt.objects.create(user=self.ana, title="Foro", content="hola")
        ms.Like.objects.create(user=self.ana, task=self.task)
        ms.Follow.objects.create(follower=self.luis, following=self.ana)
        ms.Follow.objects.create(follower=self.ana, following=self.luis)
        ms.pFavorito.objects.create(user=self.luis, perfil=self.ana)
        ms.UserRecommendation.objects.create(recommender=self.ana, recommended=self.luis)

        Message.objects.create(sender=self.ana, receiver=self.luis, content="hola")
        self.group = Group.objects.create(name="Grupo", created_by=self.ana)
        for person in (self.ana, self.luis):
            GroupMembership.objects.create(group=self.group, user=person)
        GroupMessage.objects.create(group=self.group, sender=self.ana, content="hola")

    def test_nobody_else_receives_the_email(self):
        ana, luis, task = self.ana.pk, self.luis.pk, self.task.pk
        pages = [
            (reverse("user-by-username", args=["ana"]), {}),
            (reverse("user-social-stats", args=[ana]), {}),
            (reverse("user-followers", args=[luis]), {}),
            (reverse("user-following", args=[luis]), {}),
            (reverse("user-favorited-by", args=[ana]), {}),
            (reverse("user-recommendations", args=[luis]), {}),
            (reverse("user-activity", args=[ana]), {}),
            ("/api/search/directory/", {"q": "ana"}),
            ("/api/search/directory/", {"q": "", "scope": "profiles"}),
            ("/api/pfavoritos/listar/", {}),
            (reverse("task-list-create"), {}),
            (reverse("feed"), {}),
            (reverse("task-detail", args=[task]), {}),
            (reverse("task-likers", args=[task]), {}),
            (reverse("task-sharers", args=[task]), {}),
            (reverse("task-comments", args=[task]), {}),
            (reverse("shared-task-list-create"), {}),
            (reverse("shared-task-detail", args=[self.shared.pk]), {}),
            (reverse("shared-task-comments", args=[self.shared.pk]), {}),
            (reverse("post-list-create"), {}),
            (reverse("post-detail", args=[self.post.pk]), {}),
            (reverse("list-users"), {}),
            (reverse("user-list"), {}),
            (reverse("unified-conversations"), {}),
            (reverse("message-list"), {"user_id": str(ana)}),
            (reverse("list-groups"), {}),
            (reverse("group-messages", args=[self.group.pk]), {}),
            (reverse("notification-list"), {}),
        ]
        seen_ana = 0
        for url, params in pages:
            with self.subTest(url=url, params=params):
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200, getattr(response, "data", None))
                body = response.content.decode()
                self.assertNotIn(SECRET, body)
                self.assertNotIn("sin.usuario@example.com", body)
                seen_ana += str(ana) in body
        # Que la prueba de verdad esté viendo a Ana y no listas vacías.
        self.assertGreater(seen_ana, 15)

    def test_the_owner_still_receives_their_own_email(self):
        self.client.force_authenticate(self.ana)
        me = reverse("user-me")
        self.assertEqual(self.client.get(me).data["email"], SECRET)
        saved = self.client.patch(me, {"first_name": "Ana María"}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["email"], SECRET)

    def test_admins_still_see_emails_in_their_panel(self):
        self.luis.is_staff = True
        self.luis.save(update_fields=["is_staff"])
        response = self.client.get("/api/admin/users/", {"search": "ana"})
        self.assertIn(SECRET, response.content.decode())

    def test_people_without_username_are_never_named_by_their_email(self):
        self.assertEqual(self.nameless.public_name, "Usuario")
        self.nameless.first_name, self.nameless.last_name = "Sol", "Ruiz"
        self.assertEqual(self.nameless.public_name, "Sol Ruiz")
        self.assertEqual(self.ana.public_name, "ana")

        # El chat la nombra igual.
        self.nameless.save()
        Message.objects.create(sender=self.nameless, receiver=self.luis, content="hola")
        body = self.client.get(reverse("unified-conversations")).content.decode()
        self.assertNotIn("sin.usuario@example.com", body)
        self.assertIn("Sol Ruiz", body)
