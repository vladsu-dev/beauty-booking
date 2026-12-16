from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .documents import documents
from .models import Acceptance, Client, Delivery, Edition, LegalSettings
from .privacy import interact


@override_settings(PROMOTIONS_ENABLED=True)
class PrivacyTests(TransactionTestCase):
    def setUp(self):
        self.config, _ = LegalSettings.objects.update_or_create(
            pk=1,
            defaults={
                **dict.fromkeys(LegalSettings().info(), "Тест"),
                "published": True,
            },
        )
        self.defaults = {"name": "Ирина", "username": "irina"}

    def step(self, action, *, uid=71, origin="bot", locked=True):
        (text, keyboard), gate = interact(uid, self.defaults, action, origin, items=[])
        self.assertEqual(gate, locked, action)
        buttons = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertTrue(all(0 < len(b.encode()) <= 64 for b in buttons))
        return text, buttons

    def button(self, action, prefix, **kwargs):
        _, keys = self.step(action, **kwargs)
        return next(key for key in keys if key.startswith(prefix + ":"))

    def consent_button(self, **kwargs):
        agree = self.button("terms", "agree", **kwargs)
        read = self.button(agree, "read", **kwargs)
        return self.button(read, "allow", **kwargs)

    def accept(self):
        action = self.consent_button()
        self.step(action, locked=False)
        return Client.objects.get(pk=71)

    def assert_no_data(self):
        for model in (Client, Acceptance, Edition):
            self.assertFalse(model.objects.exists(), model.__name__)

    def test_no_client_before_separate_consent_or_after_decline(self):
        for action in ("book", "mine", "prefs", "on", "off", "allow", "legal"):
            self.step(action)
        self.assert_no_data()
        self.consent_button()
        self.assert_no_data()
        self.step("decline")
        self.step("book")
        self.assert_no_data()

    def test_consent_bound_to_user_origin_and_time(self):
        action = self.consent_button(origin="mini")
        self.step(action, uid=72, origin="mini")
        self.step(action, origin="bot")
        self.step(action[:-1] + ("0" if action[-1] != "0" else "1"), origin="mini")
        stamp = int(action.split(":")[1])
        for now in (stamp - 1, stamp + 1801):
            with patch("salon.privacy.time.time", return_value=now):
                self.step(action, origin="mini")
        self.assert_no_data()
        self.step(action, origin="mini", locked=False)
        self.step(action, origin="mini", locked=False)
        client = Client.objects.get()
        self.assertEqual(client.pk, 71)
        self.assertIsNotNone(client.accepted_at)
        self.assertEqual(client.edition.texts, documents(self.config.info()))
        self.assertEqual(
            list(Acceptance.objects.order_by("pk").values_list("event", "origin")),
            [("terms", "mini"), ("consent", "mini")],
        )

    def test_revision_invalidates_previous_button_and_requires_new_consent(self):
        old = self.consent_button()
        self.config.contact = "Контакт 2"
        self.config.save()
        self.step(old)
        self.assert_no_data()
        first = self.accept().edition
        self.config.contact = "Контакт 3"
        self.config.save()
        self.step("mine")
        self.step("book")
        self.assertEqual(Client.objects.get().edition, first)
        second = self.accept().edition
        self.assertNotEqual(first, second)
        self.assertEqual(Edition.objects.count(), 2)
        self.assertEqual(Acceptance.objects.filter(event="consent").count(), 2)

    def test_advertising_is_separate_and_old_button_cannot_resubscribe(self):
        client = self.accept()
        self.step("on", locked=False)
        client.refresh_from_db()
        self.assertFalse(client.subscribed)
        self.assertIsNone(client.ads_at)
        action = self.button("ads", "subscribe", locked=False)
        self.step(action, locked=False)
        self.step(action, locked=False)
        client.refresh_from_db()
        self.assertTrue(client.subscribed)
        self.assertIsNotNone(client.ads_at)
        promo = Delivery.objects.create(client=client, kind="promo", due=timezone.now())
        notice = Delivery.objects.create(
            client=client, kind="reminder", due=timezone.now()
        )
        self.step("off", locked=False)
        self.step("off", locked=False)
        self.step(action, locked=False)
        client.refresh_from_db()
        self.assertFalse(client.subscribed)
        self.assertIsNotNone(client.stopped_at)
        promo.refresh_from_db()
        notice.refresh_from_db()
        self.assertEqual((promo.state, notice.state), ("skipped", "pending"))
        self.assertEqual(Acceptance.objects.filter(event="off").count(), 1)
        self.assertEqual(Acceptance.objects.filter(event="ads").count(), 1)
        fresh = self.button("ads", "subscribe", locked=False)
        self.assertNotEqual(action, fresh)
        self.step(fresh, locked=False)
        self.assertTrue(Client.objects.get().subscribed)

    def test_unsubscribe_even_when_documents_are_not_published(self):
        self.accept()
        self.step(self.button("ads", "subscribe", locked=False), locked=False)
        self.config.published = False
        self.config.save()
        self.step("off")
        self.assertFalse(Client.objects.get().subscribed)
        self.step("book")

    def test_every_field_required_for_publication(self):
        self.config.full_clean()
        for field in self.config.info():
            with self.subTest(field=field):
                setattr(self.config, field, "  ")
                with self.assertRaises(ValidationError) as error:
                    self.config.full_clean()
                self.assertIn(field, error.exception.message_dict)
                self.config.save()
                _, actions = self.step("terms")
                self.assertFalse(any(key.startswith("agree:") for key in actions))
                setattr(self.config, field, "Тест")
        self.assert_no_data()

    def test_public_page(self):
        self.config.contact = "<контакт>"
        self.config.save()
        response = self.client.get("/app/documents/")
        self.assertContains(response, "Политика обработки персональных данных")
        self.assertContains(response, "&lt;контакт&gt;")
        self.assertNotContains(response, "{{")
        self.assert_no_data()
        self.config.published = False
        self.config.save()
        self.assertEqual(self.client.get("/app/documents/").status_code, 404)

    def test_terms_time_matches_click(self):
        with patch("salon.privacy.time.time", return_value=1800000000):
            agree = self.button("terms", "agree")
        with patch("salon.privacy.time.time", return_value=1800000060):
            read = self.button(agree, "read")
            allow = self.button(read, "allow")
            self.step(allow, locked=False)
        self.assertEqual(
            Acceptance.objects.get(event="terms").at.timestamp(), 1800000060
        )

    @override_settings(PROMOTIONS_ENABLED=False)
    def test_disabled_promotions(self):
        client = self.accept()
        _, keys = self.step("ads", locked=False)
        self.assertFalse(any(k.startswith("subscribe:") for k in keys))
        self.assertFalse(client.subscribed)
        self.assertNotContains(
            self.client.get("/app/documents/"), "Согласие на рекламные сообщения"
        )

    def test_access_rules(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission

        staff = get_user_model().objects.create_user("test-staff", is_staff=True)
        staff.user_permissions.add(
            *Permission.objects.filter(
                codename__in=[
                    "view_visit",
                    "view_delivery",
                    "view_acceptance",
                    "view_edition",
                    "view_legalsettings",
                ]
            )
        )
        self.client.force_login(staff)
        for url in [
            "documents/",
            "salon/visit/",
            "salon/delivery/",
            "salon/acceptance/",
            "salon/edition/",
            "salon/legalsettings/",
        ]:
            self.assertEqual(self.client.get("/admin/" + url).status_code, 403, url)

    def test_login_limit(self):
        from .access import LoginForm

        with patch("salon.access.cache") as storage:
            storage.add.return_value = False
            storage.incr.return_value = 9
            form = LoginForm(data={"username": "operator", "password": "example"})
            self.assertFalse(form.is_valid())
            self.assertIn("Слишком много попыток", str(form.errors))

    def test_chat_entry_gate(self):
        from telegram import User

        from .menu import handle

        user = User(71, "Ирина", False)
        for action in (
            "book",
            "mine",
            "confirm:1800000000:1:1:old",
            "r:4:book",
            "cancel:1",
        ):
            text, markup = handle(user, action)
            self.assertIn("соглашение", text)
            self.assertFalse(
                any(
                    b.callback_data.startswith("d:")
                    for row in markup.inline_keyboard
                    for b in row
                )
            )
        self.assert_no_data()
        self.accept()
        self.assertIn("Мои записи", handle(user, "mine")[0])

    def test_admin_can_save_draft_but_not_publish_empty(self):
        from django.contrib.auth import get_user_model

        self.client.force_login(get_user_model().objects.create_superuser("owner"))
        url = "/admin/salon/legalsettings/1/change/"
        empty = dict.fromkeys(self.config.info(), "")
        self.assertEqual(self.client.post(url, empty).status_code, 302)
        self.assertContains(
            self.client.post(url, {**empty, "published": "on"}), "Заполните поле"
        )
        self.assertContains(
            self.client.get("/admin/documents/"), "Проекты для проверки"
        )
        self.assertEqual(self.client.get("/app/documents/").status_code, 404)
