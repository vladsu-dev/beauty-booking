"""Безопасная граница для отдельных процессов бота и очереди Telegram"""

import logging
from contextlib import contextmanager

from django.core.management.base import CommandError
from telegram.error import InvalidToken


@contextmanager
def telegram_process():
    """Убираем содержимое запросов и исключений до передачи записей обработчикам"""
    original = logging.getLogRecordFactory()

    def safe_record(*args, **kwargs):
        record = original(*args, **kwargs)
        if record.name.partition(".")[0] in {
            "telegram",
            "httpx",
            "httpcore",
            "asyncio",
        }:
            # PTB пишет InvalidToken вместе с самим токеном до выхода из run_polling
            kind = (
                record.exc_info[0].__name__
                if record.exc_info and record.exc_info[0]
                else record.levelname
            )
            record.msg = "Событие транспорта Telegram (%s)"
            record.args = (kind,)
            record.exc_info = record.exc_text = record.stack_info = None
        return record

    logging.setLogRecordFactory(safe_record)
    try:
        yield
    except InvalidToken:
        raise CommandError("Telegram отклонил токен. Проверьте BOT_TOKEN.") from None
    except Exception as error:
        # Не передаём в консоль текст исключения, исходный URL или данные клиента
        raise CommandError(
            f"Процесс Telegram остановлен ({type(error).__name__})."
        ) from None
    finally:
        logging.setLogRecordFactory(original)
