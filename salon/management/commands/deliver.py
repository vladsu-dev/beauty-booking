import asyncio
import os
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, transaction
from django.db.models import F
from django.utils import timezone
from telegram import Bot
from telegram.error import (
    BadRequest,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)

from salon.models import Delivery
from salon.safe_logging import telegram_process


def message_for(job, now):
    """Собирает сообщение только для актуальной заявки или возвращает None."""
    if job.kind == "promo":
        from salon.privacy import current

        _, digest, ready = current()
        client = job.client
        if (
            settings.PROMOTIONS_ENABLED
            and ready
            and client.subscribed
            and client.ads_at
            and client.accepted_at
            and client.edition_id == digest
            and job.campaign
            and not job.campaign.cancelled_at
        ):
            return job.campaign.text + "\n\nОтписаться от акций — /stop"
    elif job.kind == "cancel":
        if job.visit and job.visit.start > now:
            return (
                f"Салон отменил вашу запись.\n{job.visit}\nВыбрать другое время — /book"
            )
    elif job.kind == "reminder":
        if job.visit and not job.visit.cancelled and job.visit.start > now:
            return f"Напоминаем о записи\n{job.visit}\nУправление записью — /mine"
    return None


@transaction.atomic
def claim():
    now = timezone.now()
    job = (
        Delivery.objects.select_for_update(skip_locked=True, of=("self",))
        .select_related("client", "campaign", "visit")
        .filter(state="pending", due__lte=now)
        .order_by("due", "pk")
        .first()
    )
    if not job:
        return None
    text = message_for(job, now)
    if not text or job.attempts >= 5:
        job.state = "skipped" if not text else "failed"
        job.save()
        return False
    job.attempts += 1
    job.due = now + timedelta(minutes=3)
    job.save()
    return job, text


@transaction.atomic
def before_send(job, text):
    """Последняя проверка после захвата заявки и до сетевого запроса."""
    current = (
        Delivery.objects.select_for_update(of=("self",))
        .select_related("client", "campaign", "visit")
        .filter(pk=job.pk, state="pending", attempts=job.attempts)
        .first()
    )
    if current is None:
        return False
    if message_for(current, timezone.now()) != text:
        current.state = "skipped"
        current.save(update_fields=["state"])
        return False
    return True


def finish(job, state, delay=0, *, restore_attempt=False):
    queryset = Delivery.objects.filter(
        pk=job.pk, state="pending", attempts=job.attempts
    )
    changes = {
        "state": state,
        "due": timezone.now() + timedelta(seconds=delay),
    }
    if restore_attempt:
        changes["attempts"] = F("attempts") - 1
    queryset.update(**changes)


async def send(bot, job, text):
    if not await sync_to_async(before_send)(job, text):
        return 0.05
    delay = 0
    pause = 0.1
    state = "sent"
    try:
        await bot.send_message(chat_id=job.client_id, text=text)
    except RetryAfter as exc:
        wait = exc.retry_after
        delay = int(wait.total_seconds() if isinstance(wait, timedelta) else wait) + 1
        pause = delay
        state = "pending"
        await sync_to_async(finish)(job, state, delay, restore_attempt=True)
        return pause
    except InvalidToken:
        # Ошибка общая для всей очереди. Не расходуем попытки остальных клиентов
        await sync_to_async(finish)(job, "pending", restore_attempt=True)
        raise
    except (Forbidden, BadRequest):
        state = "failed"
    except TelegramError:
        state = "failed" if job.attempts >= 5 else "pending"
        delay = 2**job.attempts
    await sync_to_async(finish)(job, state, delay)
    return pause


def worker_delay(pair, send_pause=0):
    if pair:
        return max(send_pause, 0.1)
    return 2 if pair is None else 0.05


async def run():
    async with Bot(os.environ["BOT_TOKEN"]) as bot:
        while True:
            await sync_to_async(close_old_connections)()
            pair = await sync_to_async(claim)()
            if pair:
                await asyncio.sleep(worker_delay(pair, await send(bot, *pair)))
            else:
                await asyncio.sleep(worker_delay(pair))


class Command(BaseCommand):
    def handle(self, *args, **kwargs):
        if not os.getenv("BOT_TOKEN"):
            raise CommandError("Заполните BOT_TOKEN")
        with telegram_process():
            asyncio.run(run())
