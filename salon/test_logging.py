import logging
import os
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.core.management.base import CommandError
from django.test import SimpleTestCase
from telegram.error import InvalidToken, NetworkError

from salon.management.commands import bot, deliver
from salon.safe_logging import telegram_process

TOKEN = "12345:local-test-key"
PRIVATE_TEXT = "Закрытая информация о записи"


@patch.dict(os.environ, {"BOT_TOKEN": TOKEN})
class LoggingTests(SimpleTestCase):
    def assert_private(self, output):
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(PRIVATE_TEXT, output)

    def test_library_records_and_exception_are_sanitized(self):
        original = logging.getLogRecordFactory()
        with self.assertLogs(level="DEBUG") as captured, telegram_process():
            logging.getLogger("httpx").info("POST /bot%s/sendMessage", TOKEN)
            logging.getLogger("httpcore.http11").debug(PRIVATE_TEXT)
            logging.getLogger("telegram.ext.Application").warning(
                "Update %s", PRIVATE_TEXT
            )
            try:
                raise InvalidToken(TOKEN)
            except InvalidToken:
                logging.getLogger("telegram.ext").exception(
                    "invalid %s", TOKEN, stack_info=True
                )
                logging.getLogger("asyncio").exception(PRIVATE_TEXT)
        self.assertIs(logging.getLogRecordFactory(), original)
        self.assertGreaterEqual(len(captured.output), 5)
        self.assert_private("\n".join(captured.output))
        for record in captured.records:
            self.assertIsNone(record.exc_info)
            self.assertIsNone(record.stack_info)

    def test_both_commands_handle_invalid_tokens(self):
        def reject(*args, **kwargs):
            try:
                raise InvalidToken(TOKEN)
            except InvalidToken:
                logging.getLogger("telegram.ext").exception(PRIVATE_TEXT)
                raise

        for command, target in [
            (bot.Command(), "salon.management.commands.bot.Application.builder"),
            (deliver.Command(), "salon.management.commands.deliver.Bot"),
        ]:
            with (
                self.subTest(target=target),
                patch(target, side_effect=reject),
                self.assertLogs("telegram.ext") as captured,
            ):
                with self.assertRaisesRegex(CommandError, "BOT_TOKEN") as caught:
                    command.handle()
                self.assert_private("\n".join(captured.output))
                self.assert_private(
                    "".join(traceback.format_exception(caught.exception))
                )
                self.assertTrue(caught.exception.__suppress_context__)

    def test_worker_stops_on_invalid_token(self):
        sender = AsyncMock()
        sender.send_message.side_effect = InvalidToken(TOKEN)
        with (
            patch.object(deliver, "before_send", return_value=True),
            patch.object(deliver, "finish"),
            self.assertRaises(InvalidToken),
        ):
            async_to_sync(deliver.send)(
                sender, SimpleNamespace(pk=1, client_id=1, attempts=1), PRIVATE_TEXT
            )

    def test_network_failure_does_not_disclose_the_url(self):
        with patch.object(
            deliver, "Bot", side_effect=NetworkError(f"/bot{TOKEN} {PRIVATE_TEXT}")
        ):
            with self.assertRaisesRegex(CommandError, "NetworkError") as caught:
                deliver.Command().handle()
        self.assert_private(str(caught.exception))

    def test_privacy_and_entry_commands(self):
        update = AsyncMock()
        update.callback_query = None
        update.effective_chat.type = "private"
        with patch.object(bot, "handle", return_value=("ok", None)) as dispatch:
            for cmd, expected in [
                ("/privacy", "legal"),
                ("/start", "home"),
                ("/book", "book"),
                ("/start book", "book"),
            ]:
                update.message.text = cmd
                async_to_sync(bot.receive)(update, None)
                dispatch.assert_called_with(update.effective_user, expected)
