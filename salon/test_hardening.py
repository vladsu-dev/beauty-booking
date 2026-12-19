import hashlib
import hmac
import json
import os
import time
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import (
    RequestFactory,
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
)
from django.utils import timezone
from redis.exceptions import RedisError
from telegram.error import InvalidToken

from .access import LoginForm
from .booking import available, cancel, launch, reserve, signature, withdraw
from .management.commands.deliver import claim, send, worker_delay
from .models import Campaign, Client, Delivery, Master, Service, Shift, Visit
from .test_helpers import accept_fixture


@override_settings(PROMOTIONS_ENABLED=True)
class QueueHardeningTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(patch("salon.booking.KEY", "beauty:hardening"))
        master = Master.objects.get_or_create(pk=1, defaults={"name": "Мастер"})[0]
        self.client = Client.objects.create(pk=101, name="Тест")
        self.service = Service.objects.create(name="Уход", price=900, minutes=60)
        self.start = (timezone.localtime() + timedelta(days=3)).replace(
            hour=10, minute=0, second=0, microsecond=0
        )
        self.shift = Shift.objects.create(
            master=master, start=self.start, end=self.start + timedelta(hours=4)
        )

    def book(self):
        return reserve(
            self.client,
            self.start,
            self.service.pk,
            signature(self.client, self.start, self.service),
        )

    def promo(self):
        accept_fixture(self.client, ads=True)
        campaign = Campaign.objects.create(text="Скидка")
        self.assertEqual(launch(campaign.pk), 1)
        return campaign

    def test_cancel_between_claim_and_send_is_not_delivered(self):
        visit = self.book()
        Delivery.objects.update(due=timezone.now())
        job, text = claim()
        self.assertTrue(cancel(visit.pk))
        bot = AsyncMock()
        async_to_sync(send)(bot, job, text)
        bot.send_message.assert_not_awaited()
        self.assertEqual(Delivery.objects.get(pk=job.pk).state, "skipped")

    def test_withdrawn_campaign_is_not_delivered_and_cannot_be_relaunched(self):
        campaign = self.promo()
        Delivery.objects.update(due=timezone.now())
        job, text = claim()
        self.assertEqual(withdraw(campaign.pk), 1)
        bot = AsyncMock()
        async_to_sync(send)(bot, job, text)
        bot.send_message.assert_not_awaited()
        job.refresh_from_db()
        self.assertEqual(job.state, "skipped")
        campaign.refresh_from_db()
        self.assertIsNotNone(campaign.cancelled_at)
        self.assertEqual(launch(campaign.pk), 0)
        self.assertEqual(withdraw(campaign.pk), 0)

    def test_invalid_token_does_not_consume_attempt(self):
        self.promo()
        Delivery.objects.update(due=timezone.now())
        job, text = claim()
        bot = AsyncMock()
        bot.send_message.side_effect = InvalidToken("test")
        with self.assertRaises(InvalidToken):
            async_to_sync(send)(bot, job, text)
        job.refresh_from_db()
        self.assertEqual((job.state, job.attempts), ("pending", 0))

    def test_old_reminder_is_skipped_after_delay(self):
        visit = self.book()
        Delivery.objects.update(due=timezone.now())
        Visit.objects.filter(pk=visit.pk).update(
            start=timezone.now() - timedelta(minutes=2),
            end=timezone.now() - timedelta(minutes=1),
        )
        self.assertIs(claim(), False)
        self.assertEqual(Delivery.objects.get().state, "skipped")

    def test_worker_pauses_after_a_skipped_job(self):
        self.assertEqual(worker_delay(False), 0.05)
        self.assertEqual(worker_delay(None), 2)


class ThrottleTests(SimpleTestCase):
    def test_fallback_still_applies_limit_during_redis_failure(self):
        from . import throttle

        with (
            patch("salon.throttle.time.time", return_value=600),
            patch("salon.throttle.cache") as broken,
        ):
            broken.add.side_effect = RedisError("offline")
            throttle.fallback.clear()
            self.assertIsNone(throttle.consume("hardening-fallback", 1, 60))
            self.assertGreater(throttle.consume("hardening-fallback", 1, 60), 0)
            throttle.fallback.clear()


class LoginBucketTests(SimpleTestCase):
    def keys(self, username, address):
        request = RequestFactory().post("/admin/login/", REMOTE_ADDR=address)
        form = LoginForm(request=request, data={"username": username})
        return dict(form.keys(username))

    def test_other_address_does_not_lock_an_account(self):
        first = self.keys("owner", "192.0.2.1")
        second = self.keys("owner", "192.0.2.2")
        self.assertTrue(set(first).isdisjoint(second))
        self.assertEqual(sorted(first.values()), [8, 30])

    def test_address_bucket_is_shared_by_different_usernames(self):
        first = self.keys("owner", "192.0.2.1")
        second = self.keys("operator", "192.0.2.1")
        self.assertTrue(set(first).intersection(second))


class ProxyAddressTests(SimpleTestCase):
    def address(self, forwarded, hops):
        request = RequestFactory().get(
            "/",
            REMOTE_ADDR="10.0.0.5",
            HTTP_X_FORWARDED_FOR=forwarded,
        )
        with override_settings(TRUSTED_PROXY_HOPS=hops):
            from .throttle import client_address

            return client_address(request)

    def test_header_is_ignored_without_trusted_proxy(self):
        self.assertEqual(self.address("198.51.100.7", 0), "10.0.0.5")

    def test_trusted_proxy_appends_real_address_to_the_right(self):
        self.assertEqual(self.address("203.0.113.9, 198.51.100.7", 1), "198.51.100.7")
        self.assertEqual(self.address("203.0.113.9, 198.51.100.7", 2), "203.0.113.9")

    def test_malformed_or_short_chain_falls_back_to_peer(self):
        self.assertEqual(self.address("not-an-address", 1), "10.0.0.5")
        self.assertEqual(self.address("", 2), "10.0.0.5")


@patch.dict(os.environ, {"BOT_TOKEN": "test-only"})
@override_settings(MINI_RATE_LIMIT=1, MINI_IP_RATE_LIMIT=100, MINI_RATE_WINDOW=60)
class MiniRateLimitTests(TransactionTestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def signed(self, uid):
        pairs = {
            "auth_date": str(int(time.time())),
            "user": json.dumps({"id": uid, "first_name": "Тест"}),
            "query_id": "rate-limit",
        }
        key = hmac.new(b"WebAppData", b"test-only", hashlib.sha256).digest()
        body = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
        pairs["hash"] = hmac.new(key, body.encode(), hashlib.sha256).hexdigest()
        return urlencode(pairs)

    def test_user_limit_returns_retry_after(self):
        response = self.client.post("/app/api/", {"initData": self.signed(901)})
        self.assertEqual(response.status_code, 200)
        response = self.client.post("/app/api/", {"initData": self.signed(901)})
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response.headers["Retry-After"]), 0)
        other = self.client.post(
            "/app/api/", {"initData": self.signed(902)}, REMOTE_ADDR="192.0.2.2"
        )
        self.assertEqual(other.status_code, 200)

    @override_settings(MINI_RATE_LIMIT=100, MINI_IP_RATE_LIMIT=1)
    def test_address_limit_applies_before_signature_check(self):
        response = self.client.post("/app/api/", {"initData": "invalid"})
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/app/api/", {"initData": self.signed(903)})
        self.assertEqual(response.status_code, 429)


class SpringClockTests(TransactionTestCase):
    def test_nonexistent_local_slots_are_not_offered(self):
        year = timezone.localdate().year + 2
        transition = max(
            date(year, 3, day)
            for day in range(22, 32)
            if date(year, 3, day).weekday() == 6
        )
        zone = ZoneInfo("Europe/Berlin")
        master = Master.objects.create(name="Мастер")
        shift = Shift.objects.create(
            master=master,
            start=timezone.make_aware(
                datetime.combine(transition, datetime.min.time()).replace(hour=1), zone
            ),
            end=timezone.make_aware(
                datetime.combine(transition, datetime.min.time()).replace(hour=4), zone
            ),
            step=30,
        )
        service = Service.objects.create(name="Уход", price=100, minutes=30)
        slots = available(transition, transition + timedelta(days=1), [service])
        hours = {slot.astimezone(UTC).astimezone(zone).hour for slot in slots}
        self.assertEqual(hours, {1, 3})
        self.assertEqual(shift.start.astimezone(UTC).hour, 0)
