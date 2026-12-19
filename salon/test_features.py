import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from telegram import User

from .booking import available, reserve, signature, terms
from .menu import handle, respond
from .models import Client, Delivery, Master, Service, Shift, Visit
from .office import ScheduleForm


class Features(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch("salon.booking.KEY", "beauty:tests3"))
        self.one, _ = Master.objects.get_or_create(pk=1, defaults={"name": "Лена"})
        self.two = Master.objects.create(pk=2, name="Мария")
        self.a = Client.objects.create(pk=541, name="Тест")
        self.b = Client.objects.create(pk=542, name="Второй")
        self.item = Service.objects.create(name="Уход", price=900, minutes=60)
        self.t = timezone.localtime().replace(
            hour=10, minute=0, second=0, microsecond=0
        ) + timedelta(days=4)
        self.hour = timedelta(hours=1)
        for m in [self.one, self.two]:
            Shift.objects.create(master=m, start=self.t, end=self.t + 4 * self.hour)

    def login(self):
        self.client.force_login(get_user_model().objects.create_superuser("owner"))

    def book(self, client=None, master=1, when=None, old=None):
        client = client or self.a
        start = when or self.t
        sig = signature(client, start, terms(self.item, old), master, old)
        return reserve(
            client, start, self.item.pk, sig, master, old.pk if old else None
        )

    def test_parallel_masters(self):
        self.assertTrue(self.book())
        self.assertIsNone(self.book(master=2))
        self.assertTrue(self.book(self.b, 2))
        self.assertIsNone(self.book(self.b, 1))
        self.assertEqual(Visit.objects.count(), 2)

    def test_master_limits(self):
        self.two.services.add(
            Service.objects.create(name="Другая", minutes=30, price=100)
        )
        slots = available(self.t.date(), self.t.date() + timedelta(days=1), [self.item])
        self.assertEqual(slots[self.t][self.item.pk], [self.one])
        self.assertIsNone(self.book(master=2))
        self.one.active = False
        self.one.save()
        self.assertFalse(
            available(self.t.date(), self.t.date() + timedelta(days=1), [self.item])
        )
        self.assertIsNone(self.book())

    def test_shift_overlap(self):
        self.book()
        s = Shift.objects.get(master=self.one)
        s.master = self.two
        with self.assertRaises(ValidationError):
            s.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Shift.objects.create(master=self.one, start=self.t, end=self.t + self.hour)

    def test_move_preserves_terms_and_reminder(self):
        original = self.book()
        self.item.price = 2000
        self.item.minutes = 90
        self.item.save()
        new = self.book(master=2, when=self.t + self.hour / 2, old=original)
        self.assertEqual(new.previous_id, original.pk)
        self.assertEqual((new.price, new.end - new.start), (900, self.hour))
        original.refresh_from_db()
        self.assertEqual(original.status, "Перенесена")
        self.assertEqual(Delivery.objects.get(visit=original).state, "skipped")
        self.assertEqual(Delivery.objects.get(state="pending").visit, new)
        self.assertIsNone(self.book(when=self.t + 2 * self.hour, old=original))

    def test_move_conflict_rolls_back(self):
        old = self.book()
        self.book(self.b, 2, self.t + self.hour)
        self.assertIsNone(self.book(master=2, when=self.t + self.hour, old=old))
        old.refresh_from_db()
        self.assertFalse(old.cancelled)
        self.assertEqual(Delivery.objects.get(visit=old).state, "pending")
        self.assertIsNone(self.book(self.b, 1, self.t + 2 * self.hour, old))

    def test_bot_flow(self):
        visit = self.book()
        action = f"r:{visit.pk}:book"
        for suffix in ["d:", "t:", "s:", "confirm:"]:
            _, kb = respond(self.a, action)
            options = [b.callback_data for row in kb.inline_keyboard for b in row]
            self.assertTrue(all(len(x.encode()) <= 64 for x in options))
            action = next(x for x in options if x.startswith(f"r:{visit.pk}:{suffix}"))
        self.assertIn("перенесена", respond(self.a, action)[0])
        self.assertEqual(Visit.objects.get(cancelled=False).master, self.two)
        self.assertIn("недоступна", respond(self.b, action)[0])

    def test_pick(self):
        action = f"s:{int(self.t.timestamp())}:{self.item.pk}"
        msg, kb = respond(self.a, action)
        self.assertIn("Выберите мастера", msg)
        choice = next(
            b for row in kb.inline_keyboard for b in row if b.text == self.two.name
        )
        msg, kb = respond(self.a, choice.callback_data)
        self.assertIn(self.two.name, msg)
        respond(self.a, kb.inline_keyboard[0][0].callback_data)
        self.assertEqual(Visit.objects.get().master, self.two)

    def test_client_card(self):
        self.login()
        old = self.book()
        self.book(master=2, old=old)
        response = self.client.get(f"/admin/salon/client/{self.a.pk}/change/")
        self.assertContains(response, "Перенесена")
        self.assertContains(response, "Мария")

    def test_revenue(self):
        self.login()
        future = self.book()
        yesterday = self.t - timedelta(days=5)
        for i, status in enumerate(["planned", "absent", "unpaid", "paid"]):
            t = yesterday + i * self.hour
            Visit.objects.create(
                service=self.item,
                master=self.two,
                client=self.a,
                start=t,
                end=t + self.hour,
                title="Уход",
                price=750,
                outcome=status,
            )
        self.client.post(
            "/admin/salon/visit/",
            {
                "action": "paid",
                "_selected_action": [future.pk, Visit.objects.get(start=yesterday).pk],
            },
        )
        future.refresh_from_db()
        self.assertEqual(future.outcome, "planned")
        response = self.client.get(
            "/admin/report/", {"month": yesterday.strftime("%Y-%m"), "master": 2}
        )
        report = response.context["summary"]
        self.assertEqual(
            (report["income"], report["paid"], report["attended"], report["missed"]),
            (1500, 2, 3, 1),
        )

    def test_generator(self):
        self.login()
        data = {
            "master": 2,
            "month": "2032-02",
            "start": "09:00",
            "end": "18:00",
            "pause": "12:30",
            "resume": "13:30",
            "weekdays": list(range(7)),
            "exclude": "1, 5",
            "step": 15,
        }
        url = "/admin/month/"
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        shifts = Shift.objects.filter(start__year=2032)
        self.assertEqual(shifts.count(), 54)
        self.assertEqual(shifts.filter(start__day=29).count(), 2)
        self.assertFalse(shifts.filter(start__day=1).exists())
        for fields in (
            {"exclude": "30"},
            {"pause": "20:00"},
            {"end": "09:00"},
            {"resume": ""},
            {"step": 0},
        ):
            self.assertFalse(ScheduleForm({**data, **fields}).is_valid())

    def test_permissions(self):
        self.client.force_login(
            get_user_model().objects.create_user("other", is_staff=True)
        )
        for url in ["month", "report", "mini"]:
            self.assertEqual(self.client.get(f"/admin/{url}/").status_code, 403)

    def test_sandbox(self):
        self.login()

        def step(action):
            return self.client.post("/admin/mini/", {"action": action}).json()

        data = step("book")
        for prefix in (
            "terms",
            "agree:",
            "read:",
            "allow:",
            "d:",
            "t:",
            "s:",
            "pick:",
            "confirm:",
        ):
            data = step(
                next(
                    i["action"]
                    for row in data["rows"]
                    for i in row
                    if i["action"].startswith(prefix)
                )
            )
        self.assertIn("Вы записаны", data["message"])
        self.assertIn("Уход", str(step("mine")))
        self.assertFalse(Visit.objects.exists())
        self.assertFalse(Delivery.objects.exists())
        step("reset")
        self.assertTrue(step("mine")["gate"])

    @override_settings(MINI_APP_URL="https://example.org/app/")
    def test_button(self):
        from .test_helpers import accept_fixture

        accept_fixture(Client.objects.create(pk=881, name="Имя"))
        _, kb = handle(User(881, "Имя", False), "home")
        self.assertEqual(
            kb.inline_keyboard[0][0].web_app.url, "https://example.org/app/"
        )

    @patch.dict("os.environ", {"BOT_TOKEN": "test-only"})
    def test_app(self):
        from .test_helpers import publish_fixture

        publish_fixture()

        def signed(age):
            pairs = {
                "auth_date": str(int(time.time()) - age),
                "user": json.dumps({"id": 782, "first_name": "Тест"}),
                "query_id": "ab+c",
            }
            key = hmac.new(b"WebAppData", b"test-only", hashlib.sha256).digest()
            body = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
            pairs["hash"] = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
            return urlencode(pairs)

        url = "/app/api/"
        valid = signed(1)
        for raw in (
            "",
            signed(4000),
            signed(-90),
            valid + "&user=x",
            valid.replace("782", "783"),
        ):
            self.assertEqual(self.client.post(url, {"initData": raw}).status_code, 403)
        self.assertFalse(Client.objects.filter(pk=782).exists())
        self.assertEqual(self.client.get(url).status_code, 405)
        data = self.client.post(url, {"initData": valid, "action": "book"}).json()
        for prefix in (
            "terms",
            "agree:",
            "read:",
            "allow:",
            "d:",
            "t:",
            "s:",
            "pick:",
            "confirm:",
        ):
            action = next(
                i["action"]
                for row in data["rows"]
                for i in row
                if i["action"].startswith(prefix)
            )
            data = self.client.post(
                url, {"initData": valid, "action": action, "client": self.b.pk}
            ).json()
        self.assertEqual(Visit.objects.get().client_id, 782)

    def test_simultaneous_moves(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import connections

        old = self.book()
        gate = Barrier(2)

        def move(i):
            try:
                gate.wait(timeout=5)
                return self.book(old=old, when=self.t + i * self.hour)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(move, [1, 2]))
        self.assertEqual(sum(bool(v) for v in result), 1)
        self.assertEqual(Visit.objects.filter(cancelled=False).count(), 1)
        self.assertEqual(Delivery.objects.filter(state="pending").count(), 1)

    def test_personal_conflict_before_existing_visit(self):
        self.book(master=2, when=self.t + self.hour)
        slots = available(
            self.t.date(), self.t.date() + timedelta(days=1), [self.item], self.a
        )
        self.assertIn(self.t, slots)
        self.assertNotIn(self.t + self.hour / 2, slots)
        self.assertIn(self.t + 2 * self.hour, slots)

    def test_moved_does_not_count_as_cancelled(self):
        self.login()
        old = self.book()
        self.book(master=2, old=old)
        report = self.client.get("/admin/report/", {"month": self.t.strftime("%Y-%m")})
        self.assertEqual(report.context["cancelled"], 0)
        self.assertEqual(report.context["summary"]["future"], 1)
        self.assertEqual(report.context["summary"]["income"], 0)

    def test_no_access_to_other_visits(self):
        v = self.book()
        for data in (
            f"ask:{v.pk}",
            f"check:{v.pk}",
            f"r:{v.pk}:book",
            f"cancel:{v.pk}",
        ):
            self.assertNotIn(v.title, respond(self.b, data)[0])
        v.refresh_from_db()
        self.assertFalse(v.cancelled)

    def test_manual_shift_preserved(self):
        day = self.t.date()
        form = ScheduleForm(
            {
                "month": day.strftime("%Y-%m"),
                "master": 1,
                "weekdays": [day.weekday()],
                "start": "07:00",
                "end": "08:00",
                "step": 20,
            }
        )
        self.assertTrue(form.is_valid())
        _, skipped = form.generate()
        self.assertIn(str(day.day), skipped)
        self.assertEqual(
            Shift.objects.get(master=self.one, start__date=day).start, self.t
        )


class MigrationHistory(TransactionTestCase):
    def test_existing_booking_is_kept(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        before = [("salon", "0001_initial")]
        executor = MigrationExecutor(connection)
        after = executor.loader.graph.leaf_nodes("salon")
        executor.migrate(before)
        try:
            models = executor.loader.project_state(before).apps
            customer = models.get_model("salon", "Client").objects.create(
                pk=345, name="Клиент"
            )
            item = models.get_model("salon", "Service").objects.create(
                name="Уход", minutes=30, price=600
            )
            start = timezone.now() + timedelta(days=2)
            end = start + timedelta(minutes=30)
            shift = models.get_model("salon", "Shift").objects.create(
                start=start, end=end
            )
            old = models.get_model("salon", "Visit").objects.create(
                client=customer,
                shift=shift,
                service=item,
                title=item.name,
                price=item.price,
                start=start,
                end=end,
            )
        finally:
            MigrationExecutor(connection).migrate(after)
        visit = Visit.objects.get(pk=old.pk)
        self.assertEqual(visit.master_id, visit.shift.master_id)
        self.assertEqual(visit.master.name, "Основной мастер")
        self.assertEqual((visit.price, visit.outcome), (600, "planned"))


class ProxySettings(TransactionTestCase):
    def test_https_mode(self):
        import runpy

        from django.conf import settings

        with patch.dict("os.environ", {"HTTPS": "1"}):
            conf = runpy.run_path(str(settings.BASE_DIR / "config" / "settings.py"))
        fields = (
            "SESSION_COOKIE_SECURE",
            "CSRF_COOKIE_SECURE",
            "SECURE_SSL_REDIRECT",
            "SECURE_HSTS_SECONDS",
            "SECURE_PROXY_SSL_HEADER",
        )
        self.assertTrue(all(conf[key] for key in fields))
        with override_settings(**{key: conf[key] for key in fields}):
            self.assertEqual(self.client.get("/app/").status_code, 301)
            response = self.client.get("/app/", HTTP_X_FORWARDED_PROTO="https")
            self.assertEqual(response.status_code, 200)
            self.assertIn("max-age=3600", response["Strict-Transport-Security"])


class AccountTests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("first", is_staff=True)
        self.other = get_user_model().objects.create_superuser("second")
        self.url = "/admin/profile/"
        self.fields = {
            "first_name": "Анна",
            "last_name": "Орлова",
            "email": "test@example.com",
            "username": "anna",
        }

    def test_self_service(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/admin/"), self.url)
        response = self.client.post(
            self.url,
            {
                **self.fields,
                "id": self.other.pk,
                "is_superuser": "1",
                "password": "ignore",
                "is_active": "0",
            },
            follow=True,
        )
        self.assertContains(response, "Изменения сохранены")
        password = self.owner.password
        self.owner.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.owner.password, password)
        self.assertEqual(self.owner.get_full_name(), "Анна Орлова")
        self.assertEqual(self.owner.email, self.fields["email"])
        self.assertEqual(self.owner.username, "anna")
        self.assertTrue(self.owner.is_active)
        self.assertFalse(self.owner.is_superuser)
        self.assertEqual(self.other.username, "second")

    def test_invalid_data(self):
        self.client.force_login(self.owner)
        for change in (
            {"email": "bad"},
            {"username": "second"},
            {"username": " "},
            {"username": "bad name"},
        ):
            result = self.client.post(self.url, {**self.fields, **change})
            self.assertTrue(result.context["form"].errors)
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.username, "first")
            self.assertEqual(self.owner.first_name, "")

    def test_midnight_and_labels(self):
        from datetime import UTC, datetime

        master, _ = Master.objects.get_or_create(pk=1, defaults={"name": "Мастер"})
        client = Client.objects.create(id=778, name="Тест")
        item = Service.objects.create(name="Уход", minutes=30, price=700)
        start = datetime(2033, 1, 31, 21, 0, tzinfo=UTC)
        self.assertEqual(
            timezone.localtime(start).strftime("%Y-%m-%d %H:%M"), "2033-02-01 00:00"
        )
        Shift.objects.create(start=start, end=start + timedelta(hours=1), master=master)
        for action in ("home", "d:20330201", f"s:{int(start.timestamp())}:{item.pk}"):
            text, keyboard = respond(client, action, items=[item])
            self.assertNotRegex(text.lower(), r"московск|местн|часовой пояс|utc|gmt")
            if action.startswith("d:"):
                self.assertIn("00:00", str(keyboard))
            if action.startswith("s:"):
                self.assertIn("01.02.2033 с 00:00 до 00:30", text)
