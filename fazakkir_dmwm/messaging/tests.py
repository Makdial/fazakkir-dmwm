import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.guests import create_guest_user
from accounts.models import Profile
from dashboard.models import ActivityLog
from library.models import Book
from videos.models import Orator, Video

from . import audio, links, retention, services
from .models import MAX_MESSAGE_LENGTH, Conversation, ConversationRead, Message
from .views import GUEST_ACTIVITY_LIMIT, GUESTS_PER_PAGE, _avatar_for

ROOT = Path(__file__).resolve().parent.parent
WEBM_BYTES = b"\x1a\x45\xdf\xa3" + b"\x00" * 60


def make_user(username, **kwargs):
    return User.objects.create_user(username, password="pw12345678", **kwargs)


def make_member(username, first_name=""):
    return make_user(username, first_name=first_name)


def make_staff(username, level):
    user = make_user(username)
    profile = user.profile
    profile.access_level = level
    profile.save(update_fields=["access_level"])
    return user


def deactivate(user):
    user.is_active = False
    user.save(update_fields=["is_active"])
    return user


def datetime_input(moment):
    return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")


class InboxAccessTests(TestCase):
    def test_new_visitor_gets_the_inbox(self):
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "messaging/inbox.html")

    def test_staff_are_sent_to_the_dashboard(self):
        self.client.force_login(make_staff("reader", Profile.Access.READ))
        response = self.client.get(reverse("messaging:inbox"))
        self.assertRedirects(response, reverse("dashboard:messages"))

    def test_staff_thread_links_go_to_the_dashboard(self):
        conversation = services.administrators_thread(create_guest_user())
        self.client.force_login(make_staff("reader", Profile.Access.READ))
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertRedirects(
            response, reverse("dashboard:message_thread", args=[conversation.pk])
        )

    def test_members_get_member_search_and_guests_do_not(self):
        self.client.force_login(make_member("ali", "Ali"))
        self.assertTrue(self.client.get(reverse("messaging:inbox")).context["can_find"])

        self.client.force_login(create_guest_user())
        response = self.client.get(reverse("messaging:inbox"))
        self.assertFalse(response.context["can_find"])
        self.assertNotContains(response, 'name="find"')


class NavigationTests(TestCase):
    def test_members_see_the_messages_link_with_the_unread_count(self):
        member = make_member("ali", "Ali")
        conversation = services.administrators_thread(member)
        services.send(conversation, make_staff("boss", Profile.Access.WRITE), "Reply")
        self.client.force_login(member)
        response = self.client.get(reverse("videos:list"))
        self.assertContains(response, f'href="{reverse("messaging:inbox")}"')
        self.assertContains(response, 'class="nav-messages-count" data-unread-badge>1</span>')

    def test_staff_see_the_messages_link_in_the_dashboard(self):
        self.client.force_login(make_staff("boss", Profile.Access.WRITE))
        response = self.client.get(reverse("videos:list"))
        self.assertContains(response, f'href="{reverse("dashboard:messages")}"')


class AdministratorsThreadTests(TestCase):
    def setUp(self):
        self.guest = create_guest_user()
        self.client.force_login(self.guest)

    def test_opening_the_thread_twice_reuses_it(self):
        url = reverse("messaging:administrators")
        first = self.client.post(url)
        second = self.client.post(url)
        conversation = Conversation.objects.get(first_user=self.guest, second_user=None)
        self.assertRedirects(first, reverse("messaging:thread", args=[conversation.pk]))
        self.assertRedirects(second, reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(Conversation.objects.count(), 1)

    def test_the_thread_cannot_be_opened_with_get(self):
        response = self.client.get(reverse("messaging:administrators"))
        self.assertEqual(response.status_code, 405)

    def test_staff_posting_is_redirected_to_the_dashboard(self):
        staff = make_staff("boss", Profile.Access.WRITE)
        self.client.force_login(staff)
        response = self.client.post(reverse("messaging:administrators"))
        self.assertRedirects(response, reverse("dashboard:messages"))
        self.assertFalse(Conversation.objects.filter(first_user=staff).exists())

    def test_other_visitors_cannot_open_the_thread(self):
        conversation = services.administrators_thread(self.guest)
        self.client.force_login(create_guest_user())
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(response.status_code, 404)

    def test_visitor_sees_administrator_replies(self):
        conversation = services.administrators_thread(self.guest)
        services.send(conversation, make_staff("boss", Profile.Access.WRITE), "Walaykum salam")
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertContains(response, "Walaykum salam")
        self.assertContains(response, "Administrators")


class SendMessageTests(TestCase):
    def setUp(self):
        self.guest = create_guest_user()
        self.client.force_login(self.guest)
        self.conversation = services.administrators_thread(self.guest)
        self.url = reverse("messaging:send", args=[self.conversation.pk])
        self.thread_url = reverse("messaging:thread", args=[self.conversation.pk])

    def test_visitor_message_is_saved_and_returns_to_the_thread(self):
        response = self.client.post(self.url, {"body": "  Assalamu alaykum  "})
        self.assertRedirects(response, self.thread_url)
        message = Message.objects.get()
        self.assertEqual(message.body, "Assalamu alaykum")
        self.assertEqual(message.sender, self.guest)

    def test_blank_message_is_rejected(self):
        self.client.post(self.url, {"body": "   "})
        self.assertFalse(Message.objects.exists())

    def test_message_over_the_limit_is_rejected(self):
        self.client.post(self.url, {"body": "x" * (MAX_MESSAGE_LENGTH + 1)})
        self.assertFalse(Message.objects.exists())

    def test_message_at_the_limit_is_accepted(self):
        self.client.post(self.url, {"body": "x" * MAX_MESSAGE_LENGTH})
        self.assertEqual(len(Message.objects.get().body), MAX_MESSAGE_LENGTH)

    def test_message_body_is_escaped(self):
        self.client.post(self.url, {"body": "<script>alert('x')</script>"})
        response = self.client.get(self.thread_url)
        self.assertNotContains(response, "<script>alert")
        self.assertContains(response, "&lt;script&gt;alert")

    def test_non_participants_cannot_send(self):
        self.client.force_login(create_guest_user())
        response = self.client.post(self.url, {"body": "hi"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Message.objects.exists())

    @override_settings(MESSAGE_HOURLY_LIMIT=2)
    def test_hourly_limit_stops_a_visitor(self):
        for index in range(3):
            self.client.post(self.url, {"body": f"message {index}"})
        self.assertEqual(Message.objects.filter(sender=self.guest).count(), 2)

    @override_settings(MESSAGE_HOURLY_LIMIT=0)
    def test_zero_limit_disables_the_guard(self):
        for index in range(5):
            self.client.post(self.url, {"body": f"message {index}"})
        self.assertEqual(Message.objects.count(), 5)

    @override_settings(MESSAGE_HOURLY_LIMIT=1)
    def test_staff_are_exempt_from_the_hourly_limit(self):
        admin = make_staff("boss", Profile.Access.WRITE)
        self.client.force_login(admin)
        for index in range(3):
            self.client.post(self.url, {"body": f"reply {index}"})
        self.assertEqual(Message.objects.filter(sender=admin).count(), 3)

    @override_settings(MESSAGE_HOURLY_LIMIT=2)
    def test_messages_older_than_an_hour_do_not_count(self):
        old = services.send(self.conversation, self.guest, "old")
        Message.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(hours=2)
        )
        for index in range(3):
            self.client.post(self.url, {"body": f"new {index}"})
        self.assertEqual(
            Message.objects.filter(sender=self.guest, body__startswith="new").count(), 2
        )


class DirectMessageTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.client.force_login(self.ali)

    def test_members_open_a_direct_conversation(self):
        response = self.client.post(reverse("messaging:start"), {"user_id": self.sara.pk})
        conversation = Conversation.objects.get()
        self.assertRedirects(response, reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual({conversation.first_user, conversation.second_user}, {self.ali, self.sara})
        self.assertFalse(conversation.is_administrators)

    def test_the_same_pair_always_gets_the_same_conversation(self):
        self.client.post(reverse("messaging:start"), {"user_id": self.sara.pk})
        self.client.force_login(self.sara)
        self.client.post(reverse("messaging:start"), {"user_id": self.ali.pk})
        self.assertEqual(Conversation.objects.count(), 1)

    def test_guests_cannot_start_a_conversation(self):
        self.client.force_login(create_guest_user())
        response = self.client.post(reverse("messaging:start"), {"user_id": self.sara.pk})
        self.assertRedirects(response, reverse("messaging:inbox"))
        self.assertFalse(Conversation.objects.exists())

    def test_members_cannot_message_themselves(self):
        self.client.post(reverse("messaging:start"), {"user_id": self.ali.pk})
        self.assertFalse(Conversation.objects.exists())

    def test_guests_and_staff_cannot_be_reached_as_members(self):
        guest = create_guest_user()
        admin = make_staff("boss", Profile.Access.WRITE)
        for target in (guest, admin):
            self.client.post(reverse("messaging:start"), {"user_id": target.pk})
        self.assertFalse(Conversation.objects.exists())

    def test_inactive_members_cannot_be_messaged(self):
        self.sara.is_active = False
        self.sara.save(update_fields=["is_active"])
        self.client.post(reverse("messaging:start"), {"user_id": self.sara.pk})
        self.assertFalse(Conversation.objects.exists())

    def test_invalid_user_id_is_ignored(self):
        self.client.post(reverse("messaging:start"), {"user_id": "abc"})
        self.assertFalse(Conversation.objects.exists())

    def test_other_members_cannot_open_a_direct_thread(self):
        conversation = services.direct_thread(self.ali, self.sara)
        self.client.force_login(make_member("tom", "Tom"))
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(response.status_code, 404)

    def test_members_exchange_messages(self):
        conversation = services.direct_thread(self.ali, self.sara)
        self.client.post(
            reverse("messaging:send", args=[conversation.pk]), {"body": "Salam Sara"}
        )
        self.client.force_login(self.sara)
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertContains(response, "Salam Sara")


class MemberSearchTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.client.force_login(self.ali)

    def test_queries_shorter_than_two_characters_return_nothing(self):
        make_member("amina", "Amina")
        response = self.client.get(reverse("messaging:inbox"), {"find": "a"})
        self.assertEqual(response.context["member_results"], [])
        self.assertTrue(response.context["find_short"])

    def test_results_exclude_self_staff_and_inactive_accounts(self):
        salim = make_member("salim", "Salim")
        make_staff("alimin", Profile.Access.WRITE)
        make_staff("alireader", Profile.Access.READ)
        inactive = deactivate(make_member("alix", "Alix"))
        response = self.client.get(reverse("messaging:inbox"), {"find": "ali"})
        self.assertEqual(
            [row["id"] for row in response.context["member_results"]], [salim.pk]
        )
        self.assertNotIn(inactive.pk, [row["id"] for row in response.context["member_results"]])

    def test_guests_are_never_listed(self):
        create_guest_user()
        response = self.client.get(reverse("messaging:inbox"), {"find": "gue"})
        self.assertEqual(response.context["member_results"], [])

    def test_results_are_capped(self):
        for index in range(services.SEARCH_LIMIT + 3):
            make_member(f"ally{index}", f"Ally{index}")
        response = self.client.get(reverse("messaging:inbox"), {"find": "ally"})
        self.assertEqual(len(response.context["member_results"]), services.SEARCH_LIMIT)


class StaffStartTests(TestCase):
    def test_write_staff_open_a_thread_with_a_member(self):
        admin = make_staff("boss", Profile.Access.WRITE)
        ali = make_member("ali", "Ali")
        self.client.force_login(admin)
        response = self.client.post(reverse("messaging:start"), {"user_id": ali.pk})
        conversation = Conversation.objects.get()
        self.assertRedirects(
            response, reverse("dashboard:message_thread", args=[conversation.pk])
        )
        self.assertEqual(conversation.first_user, ali)
        self.assertIsNone(conversation.second_user)

    def test_read_only_staff_cannot_start_a_thread(self):
        self.client.force_login(make_staff("reader", Profile.Access.READ))
        response = self.client.post(
            reverse("messaging:start"), {"user_id": make_member("ali", "Ali").pk}
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Conversation.objects.exists())


class UnreadTests(TestCase):
    def setUp(self):
        self.guest = create_guest_user()
        self.client.force_login(self.guest)
        self.conversation = services.administrators_thread(self.guest)
        self.admin = make_staff("boss", Profile.Access.WRITE)

    def test_admin_reply_is_unread_until_the_visitor_opens_it(self):
        services.send(self.conversation, self.admin, "Reply")
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["unread_messages"], 1)
        self.assertContains(response, "nav-messages-count")

        self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["unread_messages"], 0)
        self.assertNotContains(response, "nav-messages-count")

    def test_own_messages_are_not_unread(self):
        self.client.post(reverse("messaging:send", args=[self.conversation.pk]), {"body": "Hi"})
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["unread_messages"], 0)

    def test_empty_threads_are_not_listed_or_counted(self):
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["unread_messages"], 0)
        self.assertEqual(response.context["rows"], [])

    def test_each_admin_has_their_own_unread_state(self):
        self.client.post(reverse("messaging:send", args=[self.conversation.pk]), {"body": "Hi"})
        other = make_staff("other", Profile.Access.READ)
        self.assertEqual(services.unread_count(self.admin), 1)
        self.assertEqual(services.unread_count(other), 1)

        self.client.force_login(self.admin)
        self.client.get(reverse("dashboard:message_thread", args=[self.conversation.pk]))
        self.assertEqual(services.unread_count(self.admin), 0)
        self.assertEqual(services.unread_count(other), 1)

    def test_admins_are_not_notified_about_member_conversations(self):
        ali = make_member("ali", "Ali")
        sara = make_member("sara", "Sara")
        services.send(services.direct_thread(ali, sara), ali, "Hi")
        self.assertEqual(services.unread_count(self.admin), 0)
        self.assertEqual(services.unread_count(sara), 1)


class ManageMessagesTests(TestCase):
    def setUp(self):
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.reader = make_staff("reader", Profile.Access.READ)
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.admin_thread = services.administrators_thread(self.ali)
        services.send(self.admin_thread, self.ali, "Assalamu alaykum")
        self.direct = services.direct_thread(self.ali, self.sara)
        services.send(self.direct, self.sara, "Lunch?")

    def pks(self, response):
        return [row["conversation"].pk for row in response.context["rows"]]

    def test_members_cannot_open_the_list(self):
        self.client.force_login(self.ali)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 403)

    def test_guests_are_sent_to_sign_in(self):
        self.client.force_login(create_guest_user())
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_read_only_staff_see_the_administrator_conversations(self):
        self.client.force_login(self.reader)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pks(response), [self.admin_thread.pk])
        self.assertNotContains(response, 'name="find"')

    def test_member_conversations_are_not_listed_for_staff(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"), {"kind": "direct"})
        self.assertEqual(response.context["kind"], "all")
        self.assertEqual(self.pks(response), [self.admin_thread.pk])
        self.assertNotIn("direct", response.context["stats"])

    def test_unknown_filter_falls_back_to_all(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"), {"kind": "nope"})
        self.assertEqual(response.context["kind"], "all")
        self.assertEqual(self.pks(response), [self.admin_thread.pk])

    def test_unread_filter_only_lists_unanswered_administrator_threads(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"), {"kind": "unread"})
        self.assertEqual(self.pks(response), [self.admin_thread.pk])

    def test_search_matches_names_and_message_text(self):
        self.client.force_login(self.admin)
        by_name = self.client.get(reverse("dashboard:messages"), {"q": "ali"})
        self.assertEqual(self.pks(by_name), [self.admin_thread.pk])
        by_admin_text = self.client.get(reverse("dashboard:messages"), {"q": "assalamu"})
        self.assertEqual(self.pks(by_admin_text), [self.admin_thread.pk])

    def test_search_does_not_reach_member_conversations(self):
        self.client.force_login(self.admin)
        by_text = self.client.get(reverse("dashboard:messages"), {"q": "lunch"})
        self.assertEqual(self.pks(by_text), [])
        by_name = self.client.get(reverse("dashboard:messages"), {"q": "sara"})
        self.assertEqual(self.pks(by_name), [])

    def test_date_and_time_filter_narrows_conversations_and_shows_in_range_message(self):
        now = timezone.now().replace(second=0, microsecond=0)
        old = now - timedelta(days=3)
        middle = now - timedelta(days=2)
        recent = now
        omar = make_member("omar", "Omar")
        omar_thread = services.administrators_thread(omar)
        omar_message = services.send(omar_thread, omar, "Last week")
        Message.objects.filter(pk=omar_message.pk).update(
            created_at=old - timedelta(days=3)
        )
        first = self.admin_thread.messages.get(body="Assalamu alaykum")
        Message.objects.filter(pk=first.pk).update(created_at=old)
        second = services.send(self.admin_thread, self.admin, "Middle answer")
        Message.objects.filter(pk=second.pk).update(created_at=middle)
        third = services.send(self.admin_thread, self.ali, "Latest question")
        Message.objects.filter(pk=third.pk).update(created_at=recent)

        start = old + timedelta(hours=1)
        end = middle + timedelta(hours=1)
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {"from": datetime_input(start), "to": datetime_input(end)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.pks(response), [self.admin_thread.pk])
        row = response.context["rows"][0]
        self.assertEqual(row["preview"], "Middle answer")
        self.assertEqual(row["status"], "answered")
        self.assertEqual(response.context["date_from"], datetime_input(start))
        self.assertEqual(response.context["date_to"], datetime_input(end))
        self.assertContains(response, 'type="datetime-local" name="from"')
        self.assertContains(response, f'value="{datetime_input(start)}"')
        self.assertContains(response, f'value="{datetime_input(end)}"')
        self.assertIn("from=", response.context["guest_query"])
        self.assertIn("to=", response.context["guest_query"])

    def test_date_filter_excludes_conversations_outside_the_range(self):
        now = timezone.now().replace(second=0, microsecond=0)
        Message.objects.filter(conversation=self.admin_thread).update(
            created_at=now - timedelta(days=5)
        )
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {
                "from": datetime_input(now - timedelta(days=1)),
                "to": datetime_input(now),
            },
        )
        self.assertEqual(self.pks(response), [])
        self.assertContains(response, "No messages found")
        self.assertContains(response, "No guests match this date range.")

    def test_invalid_date_filter_is_ignored(self):
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {"from": "not-a-date", "to": "2026-13-40T99:99"},
        )
        self.assertEqual(self.pks(response), [self.admin_thread.pk])
        self.assertEqual(response.context["date_from"], "")
        self.assertEqual(response.context["date_to"], "")

    def test_date_filter_bounds_are_inclusive(self):
        now = timezone.now().replace(second=0, microsecond=0)
        Message.objects.filter(conversation=self.admin_thread).update(created_at=now)
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {"from": datetime_input(now), "to": datetime_input(now)},
        )
        self.assertEqual(self.pks(response), [self.admin_thread.pk])

    def test_opening_a_thread_clears_the_admin_unread_state(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("dashboard:message_thread", args=[self.admin_thread.pk]))
        self.assertEqual(services.unread_count(self.admin), 0)

    def test_member_conversations_are_not_open_to_staff(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:message_thread", args=[self.direct.pk]))
        self.assertNotContains(response, "Lunch?", status_code=404)

    def test_write_staff_reply_to_administrator_threads(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("messaging:send", args=[self.admin_thread.pk]), {"body": "Wa alaykum"}
        )
        self.assertRedirects(
            response, reverse("dashboard:message_thread", args=[self.admin_thread.pk])
        )
        message = Message.objects.latest("id")
        self.assertEqual(message.sender, self.admin)
        self.assertEqual(message.body, "Wa alaykum")

    def test_read_only_staff_cannot_reply(self):
        self.client.force_login(self.reader)
        before = Message.objects.count()
        self.client.post(reverse("messaging:send", args=[self.admin_thread.pk]), {"body": "Nope"})
        self.assertEqual(Message.objects.count(), before)

        response = self.client.get(reverse("dashboard:message_thread", args=[self.admin_thread.pk]))
        self.assertNotContains(response, 'id="msgComposer"')
        self.assertContains(response, "cannot reply")

    def test_admins_cannot_reply_inside_member_conversations(self):
        self.client.force_login(self.admin)
        before = Message.objects.count()
        response = self.client.post(
            reverse("messaging:send", args=[self.direct.pk]), {"body": "Nope"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(Message.objects.count(), before)

    def test_admins_get_no_live_updates_for_member_conversations(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("messaging:updates", args=[self.direct.pk]))
        self.assertEqual(response.status_code, 404)

    def test_dashboard_tab_is_active_and_shows_the_unread_count(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.context["active_tab"], "messages")
        self.assertContains(response, 'href="/manage/messages/"')
        self.assertContains(response, 'class="nav-messages-count" data-unread-badge>1</span>')


class MessengerLayoutTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.admin = make_staff("boss", Profile.Access.WRITE)

    def test_visitors_get_the_messenger_and_staff_get_the_desk(self):
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertContains(response, 'class="msg-app"')
        self.assertNotContains(response, 'class="msg-desk"')

        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertContains(response, 'class="msg-desk"')
        self.assertNotContains(response, 'class="msg-app"')

    def test_administrators_row_is_a_button_until_a_thread_exists(self):
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertIsNone(response.context["admin_thread"])
        self.assertContains(response, f'action="{reverse("messaging:administrators")}"')

    def test_administrators_row_links_to_the_thread_once_it_has_messages(self):
        conversation = services.administrators_thread(self.ali)
        services.send(conversation, self.ali, "Salam")
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["admin_row"]["conversation"], conversation)
        self.assertContains(
            response, f'href="{reverse("messaging:thread", args=[conversation.pk])}"'
        )

    def test_empty_administrators_thread_stays_a_link_in_the_sidebar(self):
        conversation = services.administrators_thread(self.ali)
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertIsNone(response.context["admin_row"])
        self.assertEqual(response.context["admin_thread"], conversation)
        self.assertContains(response, 'aria-current="page"')

    def test_open_conversation_is_marked_as_current(self):
        conversation = services.direct_thread(self.ali, self.sara)
        services.send(conversation, self.sara, "Lunch?")
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(response.context["active_id"], conversation.pk)
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, "js/messages.js")

    def test_reply_box_is_limited_and_keeps_the_composer_id(self):
        conversation = services.direct_thread(self.ali, self.sara)
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        self.assertContains(response, f'maxlength="{MAX_MESSAGE_LENGTH}"')
        self.assertContains(response, 'id="msgComposer"')


class MessageRunTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.client.force_login(self.ali)

    def open_thread(self):
        response = self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        entries = [entry for day in response.context["days"] for entry in day["entries"]]
        return response, entries

    def test_consecutive_messages_from_one_sender_form_a_run(self):
        services.send(self.conversation, self.ali, "one")
        services.send(self.conversation, self.ali, "two")
        services.send(self.conversation, self.sara, "three")
        _response, (first, second, third) = self.open_thread()
        self.assertTrue(first["first"])
        self.assertFalse(first["last"])
        self.assertFalse(second["first"])
        self.assertTrue(second["last"])
        self.assertTrue(third["first"])
        self.assertTrue(third["last"])
        self.assertTrue(first["mine"])
        self.assertFalse(third["mine"])

    def test_messages_are_grouped_under_day_labels(self):
        old = services.send(self.conversation, self.sara, "from yesterday")
        Message.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=1))
        services.send(self.conversation, self.ali, "from today")
        response, _entries = self.open_thread()
        self.assertEqual(
            [day["label"] for day in response.context["days"]], ["Yesterday", "Today"]
        )


class DeskReviewTests(TestCase):
    def setUp(self):
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.ali_thread = services.administrators_thread(self.ali)
        services.send(self.ali_thread, self.ali, "Question")
        self.sara_thread = services.administrators_thread(self.sara)
        services.send(self.sara_thread, self.sara, "Hello")
        services.send(self.sara_thread, self.admin, "Answer")
        self.direct = services.direct_thread(self.ali, self.sara)
        services.send(self.direct, self.ali, "Lunch?")
        self.client.force_login(self.admin)

    def test_status_shows_who_wrote_last(self):
        response = self.client.get(reverse("dashboard:messages"))
        statuses = {row["conversation"].pk: row["status"] for row in response.context["rows"]}
        self.assertEqual(
            statuses, {self.ali_thread.pk: "awaiting", self.sara_thread.pk: "answered"}
        )

    def test_stats_count_the_administrator_conversations(self):
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(
            response.context["stats"],
            {"awaiting": 1, "unread": 1, "administrators": 2},
        )

    def test_staff_replies_are_flagged_in_the_log(self):
        response = self.client.get(
            reverse("dashboard:message_thread", args=[self.sara_thread.pk])
        )
        entries = [entry for day in response.context["days"] for entry in day["entries"]]
        self.assertEqual([entry["staff"] for entry in entries], [False, True])
        self.assertContains(response, "is-staff")

    def test_details_list_the_member_and_the_administrators(self):
        response = self.client.get(reverse("dashboard:message_thread", args=[self.ali_thread.pk]))
        names = [person["name"] for person in response.context["participants"]]
        self.assertEqual(names, ["Ali (ali)", "Administrators"])
        self.assertEqual(response.context["message_count"], 1)


class AvatarTests(TestCase):
    def test_avatar_colour_depends_only_on_the_name(self):
        avatar = _avatar_for("Ali")
        self.assertEqual(avatar, _avatar_for("Ali"))
        self.assertEqual(avatar["initial"], "A")
        self.assertTrue(0 <= avatar["tone"] < 6)


class LinkTextTests(TestCase):
    host = "testserver"

    def test_text_without_links_is_one_plain_part(self):
        self.assertEqual(
            links.split_message("Salam", self.host),
            [{"text": "Salam", "url": "", "external": False}],
        )

    def test_a_link_is_split_out_of_the_sentence(self):
        parts = links.split_message("Watch https://example.com/talk. Then reply", self.host)
        self.assertEqual(
            [(part["text"], part["url"]) for part in parts],
            [
                ("Watch ", ""),
                ("https://example.com/talk", "https://example.com/talk"),
                (". Then reply", ""),
            ],
        )
        self.assertTrue(parts[1]["external"])

    def test_brackets_stay_outside_the_link(self):
        parts = links.split_message("(https://example.com/a)", self.host)
        self.assertEqual([part["text"] for part in parts], ["(", "https://example.com/a", ")"])

    def test_only_web_addresses_become_links(self):
        parts = links.split_message("javascript:alert(1) http://", self.host)
        self.assertTrue(all(not part["url"] for part in parts))

    def test_links_to_this_site_are_not_external(self):
        self.assertFalse(links.split_message("http://testserver/12", self.host)[0]["external"])

    def test_site_video_links_are_recognised_by_their_path(self):
        self.assertEqual(links.site_video_id("http://testserver/42", self.host), 42)
        self.assertIsNone(links.site_video_id("http://testserver/42/", self.host))
        self.assertIsNone(links.site_video_id("http://elsewhere.example/42", self.host))

    def test_a_message_that_is_only_a_link_is_named_in_the_list(self):
        self.assertEqual(
            links.preview_label("https://www.youtube.com/watch?v=abcdefghijk", self.host),
            "Video link",
        )
        self.assertEqual(links.preview_label("https://example.com", self.host), "Link")
        self.assertEqual(links.preview_label("See https://example.com", self.host), "")
        self.assertEqual(links.preview_label("hi", self.host), "")


class LinkCardTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.url = reverse("messaging:thread", args=[self.conversation.pk])
        self.client.force_login(self.ali)

    def send(self, body):
        services.send(self.conversation, self.sara, body)

    def test_a_site_video_link_shows_a_card_with_the_speaker(self):
        orator = Orator.objects.create(name="Sheikh Test", slug="sheikh-test", search_terms=[])
        video = Video.objects.create(user=self.sara, title="Tafsir of Al-Fatiha", orator=orator)
        self.send(f"http://testserver{reverse('videos:detail', args=[video.pk])}")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card msg-card-video"')
        self.assertContains(response, f'href="{reverse("videos:detail", args=[video.pk])}"')
        self.assertContains(response, "Tafsir of Al-Fatiha")
        self.assertContains(response, "Sheikh Test")

    def test_a_video_without_an_orator_is_credited_to_its_uploader(self):
        video = Video.objects.create(user=self.sara, title="Uploaded talk")
        self.send(f"http://testserver{reverse('videos:detail', args=[video.pk])}")
        response = self.client.get(self.url)
        self.assertEqual(response.context["days"][0]["entries"][0]["card"]["detail"], "sara")

    def test_a_link_to_a_missing_video_is_an_ordinary_link(self):
        self.send("http://testserver/99999")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card msg-card-link"')

    def test_a_youtube_link_shows_the_thumbnail(self):
        self.send("https://youtu.be/abcdefghijk")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card msg-card-youtube"')
        self.assertContains(response, "https://img.youtube.com/vi/abcdefghijk/hqdefault.jpg")

    def test_a_youtube_link_to_an_imported_video_opens_the_site_page(self):
        video = Video.objects.create(
            user=self.sara,
            title="Imported talk",
            youtube_url="https://www.youtube.com/watch?v=abcdefghijk",
        )
        self.send("https://youtu.be/abcdefghijk")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card msg-card-video"')
        self.assertContains(response, f'href="{reverse("videos:detail", args=[video.pk])}"')

    def test_other_links_show_their_site_name(self):
        self.send("https://www.example.org/articles/1")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card msg-card-link"')
        self.assertContains(response, "example.org</span>")

    def test_only_the_first_link_gets_a_card(self):
        self.send("https://example.org/a and https://example.org/b")
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-card ', count=1)
        self.assertContains(response, 'class="msg-link"', count=2)

    def test_outside_links_open_in_a_new_tab(self):
        self.send("https://example.org/x")
        response = self.client.get(self.url)
        self.assertContains(response, 'target="_blank" rel="noopener noreferrer nofollow"')

    def test_message_text_is_escaped(self):
        self.send("<script>alert(1)</script> https://example.org/x")
        response = self.client.get(self.url)
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")


class ReadTickTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.url = reverse("messaging:thread", args=[self.conversation.pk])
        services.send(self.conversation, self.ali, "Salam")

    def test_a_sent_message_shows_one_tick(self):
        self.client.force_login(self.ali)
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-tick" role="img" aria-label="Sent"')

    def test_the_tick_turns_blue_once_the_other_side_has_opened_the_thread(self):
        self.client.force_login(self.sara)
        self.client.get(self.url)
        self.client.force_login(self.ali)
        response = self.client.get(self.url)
        self.assertContains(response, 'class="msg-tick is-read" role="img" aria-label="Read"')


class UnreadBadgeTests(TestCase):
    def setUp(self):
        self.guest = create_guest_user()
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.conversation = services.administrators_thread(self.guest)
        self.client.force_login(self.guest)

    def test_each_unread_reply_is_counted_on_the_row(self):
        services.send(self.conversation, self.admin, "First")
        services.send(self.conversation, self.admin, "Second")
        response = self.client.get(reverse("messaging:inbox"))
        self.assertContains(
            response, '<span class="msg-badge"><span class="msg-sr">Unread</span>2</span>'
        )

    def test_opening_the_thread_clears_the_count(self):
        services.send(self.conversation, self.admin, "First")
        self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        response = self.client.get(reverse("messaging:inbox"))
        self.assertNotContains(response, 'class="msg-badge"')


class LiveUpdateTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        services.send(self.conversation, self.sara, "Hello")
        self.url = reverse("messaging:updates", args=[self.conversation.pk])
        self.client.force_login(self.ali)

    def read_marker(self, user):
        return ConversationRead.objects.get(conversation=self.conversation, user=user).last_read_at

    def test_the_first_request_returns_the_thread(self):
        data = self.client.get(self.url).json()
        self.assertIn("Hello", data["thread_html"])
        self.assertEqual(data["thread_version"], services.thread_version(self.conversation, self.ali))

    def test_a_matching_version_renders_nothing(self):
        version = services.thread_version(self.conversation, self.ali)
        data = self.client.get(self.url, {"thread": version}).json()
        self.assertIsNone(data["thread_html"])
        self.assertEqual(data["thread_version"], version)

    def test_new_messages_are_rendered_and_read(self):
        version = services.thread_version(self.conversation, self.ali)
        services.send(self.conversation, self.sara, "Still there?")
        data = self.client.get(self.url, {"thread": version}).json()
        self.assertIn("Still there?", data["thread_html"])
        self.assertEqual(services.unread_messages(self.conversation, self.ali), 0)

    def test_the_other_side_sees_the_read_tick_on_its_next_poll(self):
        services.send(self.conversation, self.ali, "Salam")
        version = self.client.get(self.url).json()["thread_version"]
        sara = Client()
        sara.force_login(self.sara)
        sara.get(self.url)
        data = self.client.get(self.url, {"thread": version}).json()
        self.assertIn('aria-label="Read"', data["thread_html"])

    def test_read_receipts_settle_instead_of_bouncing_between_open_threads(self):
        sara = Client()
        sara.force_login(self.sara)
        sara_version = sara.get(self.url).json()["thread_version"]
        ali_version = self.client.get(self.url).json()["thread_version"]
        sara_read = self.read_marker(self.sara)
        ali_read = self.read_marker(self.ali)

        data = sara.get(self.url, {"thread": sara_version}).json()
        self.assertIsNotNone(data["thread_html"])
        self.assertEqual(self.read_marker(self.sara), sara_read)

        data = self.client.get(self.url, {"thread": ali_version}).json()
        self.assertIsNone(data["thread_html"])
        self.assertEqual(self.read_marker(self.ali), ali_read)

    def test_the_sidebar_is_sent_only_when_it_changes(self):
        version = self.client.get(self.url).json()["thread_version"]
        list_version = services.list_version(self.ali)
        data = self.client.get(self.url, {"thread": version, "sidebar": list_version}).json()
        self.assertEqual(data["sidebar_version"], list_version)
        self.assertIsNone(data["sidebar_html"])

    def test_only_people_in_the_thread_can_poll_it(self):
        omar = make_member("omar", "Omar")
        self.client.force_login(omar)
        self.assertEqual(self.client.get(self.url).status_code, 404)


class ListUpdateTests(TestCase):
    def setUp(self):
        self.guest = create_guest_user()
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.conversation = services.administrators_thread(self.guest)
        services.send(self.conversation, self.admin, "Hello")
        self.url = reverse("messaging:list_updates")
        self.client.force_login(self.guest)

    def test_the_list_is_rendered_only_when_it_changes(self):
        first = self.client.get(self.url).json()
        self.assertIn('data-live-list', first["sidebar_html"])
        again = self.client.get(self.url, {"sidebar": first["sidebar_version"]}).json()
        self.assertIsNone(again["sidebar_html"])

    def test_a_new_message_changes_the_list(self):
        version = self.client.get(self.url).json()["sidebar_version"]
        services.send(self.conversation, self.admin, "Another")
        data = self.client.get(self.url, {"sidebar": version}).json()
        self.assertIn("Another", data["sidebar_html"])

    def test_opening_a_thread_changes_the_list(self):
        version = self.client.get(self.url).json()["sidebar_version"]
        self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        data = self.client.get(self.url, {"sidebar": version}).json()
        self.assertNotIn('class="msg-badge"', data["sidebar_html"])

    def test_the_desk_has_no_conversation_list_updates(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).status_code, 404)


class DeskUpdateTests(TestCase):
    def setUp(self):
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.guest = create_guest_user()
        self.conversation = services.administrators_thread(self.guest)
        services.send(self.conversation, self.guest, "Question")
        self.url = reverse("messaging:updates", args=[self.conversation.pk])
        self.client.force_login(self.admin)

    def test_the_desk_gets_the_log_and_no_sidebar(self):
        data = self.client.get(self.url, {"sidebar": "x"}).json()
        self.assertIn("msg-log-item", data["thread_html"])
        self.assertIsNone(data["sidebar_html"])
        self.assertIsNone(data["sidebar_version"])

    def test_polling_the_thread_marks_it_read_for_the_desk(self):
        self.assertEqual(services.unread_count(self.admin), 1)
        self.client.get(self.url)
        self.assertEqual(services.unread_count(self.admin), 0)


class AjaxSendTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.url = reverse("messaging:send", args=[self.conversation.pk])
        self.client.force_login(self.ali)

    def post(self, body, url=None):
        return self.client.post(
            url or self.url, {"body": body}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )

    def test_a_background_send_returns_json_and_saves_the_message(self):
        response = self.post("Salam")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(self.conversation.messages.get().body, "Salam")

    def test_an_empty_message_is_refused_in_json(self):
        response = self.post("   ")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])
        self.assertFalse(self.conversation.messages.exists())

    def test_a_long_message_is_refused_in_json(self):
        response = self.post("x" * (MAX_MESSAGE_LENGTH + 1))
        self.assertEqual(response.status_code, 400)
        self.assertIn(str(MAX_MESSAGE_LENGTH), response.json()["error"])

    @override_settings(MESSAGE_HOURLY_LIMIT=1)
    def test_the_hourly_limit_is_reported_as_too_many_requests(self):
        self.post("first")
        response = self.post("second")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.conversation.messages.count(), 1)

    def test_a_read_only_admin_is_refused_in_json(self):
        reader = make_staff("reader", Profile.Access.READ)
        thread = services.administrators_thread(self.ali)
        self.client.force_login(reader)
        response = self.post("Nope", reverse("messaging:send", args=[thread.pk]))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(thread.messages.exists())


class VideoSearchTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.url = reverse("messaging:video_search")
        self.client.force_login(self.ali)

    def test_an_empty_search_lists_the_newest_videos_with_absolute_links(self):
        video = Video.objects.create(user=self.ali, title="Newest talk")
        result = self.client.get(self.url).json()["results"][0]
        self.assertEqual(result["title"], "Newest talk")
        self.assertEqual(
            result["url"], f"http://testserver{reverse('videos:detail', args=[video.pk])}"
        )
        self.assertEqual(result["channel"], "ali")

    def test_a_search_matches_titles(self):
        Video.objects.create(user=self.ali, title="Tafsir of Al-Fatiha")
        Video.objects.create(user=self.ali, title="Seerah")
        results = self.client.get(self.url, {"q": "tafsir"}).json()["results"]
        self.assertEqual([result["title"] for result in results], ["Tafsir of Al-Fatiha"])

    def test_the_results_are_limited(self):
        for index in range(links.PICKER_LIMIT + 2):
            Video.objects.create(user=self.ali, title=f"Talk {index}")
        results = self.client.get(self.url).json()["results"]
        self.assertEqual(len(results), links.PICKER_LIMIT)

    def test_the_channel_is_the_orator_when_one_is_set(self):
        orator = Orator.objects.create(name="Sheikh Test", slug="sheikh-test", search_terms=[])
        Video.objects.create(user=self.ali, title="With orator", orator=orator)
        result = self.client.get(self.url, {"q": "with orator"}).json()["results"][0]
        self.assertEqual(result["channel"], "Sheikh Test")

    def test_read_only_staff_cannot_search_videos(self):
        self.client.force_login(make_staff("reader", Profile.Access.READ))
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_guests_can_share_videos_too(self):
        self.client.force_login(create_guest_user())
        self.assertEqual(self.client.get(self.url).status_code, 200)


class ComposerMarkupTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.client.force_login(self.ali)

    def test_the_thread_page_polls_and_offers_the_video_picker(self):
        response = self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        self.assertContains(
            response,
            f'data-updates-url="{reverse("messaging:updates", args=[self.conversation.pk])}"',
        )
        self.assertContains(response, f'data-video-search="{reverse("messaging:video_search")}"')
        self.assertContains(response, 'class="msg-tool"')
        self.assertContains(response, 'id="msgPicker"')

    def test_the_desk_thread_polls_without_the_picker_for_read_only_admins(self):
        admin_thread = services.administrators_thread(self.ali)
        self.client.force_login(make_staff("reader", Profile.Access.READ))
        response = self.client.get(reverse("dashboard:message_thread", args=[admin_thread.pk]))
        self.assertContains(response, 'data-updates-url="')
        self.assertNotContains(response, 'id="msgPicker"')

    def test_the_composer_offers_voice_recording_markup(self):
        response = self.client.get(reverse("messaging:thread", args=[self.conversation.pk]))
        self.assertContains(response, "data-audio-tool")
        self.assertContains(response, 'class="msg-recording"')
        self.assertContains(response, "data-stop-label=")
        self.assertContains(response, f'data-max-seconds="{audio.MAX_AUDIO_SECONDS}"')


class PresenceTests(TestCase):
    def setUp(self):
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.guest = create_guest_user()
        self.admin = make_staff("boss", Profile.Access.WRITE)

    def test_opening_the_messages_page_marks_a_member_online(self):
        self.client.force_login(self.ali)
        self.assertFalse(services.is_online(self.ali))
        self.client.get(reverse("messaging:inbox"))
        self.assertIsNotNone(Profile.objects.get(user=self.ali).last_seen)
        self.assertTrue(services.is_online(self.ali))

    def test_guests_are_marked_online_too(self):
        self.client.force_login(self.guest)
        self.client.get(reverse("messaging:inbox"))
        self.assertTrue(services.is_online(self.guest))

    def test_staff_are_not_listed_as_online_visitors(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("messaging:inbox"))
        self.assertIsNone(Profile.objects.get(user=self.admin).last_seen)
        self.assertFalse(services.is_online(self.admin))
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["online_people"], [])

    def test_visiting_other_pages_does_not_mark_online(self):
        self.client.force_login(self.ali)
        self.client.get(reverse("videos:list"))
        self.assertFalse(services.is_online(self.ali))

    def test_online_list_shows_guests_but_not_the_viewer(self):
        self.client.force_login(self.guest)
        self.client.get(reverse("messaging:inbox"))
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        people = response.context["online_people"]
        self.assertEqual([person["id"] for person in people], [self.guest.pk])
        self.assertEqual(
            people[0]["label"],
            services.display_name(User.objects.get(pk=self.guest.pk)),
        )
        self.assertTrue(people[0]["is_guest"])
        self.assertContains(response, "Online now")
        self.assertContains(response, services.display_name(self.guest))
        self.assertContains(response, reverse("messaging:start"))

    def test_online_list_shows_members_as_members(self):
        self.client.force_login(self.ali)
        self.client.get(reverse("messaging:inbox"))
        self.client.force_login(self.sara)
        response = self.client.get(reverse("messaging:inbox"))
        people = response.context["online_people"]
        self.assertEqual(
            [(person["id"], person["label"], person["is_guest"]) for person in people],
            [(self.ali.pk, "Ali", False)],
        )

    def test_a_guest_can_start_a_chat_with_an_online_member(self):
        self.client.force_login(self.ali)
        self.client.get(reverse("messaging:inbox"))
        self.client.force_login(self.guest)
        response = self.client.post(reverse("messaging:start"), {"user_id": self.ali.pk})
        conversation = Conversation.objects.get()
        self.assertRedirects(response, reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(
            {conversation.first_user, conversation.second_user},
            {self.ali, self.guest},
        )

    def test_guests_can_start_a_chat_with_another_online_guest(self):
        guest2 = create_guest_user()
        other = Client()
        other.force_login(guest2)
        other.get(reverse("messaging:inbox"))
        self.client.force_login(self.guest)
        self.client.get(reverse("messaging:inbox"))
        response = self.client.post(reverse("messaging:start"), {"user_id": guest2.pk})
        conversation = Conversation.objects.get()
        self.assertRedirects(response, reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(
            {conversation.first_user, conversation.second_user},
            {self.guest, guest2},
        )

    def test_a_member_can_start_a_chat_with_an_online_guest_only(self):
        self.client.force_login(self.guest)
        self.client.get(reverse("messaging:inbox"))
        self.client.force_login(self.ali)
        response = self.client.post(reverse("messaging:start"), {"user_id": self.guest.pk})
        conversation = Conversation.objects.get()
        self.assertRedirects(response, reverse("messaging:thread", args=[conversation.pk]))
        self.assertEqual(
            {conversation.first_user, conversation.second_user},
            {self.ali, self.guest},
        )

        Profile.objects.filter(user=self.guest).update(
            last_seen=timezone.now() - services.ONLINE_WINDOW - timedelta(seconds=5)
        )
        tom = make_member("tom", "Tom")
        self.client.force_login(tom)
        self.client.post(reverse("messaging:start"), {"user_id": self.guest.pk})
        self.assertEqual(Conversation.objects.count(), 1)

    def test_expired_presence_drops_out_of_the_online_list(self):
        self.client.force_login(self.sara)
        self.client.get(reverse("messaging:inbox"))
        Profile.objects.filter(user=self.sara).update(
            last_seen=timezone.now() - services.ONLINE_WINDOW - timedelta(seconds=1)
        )
        self.assertEqual(services.online_visitors(), [])
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertEqual(response.context["online_people"], [])

    def test_presence_is_not_written_on_every_poll(self):
        self.client.force_login(self.ali)
        self.client.get(reverse("messaging:inbox"))
        first = Profile.objects.get(user=self.ali).last_seen
        self.client.get(reverse("messaging:list_updates"))
        self.assertEqual(Profile.objects.get(user=self.ali).last_seen, first)

    def test_the_conversation_list_refreshes_when_someone_comes_online(self):
        self.client.force_login(self.guest)
        first = self.client.get(reverse("messaging:list_updates")).json()
        sara = Client()
        sara.force_login(self.sara)
        sara.get(reverse("messaging:inbox"))
        data = self.client.get(
            reverse("messaging:list_updates"), {"sidebar": first["sidebar_version"]}
        ).json()
        self.assertIsNotNone(data["sidebar_html"])
        self.assertIn("Sara", data["sidebar_html"])

    def test_an_online_partner_shows_a_presence_dot_on_the_conversation(self):
        conversation = services.direct_thread(self.ali, self.sara)
        services.send(conversation, self.ali, "Hi")
        self.client.force_login(self.sara)
        self.client.get(reverse("messaging:inbox"))
        self.client.force_login(self.ali)
        response = self.client.get(reverse("messaging:inbox"))
        self.assertTrue(response.context["rows"][0]["online"])
        self.assertContains(response, 'aria-label="Online"')


class GuestRosterTests(TestCase):
    """The administrator messages desk lists every guest with their activity."""

    def setUp(self):
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.reader = make_staff("reader", Profile.Access.READ)
        self.member = make_member("ali", "Ali")
        self.guest = create_guest_user()
        self.quiet = create_guest_user()
        self.video = Video.objects.create(
            user=self.admin,
            title="Morning lesson",
            file_id="videos/morning.mp4",
            video_url="https://example.com/morning.mp4",
        )
        now = timezone.now()
        Profile.objects.filter(user=self.guest).update(
            last_active=now - timedelta(seconds=5),
            online_seconds=90,
            country="Senegal",
            continent="Africa",
        )
        Profile.objects.filter(user=self.quiet).update(
            last_active=now - timedelta(hours=3),
            online_seconds=30,
            country="France",
            continent="Europe",
        )
        ActivityLog.objects.create(
            user=self.guest,
            video=self.video,
            kind=ActivityLog.KIND_VIEW,
            country="Guinea",
            continent="Africa",
        )
        ActivityLog.objects.create(
            user=self.guest,
            video=self.video,
            kind=ActivityLog.KIND_AUDIO,
            country="Guinea",
            continent="Africa",
        )

    def guests(self, response):
        return {row["id"]: row for row in response.context["guests"]}

    def test_desk_lists_all_guests_with_status_time_location_and_plays(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 200)
        rows = self.guests(response)
        self.assertEqual(set(rows), {self.guest.pk, self.quiet.pk})
        self.assertEqual(response.context["guests"][0]["id"], self.guest.pk)

        online_guest = rows[self.guest.pk]
        self.assertTrue(online_guest["online"])
        guest_label = services.display_name(User.objects.get(pk=self.guest.pk))
        self.assertEqual(online_guest["name"], guest_label)
        self.assertEqual(online_guest["online_label"], "1 min")
        self.assertEqual(online_guest["country"], "Guinea")
        self.assertEqual(online_guest["continent"], "Africa")
        self.assertEqual(
            [(item["kind"], item["title"]) for item in online_guest["activities"]],
            [
                (ActivityLog.KIND_AUDIO, "Morning lesson"),
                (ActivityLog.KIND_VIEW, "Morning lesson"),
            ],
        )

        offline_guest = rows[self.quiet.pk]
        self.assertFalse(offline_guest["online"])
        self.assertEqual(offline_guest["online_label"], "Less than a minute")
        self.assertEqual(offline_guest["country"], "France")
        self.assertEqual(offline_guest["continent"], "Europe")
        self.assertEqual(offline_guest["activities"], [])

        self.assertContains(response, "Guests on the platform")
        self.assertContains(response, guest_label)
        self.assertContains(response, services.display_name(User.objects.get(pk=self.quiet.pk)))
        self.assertContains(response, "Morning lesson")
        self.assertContains(response, "Guinea")
        self.assertContains(response, "Africa")
        self.assertContains(response, "France")
        self.assertContains(response, "Europe")
        self.assertContains(response, "No activity yet.")
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("no-store", response["Cache-Control"])

    def test_desk_shows_books_clicked_and_read_by_guests(self):
        book = Book.objects.create(uploader=self.admin, title="Book of Light")
        ActivityLog.objects.create(
            user=self.guest,
            book=book,
            kind=ActivityLog.KIND_BOOK,
            country="Guinea",
            continent="Africa",
        )
        ActivityLog.objects.create(
            user=self.guest,
            book=book,
            kind=ActivityLog.KIND_READ,
            country="Guinea",
            continent="Africa",
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        row = self.guests(response)[self.guest.pk]
        entries = [
            (item["kind"], item["title"], item["book_slug"])
            for item in row["activities"]
        ]
        self.assertIn(
            (ActivityLog.KIND_BOOK, "Book of Light", book.slug), entries
        )
        self.assertIn(
            (ActivityLog.KIND_READ, "Book of Light", book.slug), entries
        )
        self.assertContains(response, "Videos, audio and books")
        self.assertContains(response, "Book of Light")
        self.assertContains(
            response, reverse("library:book_detail", args=[book.slug])
        )
        self.assertContains(response, ">Book</span>", html=False)
        self.assertContains(response, ">Read</span>", html=False)

    def test_deleted_book_still_shows_in_guest_activity(self):
        book = Book.objects.create(uploader=self.admin, title="Gone Book")
        ActivityLog.objects.create(
            user=self.guest,
            book=book,
            kind=ActivityLog.KIND_BOOK,
            country="Guinea",
            continent="Africa",
        )
        book.delete()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        row = self.guests(response)[self.guest.pk]
        item = row["activities"][0]
        self.assertEqual(item["kind"], ActivityLog.KIND_BOOK)
        self.assertIsNone(item["book_id"])
        self.assertEqual(item["title"], "")
        self.assertContains(response, "Deleted book")

    def test_read_only_staff_also_see_the_guest_list(self):
        self.client.force_login(self.reader)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Guinea")
        self.assertEqual(response.context["guests_online"], 1)

    def test_members_and_guests_cannot_open_the_guest_list(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("Guinea", response.content.decode())

        self.client.force_login(self.guest)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertNotIn("Guinea", response.content.decode())

    def test_the_guest_list_is_paginated_with_online_guest_first(self):
        extras = [create_guest_user() for _ in range(GUESTS_PER_PAGE + 2)]
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["guests_total"], GUESTS_PER_PAGE + 4)
        self.assertEqual(len(response.context["guests"]), GUESTS_PER_PAGE)
        self.assertEqual(response.context["guests"][0]["id"], self.guest.pk)
        self.assertEqual(response.context["guests"][1]["id"], self.quiet.pk)
        self.assertContains(response, 'href="?page=2"')
        second = self.client.get(reverse("dashboard:messages"), {"page": 2})
        self.assertEqual(len(second.context["guests"]), 4)
        self.assertIn(extras[-1].pk, {row["id"] for row in second.context["guests"]})

    def test_only_the_latest_plays_are_loaded_for_each_guest(self):
        for _ in range(GUEST_ACTIVITY_LIMIT + 5):
            ActivityLog.objects.create(
                user=self.quiet,
                video=self.video,
                kind=ActivityLog.KIND_AUDIO,
                country="France",
                continent="Europe",
            )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        row = self.guests(response)[self.quiet.pk]
        self.assertEqual(len(row["activities"]), GUEST_ACTIVITY_LIMIT)
        self.assertEqual(row["activity_total"], GUEST_ACTIVITY_LIMIT + 5)
        self.assertTrue(row["activities_truncated"])
        self.assertContains(
            response, f"Only the latest {GUEST_ACTIVITY_LIMIT} are shown."
        )

    def test_old_guests_without_last_active_use_their_latest_play(self):
        old = create_guest_user()
        ActivityLog.objects.create(
            user=old,
            video=self.video,
            kind=ActivityLog.KIND_VIEW,
            country="Mali",
            continent="Africa",
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        row = self.guests(response)[old.pk]
        self.assertTrue(row["online"])
        self.assertIsNotNone(row["last_active"])
        self.assertEqual(row["country"], "Mali")
        self.assertEqual(row["continent"], "Africa")

    def test_date_and_time_filter_limits_guests_and_their_activity(self):
        now = timezone.now().replace(second=0, microsecond=0)
        in_range = now - timedelta(days=2)
        ActivityLog.objects.filter(user=self.guest).update(created_at=in_range)
        old = create_guest_user()
        Profile.objects.filter(user=old).update(
            last_active=now - timedelta(days=20),
            online_seconds=120,
            country="Mali",
            continent="Africa",
        )
        old_log = ActivityLog.objects.create(
            user=old,
            video=self.video,
            kind=ActivityLog.KIND_VIEW,
            country="Mali",
            continent="Africa",
        )
        ActivityLog.objects.filter(pk=old_log.pk).update(
            created_at=now - timedelta(days=20)
        )
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {
                "from": datetime_input(in_range - timedelta(hours=1)),
                "to": datetime_input(in_range + timedelta(hours=1)),
            },
        )
        rows = self.guests(response)
        self.assertEqual(set(rows), {self.guest.pk})
        row = rows[self.guest.pk]
        self.assertEqual(len(row["activities"]), 2)
        self.assertEqual(row["activity_total"], 2)
        self.assertTrue(row["online"])
        self.assertEqual((row["country"], row["continent"]), ("Guinea", "Africa"))
        self.assertContains(response, "Guests on the platform")

    def test_date_filter_keeps_guests_active_in_range_without_plays(self):
        now = timezone.now().replace(second=0, microsecond=0)
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {
                "from": datetime_input(now - timedelta(hours=4)),
                "to": datetime_input(now - timedelta(hours=1)),
            },
        )
        rows = self.guests(response)
        self.assertEqual(set(rows), {self.quiet.pk})
        self.assertEqual(rows[self.quiet.pk]["activities"], [])
        self.assertContains(response, "No activity in this range.")
        self.assertContains(response, "France")

    def test_date_filter_with_no_guest_matches_says_so(self):
        now = timezone.now().replace(second=0, microsecond=0)
        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("dashboard:messages"),
            {
                "from": datetime_input(now - timedelta(days=30)),
                "to": datetime_input(now - timedelta(days=20)),
            },
        )
        self.assertEqual(response.context["guests_total"], 0)
        self.assertContains(response, "No guests match this date range.")

    def test_visiting_any_page_marks_a_guest_active_and_remembers_location(self):
        visitor = create_guest_user()
        self.client.force_login(visitor)
        self.client.get(reverse("videos:list"))
        profile = Profile.objects.get(user=visitor)
        self.assertIsNotNone(profile.last_active)
        self.assertEqual(profile.country, "Local")
        self.assertEqual(profile.continent, "Local")
        # The visitor messenger's own online list still needs the Messages page.
        self.assertIsNone(profile.last_seen)
        self.assertFalse(services.is_online(visitor))

    def test_guest_time_online_accumulates_between_requests(self):
        self.client.force_login(self.guest)
        Profile.objects.filter(user=self.guest).update(
            last_active=timezone.now() - timedelta(seconds=30),
            online_seconds=10,
        )
        self.client.get(reverse("videos:list"))
        profile = Profile.objects.get(user=self.guest)
        self.assertGreaterEqual(profile.online_seconds, 40)
        self.assertLess(profile.online_seconds, 50)
        self.assertGreater(profile.last_active, timezone.now() - timedelta(seconds=5))

    def test_quick_repeat_requests_do_not_double_count(self):
        self.client.force_login(self.guest)
        self.client.get(reverse("videos:list"))
        first = Profile.objects.get(user=self.guest)
        self.client.get(reverse("videos:list"))
        second = Profile.objects.get(user=self.guest)
        self.assertEqual(second.online_seconds, first.online_seconds)
        self.assertEqual(second.last_active, first.last_active)

    def test_a_long_gap_starts_a_new_visit_without_counting_it(self):
        self.client.force_login(self.guest)
        Profile.objects.filter(user=self.guest).update(
            last_active=timezone.now() - timedelta(days=1),
            online_seconds=25,
        )
        self.client.get(reverse("videos:list"))
        profile = Profile.objects.get(user=self.guest)
        self.assertEqual(profile.online_seconds, 25)
        self.assertGreater(profile.last_active, timezone.now() - timedelta(seconds=5))

    def test_members_are_not_listed_as_guests_or_tracked(self):
        self.client.force_login(self.member)
        self.client.get(reverse("videos:list"))
        self.assertIsNone(Profile.objects.get(user=self.member).last_active)
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertNotIn(self.member.pk, self.guests(response))


class AudioSniffTests(TestCase):
    def test_common_recording_formats_are_recognised(self):
        cases = {
            b"\x1a\x45\xdf\xa3" + b"\x00" * 32: ("audio/webm", ".webm"),
            b"OggS" + b"\x00" * 32: ("audio/ogg", ".ogg"),
            b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 32: ("audio/mp4", ".m4a"),
            b"ID3" + b"\x00" * 32: ("audio/mpeg", ".mp3"),
            b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 20: ("audio/wav", ".wav"),
            b"fLaC" + b"\x00" * 32: ("audio/flac", ".flac"),
            b"\xff\xf1\x50\x80" + b"\x00" * 32: ("audio/aac", ".aac"),
            b"\xff\xfb\x90\x64" + b"\x00" * 32: ("audio/mpeg", ".mp3"),
        }
        for data, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(audio.sniff_audio(data), expected)

    def test_other_bytes_are_not_audio(self):
        self.assertIsNone(audio.sniff_audio(b"<html>not a recording</html>"))
        self.assertIsNone(audio.sniff_audio(b"\x00" * 64))
        self.assertIsNone(audio.sniff_audio(b"ID3"))
        self.assertIsNone(audio.sniff_audio(b""))


class AudioMessageTests(TestCase):
    def setUp(self):
        self._media = tempfile.TemporaryDirectory()
        self.addCleanup(self._media.cleanup)
        self._override = override_settings(MEDIA_ROOT=self._media.name)
        self._override.enable()
        self.addCleanup(self._override.disable)
        self._r2 = mock.patch("videos.r2_storage.is_configured", return_value=False)
        self._r2.start()
        self.addCleanup(self._r2.stop)
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.tom = make_member("tom", "Tom")
        self.conversation = services.direct_thread(self.ali, self.sara)
        self.url = reverse("messaging:send", args=[self.conversation.pk])
        self.thread_url = reverse("messaging:thread", args=[self.conversation.pk])
        self.client.force_login(self.ali)

    def post_audio(
        self,
        data=WEBM_BYTES,
        name="voice.webm",
        content_type="audio/webm",
        duration="7",
        body="",
        client=None,
        url=None,
    ):
        fields = {"duration": duration, "audio": SimpleUploadedFile(name, data, content_type=content_type)}
        if body:
            fields["body"] = body
        return (client or self.client).post(
            url or self.url,
            fields,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_a_voice_note_is_saved_and_streamed(self):
        response = self.post_audio()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        message = self.conversation.messages.get()
        self.assertEqual(message.body, "")
        self.assertTrue(message.has_audio)
        self.assertEqual(message.audio_mime, "audio/webm")
        self.assertEqual(message.audio_duration, 7)
        self.assertTrue(message.audio_path.startswith(audio.LOCAL_PREFIX))

        stream = self.client.get(reverse("messaging:audio", args=[message.pk]))
        self.assertEqual(stream.status_code, 200)
        self.assertEqual(stream["Content-Type"], "audio/webm")
        self.assertEqual(stream["Cache-Control"], "private, max-age=3600")
        self.assertEqual(stream["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(stream.streaming_content), WEBM_BYTES)

    def test_the_thread_and_list_show_the_voice_note(self):
        self.post_audio(duration="65")
        message = self.conversation.messages.get()
        audio_url = reverse("messaging:audio", args=[message.pk])
        response = self.client.get(self.thread_url)
        self.assertContains(
            response,
            f'<audio class="msg-audio" controls preload="metadata" src="{audio_url}">',
        )
        entry = response.context["days"][0]["entries"][0]
        self.assertEqual(entry["audio_url"], audio_url)
        self.assertEqual(entry["parts"], [])
        self.assertIsNone(entry["card"])
        inbox = self.client.get(reverse("messaging:inbox"))
        self.assertContains(inbox, "Voice message (1:05)")

    def test_the_live_thread_renders_a_new_voice_note(self):
        version = services.thread_version(self.conversation, self.sara)
        self.post_audio()
        other = Client()
        other.force_login(self.sara)
        data = other.get(
            reverse("messaging:updates", args=[self.conversation.pk]),
            {"thread": version},
        ).json()
        message = self.conversation.messages.get()
        url = reverse("messaging:audio", args=[message.pk])
        self.assertIn(f'src="{url}"', data["thread_html"])
        self.assertIn("msg-audio", data["thread_html"])

    def test_only_the_people_in_the_conversation_can_listen(self):
        self.post_audio()
        message = self.conversation.messages.get()
        url = reverse("messaging:audio", args=[message.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        sara = Client()
        sara.force_login(self.sara)
        self.assertEqual(sara.get(url).status_code, 200)
        tom = Client()
        tom.force_login(self.tom)
        self.assertEqual(tom.get(url).status_code, 404)
        staff = Client()
        staff.force_login(make_staff("boss", Profile.Access.WRITE))
        self.assertEqual(staff.get(url).status_code, 404)

    def test_administrators_can_listen_to_voice_notes_sent_to_them(self):
        guest = create_guest_user()
        conversation = services.administrators_thread(guest)
        guest_client = Client()
        guest_client.force_login(guest)
        response = self.post_audio(
            client=guest_client,
            url=reverse("messaging:send", args=[conversation.pk]),
        )
        self.assertEqual(response.status_code, 200)
        message = conversation.messages.get()
        staff = Client()
        staff.force_login(make_staff("reader", Profile.Access.READ))
        self.assertEqual(
            staff.get(reverse("messaging:audio", args=[message.pk])).status_code, 200
        )
        page = staff.get(reverse("dashboard:message_thread", args=[conversation.pk]))
        self.assertContains(
            page, f'src="{reverse("messaging:audio", args=[message.pk])}"'
        )
        self.assertContains(page, "msg-audio-log")
        listing = staff.get(reverse("dashboard:messages"))
        self.assertContains(listing, "Voice message (0:07)")

    def test_a_range_request_streams_only_the_requested_bytes(self):
        self.post_audio()
        message = self.conversation.messages.get()
        url = reverse("messaging:audio", args=[message.pk])
        response = self.client.get(url, HTTP_RANGE="bytes=2-5")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(
            response["Content-Range"], f"bytes 2-5/{len(WEBM_BYTES)}"
        )
        self.assertEqual(response["Content-Length"], "4")
        self.assertEqual(b"".join(response.streaming_content), WEBM_BYTES[2:6])
        bad = self.client.get(url, HTTP_RANGE="bytes=9999-")
        self.assertEqual(bad.status_code, 416)

    def test_non_audio_and_empty_uploads_are_refused(self):
        html = self.post_audio(
            data=b"<html>nope</html>", name="note.html", content_type="audio/webm"
        )
        self.assertEqual(html.status_code, 400)
        self.assertIn("audio", html.json()["error"].lower())
        empty = self.post_audio(data=b"", name="empty.webm")
        self.assertEqual(empty.status_code, 400)
        self.assertIn("empty", empty.json()["error"].lower())
        self.assertFalse(self.conversation.messages.exists())

    @mock.patch("messaging.audio.MAX_AUDIO_BYTES", 1024 * 1024)
    def test_a_voice_note_over_the_size_limit_is_refused(self):
        big = WEBM_BYTES + b"\x00" * (1024 * 1024)
        response = self.post_audio(data=big, name="big.webm")
        self.assertEqual(response.status_code, 400)
        self.assertIn("1 MB", response.json()["error"])
        self.assertFalse(self.conversation.messages.exists())

    def test_duration_is_clamped_and_a_caption_is_kept(self):
        response = self.post_audio(duration="9999", body="Listen to this")
        self.assertEqual(response.status_code, 200)
        message = self.conversation.messages.get()
        self.assertEqual(message.audio_duration, audio.MAX_AUDIO_SECONDS)
        self.assertEqual(message.body, "Listen to this")
        thread = self.client.get(self.thread_url)
        self.assertContains(thread, "Listen to this")
        self.assertContains(thread, "msg-audio")

        response = self.post_audio(duration="not-a-number")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.conversation.messages.order_by("-pk").first().audio_duration, 0
        )

    @override_settings(MESSAGE_HOURLY_LIMIT=1)
    def test_voice_notes_count_towards_the_hourly_limit(self):
        self.assertEqual(self.post_audio().status_code, 200)
        response = self.post_audio()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.conversation.messages.count(), 1)

    def test_r2_storage_is_used_when_configured(self):
        with mock.patch("videos.r2_storage.is_configured", return_value=True), mock.patch(
            "videos.r2_storage.upload_object"
        ) as upload:
            response = self.post_audio()
        self.assertEqual(response.status_code, 200)
        message = self.conversation.messages.get()
        self.assertTrue(message.audio_path.startswith("audio/messages/"))
        self.assertTrue(message.audio_path.endswith(".webm"))
        upload.assert_called_once()
        args, kwargs = upload.call_args
        self.assertEqual(args[0], message.audio_path)
        self.assertEqual(kwargs["content_type"], "audio/webm")

    def test_r2_audio_is_streamed_through_the_private_view(self):
        self.post_audio()
        message = self.conversation.messages.get()
        Message.objects.filter(pk=message.pk).update(
            audio_path="audio/messages/note.webm"
        )
        chunks = [WEBM_BYTES[:20], WEBM_BYTES[20:]]

        class Body:
            def iter_chunks(self, chunk_size=0):
                yield from chunks

            def close(self):
                pass

        with mock.patch(
            "messaging.views.r2_storage.get_object",
            return_value={
                "Body": Body(),
                "ContentLength": len(WEBM_BYTES),
                "ContentType": "audio/webm",
                "ContentRange": "",
            },
        ) as get_object:
            response = self.client.get(
                reverse("messaging:audio", args=[message.pk]), HTTP_RANGE="bytes=0-"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), WEBM_BYTES)
        get_object.assert_called_once_with(
            "audio/messages/note.webm", range_header="bytes=0-"
        )

    def test_a_storage_failure_is_reported(self):
        with mock.patch("videos.r2_storage.is_configured", return_value=True), mock.patch(
            "videos.r2_storage.upload_object",
            side_effect=audio.r2_storage.StorageError("down"),
        ):
            response = self.post_audio()
        self.assertEqual(response.status_code, 503)
        self.assertIn("Could not save", response.json()["error"])
        self.assertFalse(self.conversation.messages.exists())


class RetentionTests(TestCase):
    def setUp(self):
        self._media = tempfile.TemporaryDirectory()
        self.addCleanup(self._media.cleanup)
        self._override = override_settings(MEDIA_ROOT=self._media.name)
        self._override.enable()
        self.addCleanup(self._override.disable)
        self._r2 = mock.patch("videos.r2_storage.is_configured", return_value=False)
        self._r2.start()
        self.addCleanup(self._r2.stop)
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")
        self.conversation = services.direct_thread(self.ali, self.sara)

    def _message(self, body="hello", days_ago=0):
        message = services.send(self.conversation, self.ali, body)
        Message.objects.filter(pk=message.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )
        return message

    def _age(self, message, days=8):
        Message.objects.filter(pk=message.pk).update(
            created_at=timezone.now() - timedelta(days=days)
        )
        return message

    def test_messages_older_than_a_week_are_deleted_and_newer_ones_kept(self):
        old = self._message("old", days_ago=8)
        recent = self._message("recent", days_ago=6)
        self.assertEqual(retention.purge_old_messages(), 1)
        self.assertFalse(Message.objects.filter(pk=old.pk).exists())
        self.assertTrue(Message.objects.filter(pk=recent.pk).exists())

    def test_voice_note_files_are_removed_with_their_messages(self):
        stored = audio.store_audio(WEBM_BYTES, "audio/webm", ".webm")
        name = stored[len(audio.LOCAL_PREFIX) :]
        local_message = services.send_audio(
            self.conversation, self.ali, stored, "audio/webm", duration=3
        )
        self._age(local_message)
        self.assertTrue(default_storage.exists(name))

        r2_message = services.send_audio(
            self.conversation, self.ali, "audio/messages/old.webm", "audio/webm"
        )
        self._age(r2_message)

        with mock.patch("videos.r2_storage.delete_object") as delete:
            self.assertEqual(retention.purge_old_messages(), 2)
        delete.assert_called_once_with("audio/messages/old.webm")
        self.assertFalse(default_storage.exists(name))
        self.assertFalse(Message.objects.filter(pk__in=[local_message.pk, r2_message.pk]).exists())

    def test_a_storage_failure_still_deletes_the_expired_row(self):
        message = services.send_audio(
            self.conversation, self.ali, "audio/messages/old.webm", "audio/webm"
        )
        self._age(message)
        with mock.patch(
            "videos.r2_storage.delete_object",
            side_effect=audio.r2_storage.StorageError("down"),
        ):
            with self.assertLogs("messaging.retention", level="WARNING"):
                self.assertEqual(retention.purge_old_messages(), 1)
        self.assertFalse(Message.objects.filter(pk=message.pk).exists())

    def test_retention_days_can_be_changed_or_turned_off(self):
        message = self._message("four days", days_ago=4)
        with override_settings(MESSAGE_RETENTION_DAYS=3):
            self.assertEqual(retention.purge_old_messages(), 1)
        self.assertFalse(Message.objects.filter(pk=message.pk).exists())

        kept = self._message("four days again", days_ago=4)
        with override_settings(MESSAGE_RETENTION_DAYS=0):
            self.assertEqual(retention.purge_old_messages(), 0)
        self.assertTrue(Message.objects.filter(pk=kept.pk).exists())

    def test_purgemessages_command_supports_dry_run_and_days(self):
        old = self._message("old", days_ago=8)
        recent = self._message("recent", days_ago=1)

        out = StringIO()
        call_command("purgemessages", "--dry-run", stdout=out)
        self.assertIn("1 message(s)", out.getvalue())
        self.assertTrue(Message.objects.filter(pk=old.pk).exists())

        out = StringIO()
        call_command("purgemessages", stdout=out)
        self.assertIn("Deleted 1 message(s)", out.getvalue())
        self.assertFalse(Message.objects.filter(pk=old.pk).exists())
        self.assertTrue(Message.objects.filter(pk=recent.pk).exists())

        out = StringIO()
        call_command("purgemessages", "--days", "0", stdout=out)
        self.assertIn("disabled", out.getvalue().lower())


class NotificationEndpointTests(TestCase):
    def setUp(self):
        self.admin = make_staff("boss", Profile.Access.WRITE)
        self.ali = make_member("ali", "Ali")
        self.sara = make_member("sara", "Sara")

    def _poll(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("messaging:notifications"))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_visitor_is_notified_about_administrator_replies(self):
        conversation = services.administrators_thread(self.ali)
        message = services.send(conversation, self.admin, "Wa alaikum assalam")
        data = self._poll(self.ali)
        self.assertEqual(data["unread"], 1)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["id"], message.pk)
        self.assertEqual(item["conversation"], conversation.pk)
        self.assertEqual(item["sender"], "Administrators")
        self.assertEqual(item["preview"], "Wa alaikum assalam")
        self.assertFalse(item["audio"])
        self.assertEqual(
            item["url"], reverse("messaging:thread", args=[conversation.pk])
        )
        self.assertTrue(item["avatar"]["icon"])

    def test_guest_is_notified_in_their_own_thread(self):
        guest = create_guest_user()
        conversation = services.administrators_thread(guest)
        services.send(conversation, self.admin, "Hello")
        data = self._poll(guest)
        self.assertEqual(data["unread"], 1)
        self.assertEqual(data["items"][0]["sender"], "Administrators")
        # Another visitor's thread is not leaked into this poll.
        other = create_guest_user()
        services.send(services.administrators_thread(other), self.admin, "Secret")
        data = self._poll(guest)
        self.assertEqual(data["unread"], 1)
        self.assertEqual(len(data["items"]), 1)

    def test_member_direct_messages_notify_the_partner_only(self):
        conversation = services.direct_thread(self.ali, self.sara)
        services.send(conversation, self.ali, "Salam Sara")
        data = self._poll(self.sara)
        self.assertEqual(data["unread"], 1)
        item = data["items"][0]
        self.assertEqual(item["sender"], "Ali")
        self.assertEqual(
            item["url"], reverse("messaging:thread", args=[conversation.pk])
        )
        # The sender has nothing unread, and staff never see member chats.
        self.assertEqual(self._poll(self.ali)["unread"], 0)
        staff_data = self._poll(self.admin)
        self.assertEqual(staff_data["unread"], 0)
        self.assertEqual(staff_data["items"], [])

    def test_staff_are_notified_when_a_visitor_writes(self):
        conversation = services.administrators_thread(self.ali)
        services.send(conversation, self.ali, "Assalamu alaykum")
        data = self._poll(self.admin)
        self.assertEqual(data["unread"], 1)
        item = data["items"][0]
        self.assertEqual(item["sender"], "Ali (ali)")
        self.assertEqual(item["preview"], "Assalamu alaykum")
        self.assertEqual(
            item["url"], reverse("dashboard:message_thread", args=[conversation.pk])
        )
        self.assertFalse(item["avatar"]["icon"])

    def test_a_colleagues_reply_counts_but_is_not_announced_to_staff(self):
        conversation = services.administrators_thread(self.ali)
        services.send(conversation, self.ali, "Assalamu alaykum")
        services.send(conversation, self.admin, "Wa alaikum assalam")
        colleague = make_staff("other", Profile.Access.READ)
        data = self._poll(colleague)
        # The badge still counts the thread, but items stay empty: a staff
        # reply is not treated as a new visitor message.
        self.assertEqual(data["unread"], 1)
        self.assertEqual(data["items"], [])

    def test_opening_the_thread_clears_the_notification(self):
        conversation = services.administrators_thread(self.ali)
        services.send(conversation, self.admin, "Reply")
        self.client.force_login(self.ali)
        self.client.get(reverse("messaging:thread", args=[conversation.pk]))
        data = self._poll(self.ali)
        self.assertEqual(data["unread"], 0)
        self.assertEqual(data["items"], [])

    def test_voice_messages_are_described_in_the_notification(self):
        conversation = services.administrators_thread(self.ali)
        services.send_audio(
            conversation, self.admin, "audio/messages/voice.webm", "audio/webm", 65
        )
        data = self._poll(self.ali)
        self.assertEqual(data["unread"], 1)
        item = data["items"][0]
        self.assertTrue(item["audio"])
        self.assertEqual(item["preview"], "Voice message (1:05)")

    def test_the_poll_is_get_only(self):
        self.client.force_login(self.ali)
        response = self.client.post(reverse("messaging:notifications"))
        self.assertEqual(response.status_code, 405)

    def test_pages_load_the_notifier_and_the_toggle(self):
        self.client.force_login(self.ali)
        response = self.client.get(reverse("videos:list"))
        self.assertContains(response, "js/notifications.js")
        self.assertContains(response, 'data-notify-url="/messages/notifications/"')
        self.assertContains(response, "data-messages-link")
        response = self.client.get(reverse("messaging:inbox"))
        self.assertContains(response, "data-notify-toggle")
        self.assertContains(response, "Enable browser notifications")

        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertContains(response, "data-notify-toggle")


class NotificationFrontendSourceTests(TestCase):
    def test_notifier_uses_browser_notifications_and_toasts(self):
        source = (ROOT / "static" / "js" / "notifications.js").read_text(encoding="utf-8")
        self.assertIn("requestPermission", source)
        self.assertIn("showNotification", source)
        self.assertIn("fz:messages-changed", source)
        self.assertIn("data-notify-toggle", source)
        # The toast class must not reuse the queue player's ".fz-toast".
        self.assertNotIn('"fz-toast"', source)
        self.assertIn("fz-msg-toast", source)

    def test_toast_styles_are_loaded_on_every_page(self):
        css = (ROOT / "static" / "css" / "messages.css").read_text(encoding="utf-8")
        self.assertIn(".fz-msg-toaster", css)
        self.assertIn(".fz-msg-toast", css)
        self.assertIn("@keyframes fz-msg-toast-in", css)

    def test_service_worker_opens_the_conversation_on_click(self):
        sw = (ROOT / "core" / "templates" / "core" / "sw.js").read_text(encoding="utf-8")
        self.assertIn("notificationclick", sw)
        self.assertIn("js/notifications.js", sw)


class VoiceFrontendSourceTests(TestCase):
    def test_messages_script_records_and_uploads_voice_notes(self):
        source = (ROOT / "static" / "js" / "messages.js").read_text(encoding="utf-8")
        self.assertIn("MediaRecorder", source)
        self.assertIn("getUserMedia", source)
        self.assertIn("data-audio-tool", source)
        self.assertIn('form.append("audio"', source)
        self.assertIn("pagehide", source)

    def test_styles_cover_online_and_audio_ui(self):
        css = (ROOT / "static" / "css" / "messaging.css").read_text(encoding="utf-8")
        for selector in (
            ".msg-online",
            ".msg-presence-dot",
            ".msg-audio",
            ".msg-recording",
            ".msg-mic",
        ):
            self.assertIn(selector, css)
