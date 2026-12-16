from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from redis.exceptions import ConnectionError
from telegram.error import Forbidden, RetryAfter

from .booking import available, cancel, catalog, launch, reserve, signature
from .management.commands.bot import receive
from .management.commands.deliver import claim, send
from .menu import route
from .models import Campaign, Client, Delivery, Master, Service, Shift, Visit


@override_settings(PROMOTIONS_ENABLED=True)
class BookingTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch("salon.booking.KEY", "beauty:tests"))
        Master.objects.get_or_create(pk=1, defaults={"name": "Основной мастер"})
        self.a = Client.objects.create(id=1, name="Анна")
        self.b = Client.objects.create(id=2, name="Елена")
        self.t = (timezone.localtime() + timedelta(days=3)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        self.step = timedelta(minutes=30)
        self.shift = Shift.objects.create(start=self.t, end=self.t + 4 * self.step)
        self.s = Service.objects.create(name="Уход", price=500, minutes=60)

    def book(self):
        return reserve(self.a, self.t, self.s.pk, signature(self.a, self.t, self.s))

    def test_calendar(self):
        action = "book"
        for prefix in ["d:", "t:", "s:", "confirm:"]:
            _, keyboard = route(self.a, action)
            buttons = [b for row in keyboard.inline_keyboard for b in row]
            self.assertTrue(
                all(0 < len(b.callback_data.encode()) <= 64 for b in buttons)
            )
            action = next(
                b.callback_data for b in buttons if b.callback_data.startswith(prefix)
            )
        self.assertIn("Вы записаны", route(self.a, action)[0])
        self.assertIn("Уход", route(self.a, "mine")[1].inline_keyboard[0][0].text)
        self.assertFalse(cancel(Visit.objects.get().pk, self.b))
        self.assertTrue(cancel(Visit.objects.get().pk, self.a))
        route(self.a, action)
        self.assertEqual(Visit.objects.count(), 1)
        self.assertEqual(Delivery.objects.get().state, "skipped")
        self.assertTrue(self.book())

    def test_boundaries(self):
        def slots():
            return available(self.t.date(), self.t.date() + timedelta(days=1), [self.s])

        self.assertEqual(
            list(slots()), [self.t, self.t + self.step, self.t + 2 * self.step]
        )
        for delta in [timedelta(minutes=1), 3 * self.step]:
            t = self.t + delta
            self.assertIsNone(
                reserve(self.a, t, self.s.pk, signature(self.a, t, self.s))
            )
        self.book()
        self.assertEqual(list(slots()), [self.t + 2 * self.step])
        self.shift.start += self.step
        with self.assertRaises(ValidationError):
            self.shift.full_clean()

    def test_duration_filter(self):
        Service.objects.create(name="Маска", price=300, minutes=30)
        _, k = route(self.a, f"t:{int((self.t + 3 * self.step).timestamp())}")
        self.assertIn("Маска", str(k))
        self.assertNotIn("Уход", str(k))

    def test_price(self):
        token = signature(self.a, self.t, self.s)
        self.s.price = 600
        self.s.save()
        self.assertIsNone(reserve(self.a, self.t, self.s.pk, token))
        self.book()
        self.s.price = 700
        self.s.save()
        self.assertEqual(Visit.objects.get().price, 600)

    def test_race(self):
        barrier = Barrier(2)

        def run(client, start):
            try:
                token = signature(client, start, self.s)
                barrier.wait(timeout=5)
                return reserve(client, start, self.s.pk, token)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            jobs = [
                pool.submit(run, self.a, self.t),
                pool.submit(run, self.b, self.t + self.step),
            ]
            self.assertEqual(sum(bool(j.result()) for j in jobs), 1)

    def test_cache(self):
        self.assertEqual(catalog(), [self.s])
        self.assertEqual(cache.get("beauty:tests"), [self.s])
        self.s.active = False
        self.s.save()
        self.assertEqual(catalog(), [])
        with patch("salon.booking.cache") as broken:
            broken.get.side_effect = broken.set.side_effect = ConnectionError()
            self.assertEqual(catalog(), [])

    def promo(self):
        from .test_helpers import accept_fixture

        accept_fixture(self.a, ads=True)
        c = Campaign.objects.create(text="Скидка")
        self.assertEqual(launch(c.pk), 1)
        self.assertEqual(launch(c.pk), 0)

    def test_opt_out(self):
        self.promo()
        from .privacy import interact

        interact(self.a.pk, {"name": self.a.name, "username": ""}, "off", "bot")
        self.assertIsNone(claim())

    def test_worker(self):
        self.promo()
        bot = AsyncMock()
        async_to_sync(send)(bot, *claim())
        bot.send_message.assert_awaited_once()
        self.assertEqual(Delivery.objects.get().state, "sent")

    def test_retry(self):
        self.promo()
        bot = AsyncMock()
        bot.send_message.side_effect = RetryAfter(2)
        self.assertEqual(async_to_sync(send)(bot, *claim()), 3)
        self.assertIsNone(claim())
        Delivery.objects.update(due=timezone.now())
        bot.send_message.side_effect = Forbidden("blocked")
        async_to_sync(send)(bot, *claim())
        self.assertEqual(Delivery.objects.get().state, "failed")

    def test_admin_cancel(self):
        visit = self.book()
        self.assertTrue(cancel(visit.pk))
        job, text = claim()
        self.assertEqual(job.kind, "cancel")
        self.assertIn("Уход", text)

    def test_admin(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        for model in ["shift", "visit", "client", "campaign", "delivery", "service"]:
            self.assertEqual(self.client.get(f"/admin/salon/{model}/").status_code, 200)
        day = self.t.strftime("%Y-%m-%d")
        data = {
            "master": 1,
            "start_0": day,
            "start_1": "12:00",
            "end_0": day,
            "end_1": "14:00",
            "step": "15",
        }
        self.assertEqual(
            self.client.post("/admin/salon/shift/add/", data).status_code, 302
        )
        self.assertContains(
            self.client.post("/admin/salon/shift/add/", data), "пересекаются"
        )

    def test_telegram(self):
        update = AsyncMock()
        update.effective_chat.type = "private"
        update.callback_query = None
        update.message.text = "/start book"
        update.effective_user.id = 123
        update.effective_user.full_name = "Тест"
        update.effective_user.username = None
        async_to_sync(receive)(update, None)
        update.effective_message.reply_text.assert_awaited_once()

    def test_reminder(self):
        visit = self.book()
        job = Delivery.objects.get()
        self.assertEqual(job.due, visit.start - timedelta(hours=24))
        self.assertIsNone(claim())
        Delivery.objects.update(due=timezone.now())
        self.assertIn("Напоминаем", claim()[1])

    def test_admin_action(self):
        self.client.force_login(get_user_model().objects.create_superuser("owner"))
        visit = self.book()
        url = "/admin/salon/visit/"
        self.assertContains(self.client.get(url), "cancel_selected")
        self.client.post(
            url, {"action": "cancel_selected", "_selected_action": [visit.pk]}
        )
        visit.refresh_from_db()
        self.assertTrue(visit.cancelled)

    def test_delayed_promo(self):
        from .test_helpers import accept_fixture

        accept_fixture(self.a, ads=True)
        c = Campaign.objects.create(text="Акция", planned=self.t)
        self.assertEqual(launch(c.pk), 1)
        self.assertIsNone(claim())

    def test_empty(self):
        Shift.objects.all().delete()
        self.assertIn("нет доступных", route(self.a, "book")[0])

    def test_demo(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("demo")
        Client.objects.all().delete()
        Service.objects.all().delete()
        Shift.objects.all().delete()
        call_command("demo")
        self.assertEqual(Shift.objects.count(), 14)
        self.assertEqual(Service.objects.count(), 2)

    def test_callback(self):
        update = AsyncMock()
        update.effective_chat.type = "private"
        update.callback_query.data = "book"
        update.effective_user.id = 123
        update.effective_user.full_name = "Тест"
        update.effective_user.username = None
        async_to_sync(receive)(update, None)
        update.callback_query.answer.assert_awaited_once()
        update.callback_query.edit_message_text.assert_awaited_once()

    def test_dashboard_date(self):
        self.client.force_login(get_user_model().objects.create_superuser("owner"))
        self.book()
        day = self.t.date().isoformat()
        response = self.client.get("/admin/", {"date": day})
        self.assertContains(response, "Анна")
        self.assertContains(response, "?date=" + day)
        response = self.client.get("/admin/salon/shift/add/", {"date": day})
        self.assertContains(response, "10:00:00")
        self.assertContains(response, "18:00:00")
        self.assertEqual(
            self.client.get("/admin/", {"date": "9999-12-31"}).status_code, 200
        )

    def test_preview_access(self):
        self.assertEqual(self.client.get("/admin/preview/").status_code, 302)
        self.client.force_login(
            get_user_model().objects.create_user("staff", is_staff=True)
        )
        self.assertEqual(self.client.get("/admin/preview/").status_code, 403)
        self.book()
        self.assertNotContains(
            self.client.get("/admin/", {"date": self.t.date().isoformat()}), "Анна"
        )

    def test_preview_rollback(self):
        self.client.force_login(get_user_model().objects.create_superuser("owner"))
        for demo in (False, True):
            if demo:
                Shift.objects.all().delete()
                Service.objects.all().delete()
            action = "reset"
            for prefix in (
                "terms",
                "agree:",
                "read:",
                "allow:",
                "d:",
                "t:",
                "s:",
                "confirm:",
            ):
                page = self.client.post("/admin/preview/", {"action": action})
                action = next(
                    b.callback_data
                    for row in page.context["rows"]
                    for b in row
                    if b.callback_data.startswith(prefix)
                )
            self.assertContains(
                self.client.post("/admin/preview/", {"action": action}), "Вы записаны"
            )
            self.assertEqual(Client.objects.count(), 2)
            self.assertFalse(Visit.objects.exists())
            self.assertFalse(Delivery.objects.exists())
            self.assertEqual(Service.objects.count(), int(not demo))
            self.assertEqual(Shift.objects.count(), int(not demo))

    def test_invalid_buttons(self):
        from .menu import respond

        for action in (
            "m:999912",
            "d:bad",
            "cancel:99999999999999999999999999",
            "confirm:x",
            "t:999999999999",
        ):
            self.assertIn("устарела", respond(self.a, action)[0])

    def test_network_retry_is_per_recipient(self):
        from telegram.error import NetworkError

        from .test_helpers import accept_fixture

        accept_fixture(self.b, ads=True)
        accept_fixture(self.a, ads=True)
        launch(Campaign.objects.create(text="Пример").pk)
        bot = AsyncMock()
        bot.send_message.side_effect = NetworkError("offline")
        first = claim()
        self.assertEqual(async_to_sync(send)(bot, *first), 0.1)
        self.assertNotEqual(first[0].client_id, claim()[0].client_id)
