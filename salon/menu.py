import calendar
import re
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.utils import timezone
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .booking import available, cancel, catalog, reserve, signature, terms
from .models import Client, Delivery, Shift, Visit

MONTHS = [
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
]


def button(text, action):
    return InlineKeyboardButton(text, callback_data=action)


HOME = [button("В меню", "home")]
BOOK = [button("Выбрать дату", "book")]


def page(text, rows):
    return text, InlineKeyboardMarkup(rows + [HOME])


def clock_label():
    return (
        "Время московское"
        if settings.TIME_ZONE == "Europe/Moscow"
        else f"Часовой пояс — {settings.TIME_ZONE}"
    )


def calendar_page(first, items, client, old):
    last = (first + timedelta(days=32)).replace(day=1)
    days = {t.day for t in available(first, last, items, client, old)}
    rows = [[button(x, "noop") for x in ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]]]
    for week in calendar.monthcalendar(first.year, first.month):
        rows.append(
            [
                button(str(d), f"d:{first:%Y%m}{d:02}")
                if d in days
                else button("·" if d else "–", "noop")
                for d in week
            ]
        )
    now = timezone.now()
    shifts = Shift.objects.filter(master__active=True, end__gt=now)
    prev = shifts.filter(start__date__lt=first).last()
    nxt = shifts.filter(start__date__gte=last).first()
    nav = []
    for shift, arrow in [(prev, "‹"), (nxt, "›")]:
        if shift:
            t = timezone.localtime(shift.start)
            nav.append(button(f"{arrow} {MONTHS[t.month - 1]}", f"m:{t:%Y%m}"))
    if nav:
        rows.append(nav)
    hint = (
        "Доступные дни отмечены числами."
        if days
        else "В этом месяце свободного времени нет."
    )
    return page(
        f"Выберите дату\n\n{MONTHS[first.month - 1]} {first.year}\n{hint}", rows
    )


def listing(text, buttons, offset, action, back, width=1):
    size = 12 * width
    visible = buttons[offset : offset + size]
    rows = [visible[i : i + width] for i in range(0, len(visible), width)]
    nav = []
    if offset:
        nav.append(button("‹ Назад", f"{action}:{offset - size}"))
    if len(buttons) > offset + size:
        nav.append(button("Далее ›", f"{action}:{offset + size}"))
    if nav:
        rows.append(nav)
    return page(text, rows + [back])


def route(client, data, *, items=None):
    if not data.startswith("r:"):
        return screen(client, data, items=items)
    _, key, step = data.split(":", 2)
    old = Visit.objects.filter(
        pk=int(key), client=client, cancelled=False, start__gt=timezone.now()
    ).first()
    if not old or step.split(":")[0] not in {
        "book",
        "m",
        "d",
        "t",
        "s",
        "pick",
        "confirm",
    }:
        return page("Запись недоступна для переноса.", [[button("Мои записи", "mine")]])
    text, keyboard = screen(client, step, items=items, old=old)
    if step.startswith("confirm:"):
        return text, keyboard
    rows = []
    for row in keyboard.inline_keyboard:
        rows.append(
            [
                b
                if b.callback_data in ("home", "noop", "mine")
                else button(b.text, f"r:{key}:{b.callback_data}")
                for b in row
            ]
        )
    return f"Перенос · {old.title}\n{text}", InlineKeyboardMarkup(rows)


def screen(client, data, *, items=None, old=None):
    if data == "home":
        return (
            f"Запись на процедуры\n\n{settings.SALON_INFO}\n\n{clock_label()}",
            InlineKeyboardMarkup(
                [
                    BOOK,
                    [button("Мои записи", "mine")],
                    [button("Акции и события", "prefs")],
                ]
            ),
        )
    if data in ("on", "off", "prefs"):
        if data != "prefs":
            client.subscribed = data == "on"
            client.save(update_fields=["subscribed"])
            if data == "off":
                Delivery.objects.filter(
                    client=client, kind="promo", state="pending"
                ).update(state="skipped")
        if client.subscribed:
            return page(
                "Вы получаете новости о скидках и событиях.",
                [[button("Отписаться", "off")]],
            )
        return page(
            "Хотите получать сообщения о скидках и событиях салона? Отписаться можно в этом меню.",
            [[button("Подписаться", "on")]],
        )
    op, *args = data.split(":")
    if op in ("mine", "ask", "cancel", "check"):
        visits = Visit.objects.select_related("master").filter(
            client=client, cancelled=False, start__gt=timezone.now()
        )
        if op == "cancel":
            ok = cancel(int(args[0]), client)
            return page(
                "Запись отменена." if ok else "Эта запись уже недоступна.",
                [[button("Мои записи", "mine")], BOOK],
            )
        if op == "check":
            v = visits.filter(pk=int(args[0])).first()
            if v:
                return page(
                    f"Отменить запись?\n{v}",
                    [
                        [button("Да, отменить", f"cancel:{v.pk}")],
                        [button("Оставить запись", "mine")],
                    ],
                )
        if op == "ask":
            v = visits.filter(pk=int(args[0])).first()
            if v:
                return page(
                    f"Ваша запись\n{v}",
                    [
                        [button("Перенести запись", f"r:{v.pk}:book")],
                        [button("Отменить запись", f"check:{v.pk}")],
                        [button("Оставить запись", "mine")],
                    ],
                )
        offset = int(args[0]) if args and op == "mine" else 0
        buttons = [button(str(v), f"ask:{v.pk}") for v in visits]
        return listing(
            "Мои записи\nВыберите запись для переноса или отмены."
            if buttons
            else "Мои записи\nУ вас нет предстоящих записей.",
            buttons,
            offset,
            "mine",
            BOOK,
        )
    if op == "confirm":
        start = datetime.fromtimestamp(int(args[0]), UTC)
        visit = reserve(
            client, start, int(args[1]), args[3], int(args[2]), old.pk if old else None
        )
        if visit:
            return page(
                ("Запись перенесена." if old else "Вы записаны.")
                + f"\n{visit}\n{settings.SALON_INFO}",
                [[button("Мои записи", "mine")]],
            )
        if old:
            return page(
                "Не удалось перенести запись. Проверьте прежнее время в разделе «Мои записи».",
                [[button("Мои записи", "mine")]],
            )
        return page(
            "Время занято или условия изменились. Выберите время заново.", [BOOK]
        )
    if items is None:
        items = catalog()
    if old:
        items = [terms(s, old) for s in items if s.pk == old.service_id]
    if op == "book":
        shift = Shift.objects.filter(
            master__active=True, end__gt=timezone.now()
        ).first()
        if not shift or not items:
            return page("Пока нет доступных дат. Загляните позже.", [])
        return calendar_page(
            timezone.localtime(shift.start).date().replace(day=1), items, client, old
        )
    if op == "m":
        return calendar_page(
            datetime.strptime(args[0], "%Y%m").date(), items, client, old
        )
    if op == "d":
        day = datetime.strptime(args[0], "%Y%m%d").date()
        buttons = [
            button(f"{t:%H:%M}", f"t:{int(t.timestamp())}")
            for t in available(day, day + timedelta(days=1), items, client, old)
        ]
        hint = "Выберите время" if buttons else "Всё время занято"
        return listing(
            f"Время записи\n\n{day:%d.%m.%Y}\n{hint}. {clock_label()}.",
            buttons,
            int(args[1]) if len(args) > 1 else 0,
            f"d:{args[0]}",
            [button("К календарю", f"m:{day:%Y%m}")],
            3,
        )
    if op in ("t", "s", "pick"):
        start = timezone.localtime(datetime.fromtimestamp(int(args[0]), UTC))
        day = start.date()
        options = available(day, day + timedelta(days=1), items, client, old).get(
            start, {}
        )
        fits = [s for s in items if s.pk in options]
        back = [button("Другое время", f"d:{day:%Y%m%d}")]
        if op == "t" and fits:
            buttons = [
                button(
                    f"{s.name} · {s.minutes} мин · {s.price} ₽", f"s:{args[0]}:{s.pk}"
                )
                for s in fits
            ]
            return listing(
                f"Новое время\n\n{start:%d.%m в %H:%M}\nСохраним прежнюю цену и длительность."
                if old
                else f"Услуга\n\n{start:%d.%m в %H:%M}\nВыберите процедуру",
                buttons,
                int(args[1]) if len(args) > 1 else 0,
                f"t:{args[0]}",
                back,
            )
        if op in ("s", "pick"):
            for s in fits:
                if s.pk == int(args[1]):
                    end = start + timedelta(minutes=s.minutes)
                    masters = options[s.pk]
                    if op == "s" and len(masters) > 1:
                        choices = [
                            button(m.name, f"pick:{args[0]}:{s.pk}:{m.pk}")
                            for m in masters
                        ]
                        return listing(
                            f"Выберите мастера\n\n{s.name} · {start:%d.%m в %H:%M}",
                            choices,
                            int(args[2]) if len(args) > 2 else 0,
                            f"s:{args[0]}:{s.pk}",
                            back,
                        )
                    master = (
                        masters[0]
                        if op == "s"
                        else next((m for m in masters if m.pk == int(args[2])), None)
                    )
                    if master is None:
                        return page("Мастер уже занят.", [back])
                    token = signature(client, start, s, master.pk, old)
                    return page(
                        f"Проверьте запись\n\n{s.name}\nМастер — {master.name}\n{start:%d.%m.%Y с %H:%M} до {end:%H:%M}\n{s.minutes} мин  ·  {s.price} ₽\n{clock_label()}\n\n{settings.SALON_INFO}",
                        [
                            [
                                button(
                                    "Подтвердить перенос" if old else "Подтвердить",
                                    f"confirm:{args[0]}:{s.pk}:{master.pk}:{token}",
                                )
                            ],
                            *(
                                [[button("Другой мастер", f"s:{args[0]}:{s.pk}")]]
                                if len(masters) > 1
                                else []
                            ),
                            *(
                                []
                                if old
                                else [[button("Другая услуга", f"t:{args[0]}")]]
                            ),
                            back,
                        ],
                    )
        return page("Это время или услуга уже недоступны.", [back])
    return route(client, "home")


def handle(user, data):
    client, _ = Client.objects.update_or_create(
        pk=user.id,
        defaults={"name": user.full_name[:160], "username": user.username or ""},
    )
    text, keyboard = respond(client, data)
    if data in ("home", "book") and settings.MINI_APP_URL.startswith("https://"):
        app = InlineKeyboardButton(
            "Открыть мини-приложение", web_app=WebAppInfo(url=settings.MINI_APP_URL)
        )
        keyboard = InlineKeyboardMarkup([[app], *keyboard.inline_keyboard])
    return text, keyboard


def respond(client, data, *, items=None):
    stale = "Кнопка устарела. Начните заново."
    if not isinstance(data, str) or not re.fullmatch(r"[a-z0-9:-]{1,64}", data):
        return page(stale, [BOOK])
    try:
        parts = data.split(":")
        if any(len(x) > 18 and x.lstrip("-").isdigit() for x in parts):
            raise ValueError
        if parts[0] == "r":
            parts = parts[2:]
        if parts[0] in {"m", "d"} and not 1900 <= int(parts[1][:4]) <= 2100:
            raise ValueError
        if (
            parts[0] in {"t", "s", "pick", "confirm"}
            and not 0 < int(parts[1]) < 4133980800
        ):
            raise ValueError
        return route(client, data, items=items)
    except (ValueError, OverflowError, IndexError, OSError):
        return page(stale, [BOOK])
