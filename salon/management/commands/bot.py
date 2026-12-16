import logging
import os

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from telegram import BotCommand
from telegram.error import BadRequest
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from salon.menu import handle
from salon.safe_logging import telegram_process


async def setup(app):
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Главное меню"),
            BotCommand("book", "Записаться"),
            BotCommand("mine", "Мои записи"),
            *(
                [
                    BotCommand("offers", "Акции и события"),
                    BotCommand("stop", "Отписаться от акций"),
                ]
                if settings.PROMOTIONS_ENABLED
                else []
            ),
            BotCommand("privacy", "Обработка данных"),
        ]
    )


async def receive(update, context):
    if not update.effective_chat or update.effective_chat.type != "private":
        return
    q = update.callback_query
    if q:
        try:
            await q.answer()
        except BadRequest:
            pass
        data = q.data
        if not data or data == "noop":
            return
    else:
        data = {
            "/start": "home",
            "/privacy": "legal",
            "/start book": "book",
            "/book": "book",
            "/mine": "mine",
            "/offers": "prefs",
            "/stop": "off",
        }.get(update.message.text, "home")
    await sync_to_async(close_old_connections)()
    text, keyboard = await sync_to_async(handle)(update.effective_user, data)
    if q:
        try:
            await q.edit_message_text(text, reply_markup=keyboard)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await update.effective_message.reply_text(text, reply_markup=keyboard)


async def failure(update, context):
    logging.getLogger(__name__).error(
        "Ошибка обработки Telegram: %s", type(context.error).__name__
    )
    if update and update.effective_chat and update.effective_chat.type == "private":
        await update.effective_message.reply_text(
            "Не удалось обновить меню. Проверьте записи через /mine."
        )


class Command(BaseCommand):
    def handle(self, *args, **kwargs):
        if not os.getenv("BOT_TOKEN"):
            raise CommandError("Заполните BOT_TOKEN")
        with telegram_process():
            app = (
                Application.builder()
                .token(os.environ["BOT_TOKEN"])
                .post_init(setup)
                .build()
            )
            app.add_handler(
                MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, receive)
            )
            app.add_handler(CallbackQueryHandler(receive))
            app.add_error_handler(failure)
            app.run_polling(allowed_updates=["message", "callback_query"])
