"""Доступ к записи после принятия конкретной редакции документов"""

import hashlib
import json
import time
from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from telegram import InlineKeyboardMarkup

from .documents import documents
from .models import Acceptance, Client, Delivery, Edition, LegalSettings

TITLES = {
    "terms": "Пользовательское соглашение",
    "privacy": "Политика обработки данных",
    "consent": "Согласие на обработку данных",
    "ads": "Согласие на рекламу",
}


def current(demo=False):
    config = LegalSettings.objects.first() or LegalSettings()
    info = config.info()
    texts = documents(
        {
            name: value or f"[{config._meta.get_field(name).verbose_name}]"
            for name, value in info.items()
        }
    )
    digest = hashlib.sha256(
        json.dumps(texts, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    ready = (
        config.published
        and all(info.values())
        and all(len(t) <= 3900 for t in texts.values())
    )
    return texts, digest, bool(ready or demo)


def signed(kind, uid, digest, stamp=None, origin="bot", extra=""):
    stamp = stamp or int(time.time())
    value = f"{kind}/{uid}/{digest}/{stamp}/{origin}/{extra}"
    proof = salted_hmac("salon.privacy", value, algorithm="sha256").hexdigest()[:24]
    return f"{kind}:{stamp}:{proof}"


def verify(action, uid, digest, origin, extra=""):
    try:
        kind, number, _ = action.split(":")
        stamp = int(number)
        if 0 <= time.time() - stamp <= 1800 and constant_time_compare(
            action, signed(kind, uid, digest, stamp, origin, extra)
        ):
            return stamp
    except (ValueError, TypeError):
        pass
    return None


def record(client, event, origin, at=None):
    if client.edition_id:
        Acceptance.objects.create(
            client=client,
            edition_id=client.edition_id,
            event=event,
            origin=origin,
            at=at or timezone.now(),
        )


def unsubscribe(client, origin):
    if client and client.subscribed:
        client.subscribed = False
        client.stopped_at = timezone.now()
        client.save(update_fields=["subscribed", "stopped_at"])
        record(client, "off", origin, client.stopped_at)
        Delivery.objects.filter(client=client, kind="promo", state="pending").update(
            state="skipped"
        )


@transaction.atomic
def interact(uid, defaults, action, origin, *, demo=None, items=None):
    from .menu import button, respond

    texts, digest, ready = current(demo=demo is not None)
    if not isinstance(action, str) or len(action) > 64:
        action = "home"
    kind = action.split(":")[0]
    client = demo or Client.objects.select_for_update().filter(pk=uid).first()
    accepted = bool(
        ready and client and client.accepted_at and client.edition_id == digest
    )

    def screen(text, *buttons):
        return (
            text,
            InlineKeyboardMarkup([[button(label, key)] for label, key in buttons]),
        ), not accepted

    back = ("К документам", "legal")
    if action == "off":
        unsubscribe(client, origin)
        return screen(
            "Подписка на акции отключена.", ("В меню", "home") if accepted else back
        )
    if not ready:
        return screen(
            "Запись пока закрыта. Попробуйте позже.", ("Проверить снова", "book")
        )
    if action == "decline":
        return screen(
            "Вы не приняли условия. Запись недоступна.",
            ("Вернуться к условиям", "legal"),
        )
    if (
        not settings.PROMOTIONS_ENABLED
        and kind in ("ads", "subscribe", "on", "prefs")
        and demo is None
    ):
        return screen("Рассылки отключены.", ("В меню", "home"))
    if action in texts:
        options = [back]
        if action == "terms" and not accepted:
            options = [
                ("Принимаю соглашение", signed("agree", uid, digest, origin=origin)),
                ("Не принимаю", "decline"),
            ]
        if action == "ads" and accepted and not client.subscribed:
            options.insert(
                0,
                (
                    "Согласен получать рекламу",
                    signed(
                        "subscribe", uid, digest, origin=origin, extra=client.stopped_at
                    ),
                ),
            )
        return screen(texts[action], *options)
    if not accepted and kind in ("agree", "read", "allow"):
        stamp = verify(action, uid, digest, origin)
        if stamp and kind == "agree":
            return screen(
                texts["privacy"],
                ("Продолжить", signed("read", uid, digest, origin=origin)),
                back,
            )
        if stamp and kind == "read":
            return screen(
                texts["consent"],
                (
                    "Даю согласие на обработку данных",
                    signed("allow", uid, digest, stamp, origin),
                ),
                ("Не даю согласия", "decline"),
            )
        if stamp and kind == "allow":
            edition, _ = Edition.objects.get_or_create(
                digest=digest, defaults={"texts": texts}
            )
            if client is None:
                client, _ = Client.objects.select_for_update().get_or_create(
                    pk=uid, defaults=defaults
                )
            if client.edition_id != digest or not client.accepted_at:
                unsubscribe(client, origin)
                client.edition = edition
                client.accepted_at = timezone.now()
                client.name = defaults["name"]
                client.username = defaults["username"]
                client.save()
                record(client, "terms", origin, datetime.fromtimestamp(stamp, UTC))
                record(client, "consent", origin, client.accepted_at)
            accepted = True
            action = "book"
    if not accepted or action == "legal":
        links = [
            (label, key)
            for key, label in TITLES.items()
            if key != "ads" or settings.PROMOTIONS_ENABLED or demo is not None
        ]
        if accepted:
            return screen("Документы", *links, ("В меню", "home"))
        return screen(
            "Запись в студию\nОткройте соглашение, чтобы продолжить. Согласие на обработку данных вы сможете дать отдельно.",
            *links[:2],
            ("Не принимаю", "decline"),
        )
    if kind == "subscribe":
        if not client.subscribed and verify(
            action, uid, digest, origin, client.stopped_at
        ):
            client.subscribed = True
            client.ads_at = timezone.now()
            client.save(update_fields=["subscribed", "ads_at"])
            record(client, "ads", origin, client.ads_at)
        action = "prefs"
    if action in ("prefs", "on") and not client.subscribed:
        return screen(
            "Акции и события\nХотите получать новости студии?",
            ("Условия подписки", "ads"),
            ("В меню", "home"),
        )
    if action == "on":
        action = "prefs"
    if client.name != defaults["name"] or client.username != defaults["username"]:
        Client.objects.filter(pk=uid).update(**defaults)
    return respond(client, action, items=items), False


def restore_demo(client, accepted):
    texts, digest, _ = current(demo=True)
    if digest == accepted:
        client.edition, _ = Edition.objects.get_or_create(
            digest=digest, defaults={"texts": texts}
        )
        client.accepted_at = timezone.now()
        client.save()
