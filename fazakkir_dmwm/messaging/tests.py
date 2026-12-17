from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.guests import create_guest_user
from accounts.models import Profile

from . import services
from .models import MAX_MESSAGE_LENGTH, Conversation, Message
from .views import _avatar_for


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
        self.assertContains(response, 'class="nav-messages-count">1</span>')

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

    def test_read_only_staff_see_every_conversation(self):
        self.client.force_login(self.reader)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(self.pks(response)), sorted([self.admin_thread.pk, self.direct.pk])
        )
        self.assertNotContains(response, 'name="find"')

    def test_filters_split_administrator_and_member_conversations(self):
        self.client.force_login(self.admin)
        admin_only = self.client.get(reverse("dashboard:messages"), {"kind": "administrators"})
        self.assertEqual(self.pks(admin_only), [self.admin_thread.pk])
        direct_only = self.client.get(reverse("dashboard:messages"), {"kind": "direct"})
        self.assertEqual(self.pks(direct_only), [self.direct.pk])

    def test_unknown_filter_falls_back_to_all(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"), {"kind": "nope"})
        self.assertEqual(response.context["kind"], "all")
        self.assertEqual(len(self.pks(response)), 2)

    def test_unread_filter_only_lists_unanswered_administrator_threads(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"), {"kind": "unread"})
        self.assertEqual(self.pks(response), [self.admin_thread.pk])

    def test_search_matches_names_and_message_text(self):
        self.client.force_login(self.admin)
        by_text = self.client.get(reverse("dashboard:messages"), {"q": "lunch"})
        self.assertEqual(self.pks(by_text), [self.direct.pk])
        by_name = self.client.get(reverse("dashboard:messages"), {"q": "sara"})
        self.assertEqual(self.pks(by_name), [self.direct.pk])
        by_admin_text = self.client.get(reverse("dashboard:messages"), {"q": "assalamu"})
        self.assertEqual(self.pks(by_admin_text), [self.admin_thread.pk])

    def test_opening_a_thread_clears_the_admin_unread_state(self):
        self.client.force_login(self.admin)
        self.client.get(reverse("dashboard:message_thread", args=[self.admin_thread.pk]))
        self.assertEqual(services.unread_count(self.admin), 0)

    def test_member_conversation_shows_both_sides_without_a_composer(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:message_thread", args=[self.direct.pk]))
        self.assertContains(response, "Lunch?")
        self.assertContains(response, "Ali")
        self.assertContains(response, "Sara")
        self.assertNotContains(response, 'id="msgComposer"')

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
        self.client.post(reverse("messaging:send", args=[self.direct.pk]), {"body": "Nope"})
        self.assertEqual(Message.objects.count(), before)

    def test_dashboard_tab_is_active_and_shows_the_unread_count(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(response.context["active_tab"], "messages")
        self.assertContains(response, 'href="/manage/messages/"')
        self.assertContains(response, 'class="nav-messages-count">1</span>')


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
        self.assertEqual(statuses[self.ali_thread.pk], "awaiting")
        self.assertEqual(statuses[self.sara_thread.pk], "answered")
        self.assertEqual(statuses[self.direct.pk], "review")

    def test_stats_count_each_kind_of_conversation(self):
        response = self.client.get(reverse("dashboard:messages"))
        self.assertEqual(
            response.context["stats"],
            {"awaiting": 1, "unread": 1, "administrators": 2, "direct": 1},
        )

    def test_staff_replies_are_flagged_in_the_log(self):
        response = self.client.get(
            reverse("dashboard:message_thread", args=[self.sara_thread.pk])
        )
        entries = [entry for day in response.context["days"] for entry in day["entries"]]
        self.assertEqual([entry["staff"] for entry in entries], [False, True])
        self.assertContains(response, "is-staff")

    def test_member_threads_explain_that_they_are_for_review(self):
        response = self.client.get(reverse("dashboard:message_thread", args=[self.direct.pk]))
        self.assertContains(response, "Conversations between members are for review.")
        self.assertNotContains(response, 'id="msgComposer"')

    def test_details_list_both_participants(self):
        response = self.client.get(reverse("dashboard:message_thread", args=[self.direct.pk]))
        names = [person["name"] for person in response.context["participants"]]
        self.assertEqual(names, ["Ali (ali)", "Sara (sara)"])
        self.assertEqual(response.context["message_count"], 1)


class AvatarTests(TestCase):
    def test_avatar_colour_depends_only_on_the_name(self):
        avatar = _avatar_for("Ali")
        self.assertEqual(avatar, _avatar_for("Ali"))
        self.assertEqual(avatar["initial"], "A")
        self.assertTrue(0 <= avatar["tone"] < 6)
