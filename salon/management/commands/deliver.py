import asyncio
import os
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, transaction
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


@transaction.atomic
def claim():
    now = timezone.now()
    job = (
        Delivery.objects.select_for_update(skip_locked=True)
        .filter(state="pending", due__lte=now)
        .order_by("due", "pk")
        .first()
    )
    if not job:
        return None
    text = None
    if job.kind == "promo":
        from salon.privacy import current

        _, digest, ready = current()
        if (
            settings.PROMOTIONS_ENABLED
            and ready
            and job.client.subscribed
            and job.client.ads_at
            and job.client.edition_id == digest
            and job.client.accepted_at
        ):
            text = job.campaign.text + "\n\nОтписаться от акций — /stop"
    elif job.kind == "cancel":
        text = f"Салон отменил вашу запись.\n{job.visit}\nВыбрать другое время — /book"
    elif not job.visit.cancelled and job.visit.start > now:
        text = f"Напоминаем о записи\n{job.visit}\nУправление записью — /mine"
    if not text or job.attempts >= 5:
        job.state = "skipped" if not text else "failed"
        job.save()
        return False
    job.attempts += 1
    job.due = now + timedelta(minutes=3)
    job.save()
    return job, text


def finish(job, state, delay=0):
    Delivery.objects.filter(pk=job.pk, state="pending", attempts=job.attempts).update(
        state=state, due=timezone.now() + timedelta(seconds=delay)
    )


async def send(bot, job, text):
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
    except InvalidToken:
        # Ошибка общая для всей очереди. Не расходуем попытки остальных клиентов
        raise
    except (Forbidden, BadRequest):
        state = "failed"
    except TelegramError:
        state = "failed" if job.attempts >= 5 else "pending"
        delay = 2**job.attempts
    await sync_to_async(finish)(job, state, delay)
    return pause


async def run():
    async with Bot(os.environ["BOT_TOKEN"]) as bot:
        while True:
            await sync_to_async(close_old_connections)()
            pair = await sync_to_async(claim)()
            if pair:
                await asyncio.sleep(await send(bot, *pair))
            elif pair is None:
                await asyncio.sleep(2)


class Command(BaseCommand):
    def handle(self, *args, **kwargs):
        if not os.getenv("BOT_TOKEN"):
            raise CommandError("Заполните BOT_TOKEN")
        with telegram_process():
            asyncio.run(run())
