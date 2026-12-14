from datetime import date, timedelta

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .menu import respond
from .models import Client, Service, Shift, Visit


def dashboard(request):
    today = timezone.localdate()
    try:
        day = date.fromisoformat(request.GET.get("date", ""))
        if not 1900 <= day.year <= 2100:
            day = today
    except ValueError:
        day = today
    monday = day - timedelta(days=day.weekday())
    week = [monday + timedelta(days=i) for i in range(7)]
    context = dict(
        day=day,
        today=today,
        week=week,
        previous=day - timedelta(days=7),
        following=day + timedelta(days=7),
    )
    if request.user.has_perm("salon.view_visit"):
        context["visits"] = Visit.objects.select_related("client", "master").filter(
            start__date=day, cancelled=False
        )
    if request.user.has_perm("salon.view_shift"):
        context["shifts"] = Shift.objects.select_related("master").filter(
            start__date=day
        )
    return admin.site.index(request, extra_context=context)


def sample_schedule():
    # Постоянные номера позволяют пройти несколько экранов с откатом после каждого запроса
    Service.objects.create(pk=-1, name="Оформление бровей", minutes=30, price=1200)
    Service.objects.create(pk=-2, name="Уход за лицом", minutes=90, price=3500)
    morning = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
    for i in range(1, 8):
        start = morning + timedelta(days=i)
        Shift.objects.create(pk=-i, start=start, end=start + timedelta(hours=5))


@require_http_methods(["GET", "POST"])
def preview(request):
    if not request.user.is_superuser:
        raise PermissionDenied
    action = request.POST.get("action", "book")
    if action.split(":")[0] not in {"book", "d", "t", "m", "s", "pick", "confirm"}:
        action = "book"
    with transaction.atomic():
        sample = not Shift.objects.exists() and not Service.objects.exists()
        if sample:
            sample_schedule()
        client = Client.objects.create(pk=-request.user.pk, name="Предпросмотр")
        message, keyboard = respond(
            client, action, items=list(Service.objects.filter(active=True))
        )
        transaction.set_rollback(True)
    rows = [
        row
        for row in keyboard.inline_keyboard
        if row[0].callback_data not in ("home", "mine", "book")
    ]
    return render(
        request,
        "admin/preview.html",
        {
            **admin.site.each_context(request),
            "title": "Проверка записи",
            "message": message,
            "rows": rows,
            "sample": sample,
        },
    )
