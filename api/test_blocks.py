"""Bloquear personas: dejan de verse y de poder interactuar, en las dos direcciones."""
from datetime import timedelta
from unittest.mock import patch

import stripe
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from api import blocks
from api import models as ms
from api.notifications import create_notification
from massaging.models import Group, GroupMembership, GroupMessage, Message

User = get_user_model()
SECRET = "texto-de-ana"
PIXEL = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,"
    b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)


class BlocksBase(TestCase):
    def setUp(self):
        self.ana = User.objects.create_user(username="ana", email="ana@example.com", password="test-password")
        self.luis = User.objects.create_user(username="luis", email="luis@example.com", password="test-password")
        self.eva = User.objects.create_user(username="eva", email="eva@example.com", password="test-password")
        self.client = APIClient()
        self.client.force_authenticate(self.luis)

    def block(self, blocker=None, blocked=None):
        return blocks.block(blocker or self.luis, blocked or self.ana)

    def as_user(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client


class BlockEndpointTests(BlocksBase):
    def test_block_and_unblock_are_idempotent(self):
        url = reverse("user-block", args=[self.ana.pk])
        for _ in range(2):
            response = self.client.post(url)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data["is_blocked"])
        self.assertEqual(ms.UserBlock.objects.count(), 1)

        listed = self.client.get(reverse("blocked-people")).data
        self.assertEqual([row["username"] for row in listed], ["ana"])
        self.assertNotIn("email", listed[0])
        self.assertEqual(self.client.get(reverse("user-my-relations")).data["blocked"], [str(self.ana.pk)])

        for _ in range(2):
            self.assertFalse(self.client.delete(url).data["is_blocked"])
        self.assertEqual(self.client.get(reverse("blocked-people")).data, [])

    def test_the_other_person_does_not_know(self):
        self.client.post(reverse("user-block", args=[self.ana.pk]))
        self.assertFalse(ms.Notification.objects.filter(recipient=self.ana).exists())
        ana = self.as_user(self.ana)
        self.assertEqual(ana.get(reverse("blocked-people")).data, [])
        self.assertEqual(ana.get(reverse("user-my-relations")).data["blocked"], [])

    def test_cannot_block_oneself_nor_someone_who_does_not_exist(self):
        self.assertEqual(self.client.post(reverse("user-block", args=[self.luis.pk])).status_code, 400)
        missing = "00000000-0000-0000-0000-000000000000"
        self.assertEqual(self.client.post(reverse("user-block", args=[missing])).status_code, 404)

    def test_blocking_removes_follows_favorites_and_recommendations(self):
        ms.pFavorito.objects.create(user=self.luis, perfil=self.ana)  # También la sigue.
        ms.Follow.objects.create(follower=self.ana, following=self.luis)
        ms.UserRecommendation.objects.create(recommender=self.ana, recommended=self.luis, comment="Bien")
        ms.Follow.objects.create(follower=self.eva, following=self.ana)
        self.block()
        self.assertEqual(ms.Follow.objects.count(), 1)  # Solo el de Eva.
        self.assertFalse(ms.pFavorito.objects.exists())
        self.assertFalse(ms.UserRecommendation.objects.exists())


class BlockVisibilityTests(BlocksBase):
    """Nada de lo que escribe Ana le llega a Luis, la bloquee él o ella a él."""

    def setUp(self):
        super().setUp()
        image = SimpleUploadedFile("a.gif", PIXEL, content_type="image/gif")
        self.task = ms.Task.objects.create(
            user=self.ana, title=f"{SECRET} tarea", description="x", categories="Salud",
            latitude=19.4, longitude=-99.1,
        )
        self.story = ms.Task.objects.create(user=self.ana, title=f"{SECRET} historia", pch="historias", is_story=True, image=image)
        self.eva_task = ms.Task.objects.create(user=self.eva, title="De Eva", description="x", categories="Salud")
        self.eva_comment = ms.NewPeticionCommentPost.objects.create(post=self.eva_task, created_by=self.eva, text="de eva")
        self.comment = ms.NewPeticionCommentPost.objects.create(
            post=self.eva_task, created_by=self.ana, text=f"{SECRET} comentario",
        )
        self.reply = ms.NewPeticionCommentPost.objects.create(
            post=self.eva_task, created_by=self.ana, text=f"{SECRET} respuesta", parent=self.eva_comment,
        )
        self.shared = ms.SharedTask.objects.create(task=self.eva_task, shared_by=self.ana, description=f"{SECRET} compartida")
        self.eva_shared = ms.SharedTask.objects.create(task=self.task, shared_by=self.eva)
        self.luis_shared = ms.SharedTask.objects.create(task=self.eva_task, shared_by=self.luis)
        self.shared_comment = ms.SharedTaskComment.objects.create(
            shared_task=self.luis_shared, created_by=self.ana, text=f"{SECRET} en compartida",
        )
        self.post = ms.Postt.objects.create(user=self.ana, title=f"{SECRET} foro", content="x")
        self.eva_post = ms.Postt.objects.create(user=self.eva, title="Foro de Eva", content="x")
        ms.Postt.objects.create(user=self.ana, title="", content=f"{SECRET} en el foro", parent=self.eva_post)
        ms.Like.objects.create(user=self.ana, task=self.eva_task)
        ms.Follow.objects.create(follower=self.ana, following=self.eva)
        ms.LikeP.objects.create(user=self.ana, profile=self.eva)
        ms.UserRecommendation.objects.create(recommender=self.ana, recommended=self.eva, comment=SECRET)
        Message.objects.create(sender=self.ana, receiver=self.luis, content=f"{SECRET} mensaje")
        self.group = Group.objects.create(name="Grupo", created_by=self.eva)
        for person in (self.ana, self.luis, self.eva):
            GroupMembership.objects.create(group=self.group, user=person)
        GroupMessage.objects.create(group=self.group, sender=self.ana, content=f"{SECRET} en grupo")

    def pages(self):
        eva = self.eva.pk
        return [
            (reverse("task-list-create"), {}),
            (reverse("task-list-create"), {"user_id": str(self.ana.pk)}),
            (reverse("feed"), {}),
            (reverse("feed"), {"sort_by": "all"}),
            (reverse("story-list-create"), {}),
            (reverse("task-map"), {}),
            (reverse("shared-task-list-create"), {}),
            (reverse("post-list-create"), {}),
            (reverse("post-detail", args=[self.eva_post.pk]), {}),
            (reverse("task-detail", args=[self.eva_task.pk]), {}),
            (reverse("task-comments", args=[self.eva_task.pk]), {}),
            (reverse("shared-task-detail", args=[self.luis_shared.pk]), {}),
            (reverse("shared-task-comments", args=[self.luis_shared.pk]), {}),
            (reverse("task-likers", args=[self.eva_task.pk]), {}),
            (reverse("task-sharers", args=[self.eva_task.pk]), {}),
            (reverse("user-followers", args=[eva]), {}),
            (reverse("user-recommendations", args=[eva]), {}),
            (reverse("profile-likers", args=[eva]), {}),
            (reverse("directory-search"), {"q": "ana"}),
            (reverse("directory-search"), {"q": SECRET}),
            (reverse("directory-search"), {"q": "", "scope": "profiles"}),
            (reverse("list-users"), {}),
            (reverse("user-list"), {}),
            (reverse("unified-conversations"), {}),
            (reverse("group-messages", args=[self.group.pk]), {}),
            (reverse("notification-list"), {}),
        ]

    def seen(self, client):
        """En qué rutas sale Ana o algo suyo."""
        found = []
        for url, params in self.pages():
            response = client.get(url, params)
            self.assertEqual(response.status_code, 200, (url, getattr(response, "data", None)))
            body = response.content.decode()
            # El chat de grupo sí lista a sus integrantes; aquí se miran sus mensajes.
            if SECRET in body or str(self.ana.pk) in body:
                found.append((url, params))
        return found

    def test_without_a_block_everything_is_there(self):
        self.assertEqual(len(self.seen(self.client)), len(self.pages()))

    def test_who_blocks_stops_seeing_the_other(self):
        self.block()
        self.assertEqual(self.seen(self.client), [])

    def test_who_is_blocked_stops_seeing_who_blocked(self):
        self.block(self.ana, self.luis)
        self.assertEqual(self.seen(self.client), [])

    def test_others_still_see_everything(self):
        self.block()
        eva = self.as_user(self.eva)
        self.assertIn(SECRET, eva.get(reverse("task-list-create")).content.decode())
        self.assertIn(SECRET, eva.get(reverse("task-comments", args=[self.eva_task.pk])).content.decode())

    def test_the_cached_list_changes_at_once(self):
        url = reverse("task-list-create")
        self.assertIn(SECRET, self.client.get(url).content.decode())
        self.client.post(reverse("user-block", args=[self.ana.pk]))
        self.assertNotIn(SECRET, self.client.get(url).content.decode())
        self.client.delete(reverse("user-block", args=[self.ana.pk]))
        self.assertIn(SECRET, self.client.get(url).content.decode())

    def test_unblocking_brings_everything_back(self):
        self.block()
        self.client.delete(reverse("user-block", args=[self.ana.pk]))
        self.assertIn(SECRET, self.client.get(reverse("feed")).content.decode())
        self.assertIn(SECRET, self.client.get(reverse("unified-conversations")).content.decode())

    def test_details_are_not_found(self):
        hidden = [
            reverse("task-detail", args=[self.task.pk]),
            reverse("post-detail", args=[self.post.pk]),
            reverse("shared-task-detail", args=[self.shared.pk]),
            reverse("shared-task-detail", args=[self.eva_shared.pk]),
            reverse("task-comment-detail", args=[self.comment.pk]),
            reverse("user-followers", args=[self.ana.pk]),
            reverse("user-following", args=[self.ana.pk]),
            reverse("user-recommendations", args=[self.ana.pk]),
            reverse("user-activity", args=[self.ana.pk]),
            reverse("user-testimonials", args=[self.ana.pk]),
            reverse("favorite-collection-user", args=[self.ana.pk]),
            reverse("favorites-top-user", args=[self.ana.pk]),
            reverse("collections-user", args=[self.ana.pk]),
            reverse("subscription-user-list", args=[self.ana.pk]),
            reverse("petition-support-user-list", args=[self.ana.pk]),
        ]
        for blocker, blocked in ((self.luis, self.ana), (self.ana, self.luis)):
            ms.UserBlock.objects.all().delete()
            self.block(blocker, blocked)
            for url in hidden:
                with self.subTest(blocker=blocker.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)

    def test_who_blocked_can_open_the_profile_to_unblock_and_the_other_cannot(self):
        url = reverse("user-social-stats", args=[self.ana.pk])
        by_name = reverse("user-by-username", args=["ana"])
        self.assertFalse(self.client.get(url).data["is_blocked"])
        self.block()
        stats = self.client.get(url)
        self.assertEqual(stats.status_code, 200)
        self.assertTrue(stats.data["is_blocked"])
        self.assertEqual(stats.data["posts_count"], 0)
        self.assertEqual(self.client.get(by_name).status_code, 200)

        ana = self.as_user(self.ana)
        self.assertEqual(ana.get(reverse("user-social-stats", args=[self.luis.pk])).status_code, 404)
        self.assertEqual(ana.get(reverse("user-by-username", args=["luis"])).status_code, 404)

    def test_comment_counts_do_not_include_what_is_hidden(self):
        def count():
            return self.client.get(reverse("task-detail", args=[self.eva_task.pk])).data["comments_count"]

        self.assertEqual(count(), 3)
        self.block()
        self.assertEqual(count(), 1)

    def test_moderators_still_see_who_blocked_them(self):
        self.luis.is_staff = True
        self.luis.save(update_fields=["is_staff"])
        self.block(self.ana, self.luis)
        self.assertIn(SECRET, self.client.get(reverse("feed")).content.decode())
        self.assertEqual(self.client.get(reverse("post-detail", args=[self.post.pk])).status_code, 200)
        # Pero si quien modera bloquea, deja de ver como cualquiera.
        self.block()
        self.assertNotIn(SECRET, self.client.get(reverse("feed")).content.decode())

    def test_anonymous_visitors_are_not_affected(self):
        self.block()
        self.assertEqual(APIClient().get(reverse("feed")).status_code, 200)

    def test_notifications_already_received_are_hidden(self):
        unread = reverse("notification-unread-count")
        self.assertGreater(self.client.get(unread).data["unread_count"], 0)  # El mensaje.
        self.block()
        self.assertEqual(self.client.get(unread).data["unread_count"], 0)


class BlockInteractionTests(BlocksBase):
    """En las dos direcciones: ni Luis le hace nada a Ana ni Ana a Luis."""

    def setUp(self):
        super().setUp()
        self.content = {}
        for person in (self.ana, self.luis):
            task = ms.Task.objects.create(user=person, title="Tarea", description="x", categories="Salud")
            self.content[person.pk] = {
                "task": task,
                "comment": ms.NewPeticionCommentPost.objects.create(post=task, created_by=person, text="hola"),
                "shared": ms.SharedTask.objects.create(task=task, shared_by=person),
                "post": ms.Postt.objects.create(user=person, title="Foro", content="x"),
                "story": ms.Task.objects.create(user=person, title="Historia", pch="historias", is_story=True),
                "message": Message.objects.create(
                    sender=person, receiver=self.luis if person == self.ana else self.ana, content="hola",
                ),
            }
        self.shared_comments = {
            person.pk: ms.SharedTaskComment.objects.create(
                shared_task=self.content[person.pk]["shared"], created_by=person, text="hola",
            ) for person in (self.ana, self.luis)
        }
        self.block()

    def attempts(self, other):
        content = self.content[other.pk]
        task, shared, post = content["task"].pk, content["shared"].pk, content["post"].pk
        return [
            (reverse("user-follow-toggle", args=[other.pk]), {}),
            (reverse("user-recommendations", args=[other.pk]), {"comment": "hola"}),
            (reverse("profile-like", args=[other.pk]), {}),
            (reverse("pfavorito-add"), {"perfil_id": str(other.pk)}),
            (reverse("favorite-pin"), {"type": "profile", "target_id": str(other.pk), "is_pinned": True}),
            (reverse("task-like", args=[task]), {}),
            (reverse("task-repost", args=[task]), {}),
            (reverse("task-save", args=[task]), {}),
            (reverse("favorito-add"), {"task_id": str(task)}),
            (reverse("task-comments", args=[task]), {"text": "hola"}),
            (reverse("comment-like", args=[content["comment"].pk]), {}),
            (reverse("shared-task-list-create"), {"task_id": str(task)}),
            (reverse("shared-task-like", args=[shared]), {}),
            (reverse("shared-task-comments", args=[shared]), {"text": "hola"}),
            (reverse("shared-task-comment-like", args=[shared, self.shared_comments[other.pk].pk]), {}),
            (reverse("post-like", args=[post]), {}),
            (reverse("post-list-create"), {"content": "hola", "parent": post}),
            (reverse("story-view", args=[content["story"].pk]), {}),
            (reverse("story-share-task"), {"task_id": str(task)}),
            (reverse("message-list"), {"receiver": str(other.pk), "content": "hola"}),
            (reverse("like_unlike_message", args=[content["message"].pk]), {}),
            (reverse("task-list-create"), {"title": "T", "pch": "testimonios", "testimonial_for": str(other.pk)}),
        ]

    def test_neither_can_interact_with_the_other(self):
        messages = Message.objects.count()
        for actor, other in ((self.luis, self.ana), (self.ana, self.luis)):
            client = self.as_user(actor)
            for url, data in self.attempts(other):
                with self.subTest(actor=actor.username, url=url):
                    response = client.post(url, data, format="json")
                    self.assertIn(response.status_code, (400, 403, 404), getattr(response, "data", None))
        self.assertEqual(Message.objects.count(), messages)
        self.assertFalse(ms.Follow.objects.exists())
        self.assertFalse(ms.Like.objects.exists())
        self.assertFalse(ms.Notification.objects.filter(
            notification_type__in=["task_like", "user_follow", "task_comment", "profile_like"],
        ).exists())

    def test_the_message_explains_that_it_cannot_be_sent(self):
        response = self.client.post(reverse("message-list"), {"receiver": str(self.ana.pk), "content": "hola"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data["code"], "blocked")
        self.assertIn("No puedes escribirle", response.data["error"])

    def test_replying_to_the_other_in_someone_elses_task_is_not_allowed(self):
        task = ms.Task.objects.create(user=self.eva, title="De Eva", description="x")
        theirs = ms.NewPeticionCommentPost.objects.create(post=task, created_by=self.ana, text="hola")
        url = reverse("task-comments", args=[task.pk])
        self.assertEqual(self.client.post(url, {"text": "x", "parent": theirs.pk}, format="json").status_code, 403)
        self.assertEqual(self.client.post(url, {"text": "x"}, format="json").status_code, 201)

    def test_mentions_and_tags_do_not_reach_the_other(self):
        task = ms.Task.objects.create(user=self.eva, title="De Eva", description="x")
        ms.Notification.objects.all().delete()
        response = self.client.post(
            reverse("task-comments", args=[task.pk]),
            {"text": "hola @ana y @eva", "tagged_user_ids": [str(self.ana.pk), str(self.eva.pk)]}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([tag["username"] for tag in response.data["tagged_users"]], ["eva"])
        self.assertFalse(ms.Notification.objects.filter(recipient=self.ana).exists())
        self.assertTrue(ms.Notification.objects.filter(recipient=self.eva).exists())

        mine = ms.Task.objects.create(user=self.luis, title="Mía", description="hola @ana")
        tags = self.client.post(
            reverse("task-tags", args=[mine.pk]), {"user_ids": [str(self.ana.pk), str(self.eva.pk)]}, format="json",
        )
        self.assertEqual([person["username"] for person in tags.data["tagged_users"]], ["eva"])

        post = self.client.post(reverse("post-list-create"), {
            "title": "t", "content": "hola @ana", "visibility": "invited",
            "invited_user_ids": [str(self.ana.pk), str(self.eva.pk)], "tagged_user_ids": [str(self.ana.pk)],
        }, format="json")
        self.assertEqual(post.status_code, 201, post.data)
        self.assertEqual([person["username"] for person in post.data["invited_users"]], ["eva"])
        self.assertEqual(post.data["tagged_users"], [])
        self.assertFalse(ms.Notification.objects.filter(recipient=self.ana).exists())

    def test_group_chats_do_not_put_them_together(self):
        response = self.client.post(
            reverse("create-group"), {"name": "G", "members": [str(self.ana.pk), str(self.eva.pk)]}, format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        group = Group.objects.get()
        self.assertFalse(GroupMembership.objects.filter(group=group, user=self.ana).exists())
        add = self.client.post(reverse("add-member", args=[group.pk]), {"user_id": str(self.ana.pk)}, format="json")
        self.assertEqual(add.status_code, 403)

    def test_profile_visits_are_not_recorded(self):
        for actor, other in ((self.luis, self.ana), (self.ana, self.luis)):
            response = self.as_user(actor).post(reverse("profile-visit-record", args=[other.pk]))
            self.assertFalse(response.data["recorded"])

    def test_seeing_the_feed_as_the_other_is_not_allowed(self):
        ms.Profile.objects.filter(user=self.ana).update(feed_public=True)
        response = self.client.get(reverse("task-list-create"), {"as_user": str(self.ana.pk)})
        self.assertEqual(response.status_code, 404)

    def test_work_notifications_still_arrive(self):
        for notification_type, arrives in (("task_hidden_by_admin", True), ("task_like", False)):
            create_notification(
                recipient=self.luis, actor=self.ana, notification_type=notification_type,
                target_type="task", target_id="1", data={"text": "x"},
            )
            self.assertEqual(
                ms.Notification.objects.filter(recipient=self.luis, notification_type=notification_type).exists(), arrives,
            )
        types = [row["type"] for row in self.client.get(reverse("notification-list")).data["results"]]
        self.assertIn("task_hidden_by_admin", types)

    def test_they_can_still_be_reported(self):
        response = self.client.post(
            reverse("user-report-create"), {"target_type": "user", "target_id": str(self.ana.pk), "reason": "Acoso"}, format="json",
        )
        self.assertEqual(response.status_code, 201)


class BlockPaymentsTests(BlocksBase):
    def subscribe(self, subscriber, recipient, **extra):
        return ms.Subscription.objects.create(**{
            "subscriber": subscriber, "recipient": recipient, "amount_cents": 1600, "currency": "mxn",
            "status": "active", "auto_renew": True, "stripe_subscription_id": f"sub_{subscriber.username}_{recipient.username}",
            "current_period_end": timezone.now() + timedelta(days=10), **extra,
        })

    @patch("api.subscriptions.set_auto_renew")
    def test_subscriptions_between_them_stop_renewing(self, set_auto_renew):
        mine = self.subscribe(self.luis, self.ana)
        theirs = self.subscribe(self.ana, self.luis)
        self.subscribe(self.luis, self.eva)
        self.subscribe(self.luis, self.ana, status="canceled", stripe_subscription_id="sub_old")
        response = self.client.post(reverse("user-block", args=[self.ana.pk]))
        self.assertEqual(response.data["renewals_failed"], 0)
        changed = {call.args[0].pk for call in set_auto_renew.call_args_list}
        self.assertEqual(changed, {mine.pk, theirs.pk})
        self.assertTrue(all(call.args[1] is False for call in set_auto_renew.call_args_list))

    @patch("api.subscriptions.set_auto_renew", side_effect=stripe.APIConnectionError("sin conexión"))
    def test_if_the_provider_fails_the_block_stays_and_the_app_is_told(self, _):
        self.subscribe(self.luis, self.ana)
        self.subscribe(self.ana, self.luis)
        response = self.client.post(reverse("user-block", args=[self.ana.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["renewals_failed"], 1)  # Solo la que paga quien bloquea.
        self.assertTrue(blocks.are_blocked(self.luis, self.ana))

    @patch("api.subscription_views.stripe_configured", return_value=True)
    @patch("api.play_views.gp.play_configured", return_value=True)
    def test_neither_can_pay_the_other(self, *_):
        self.block()
        for actor, other in ((self.luis, self.ana), (self.ana, self.luis)):
            client = self.as_user(actor)
            stripe_response = client.post(reverse("subscription-checkout"), {
                "recipient_id": str(other.pk), "amount": "20", "currency": "mxn", "auto_renew": True,
            }, format="json")
            self.assertIn(stripe_response.status_code, (400, 403, 404))
            play = client.post(reverse("play-subscription-start"), {"recipient_id": str(other.pk), "tier": 29}, format="json")
            self.assertIn(play.status_code, (403, 404))
        self.assertFalse(ms.Subscription.objects.exists())
