import hmac
import json
import os
import time
from urllib.parse import parse_qsl

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .menu import respond
from .models import Client, Master, Service, Shift, Visit
from .views import sample_schedule


def telegram_identity(raw):
    token = os.environ.get("BOT_TOKEN")
    if not token or not raw or len(raw) > 8192:
        raise PermissionDenied
    try:
        pairs = parse_qsl(
            raw, strict_parsing=True, keep_blank_values=True, max_num_fields=40
        )
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError
        supplied = values.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.digest(secret, check.encode(), "sha256").hex()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        if not -30 <= time.time() - int(values["auth_date"]) <= 3600:
            raise ValueError
        user = json.loads(values["user"])
        if type(user["id"]) is not int or not 0 < user["id"] < 2**63:
            raise ValueError
        return user["id"], {
            "name": f"{user['first_name']} {user.get('last_name', '')}".strip()[:160],
            "username": str(user.get("username", ""))[:64],
        }
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise PermissionDenied from None


def payload(result, sample=False):
    message, keyboard = result
    return JsonResponse(
        {
            "message": message,
            "sample": sample,
            "rows": [
                [{"label": b.text, "action": b.callback_data} for b in row]
                for row in keyboard.inline_keyboard
            ],
        }
    )


@xframe_options_exempt
@require_GET
def app(request):
    return render(request, "salon/app.html")


# Публичная точка входа принимает только подписанные Telegram данные, без авторизации по cookie
@csrf_exempt
@never_cache
@require_POST
def api(request):
    uid, defaults = telegram_identity(request.POST.get("initData"))
    client, _ = Client.objects.update_or_create(pk=uid, defaults=defaults)
    return payload(respond(client, request.POST.get("action", "book")))


@require_http_methods(["GET", "POST"])
def sandbox(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    if request.method == "GET":
        return render(request, "salon/app.html", {"sandbox": True})
    state = request.session.get("practice", {})
    action = request.POST.get("action", "book")
    if action == "reset":
        state = {}
        action = "book"
    try:
        with transaction.atomic():
            sample = not Shift.objects.exists() and not Service.objects.exists()
            if sample:
                sample_schedule()
                master = Master.objects.create(pk=-1, name="Анна · пример")
                for shift in list(Shift.objects.filter(pk__lt=0)):
                    Shift.objects.create(
                        pk=shift.pk - 10,
                        master=master,
                        start=shift.start,
                        end=shift.end,
                    )
            client = Client.objects.create(
                pk=-request.user.pk,
                name="Пробная запись",
                subscribed=state.get("on", False),
            )
            if sample == state.get("sample"):
                for entry in state.get("visits", []):
                    Visit.objects.create(client=client, **entry)
            response = payload(
                respond(
                    client, action, items=list(Service.objects.filter(active=True))
                ),
                sample,
            )
            visits = list(
                Visit.objects.filter(client=client).values(
                    "id",
                    "start",
                    "end",
                    "cancelled",
                    "master_id",
                    "service_id",
                    "shift_id",
                    "price",
                    "title",
                )
            )
            for entry in visits:
                for key in ("start", "end"):
                    entry[key] = entry[key].isoformat()
            transaction.set_rollback(True)
        request.session["practice"] = {
            "visits": visits[-30:],
            "on": client.subscribed,
            "sample": sample,
        }
        return response
    except IntegrityError:
        request.session.pop("practice", None)
        return JsonResponse(
            {"error": "Расписание изменилось. Начните проверку заново."}, status=409
        )
