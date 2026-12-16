import calendar
from datetime import datetime, timedelta

from django import forms
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UsernameField
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import Master, Shift, Visit


class Period(forms.Form):
    month = forms.DateField(
        label="Месяц",
        input_formats=["%Y-%m"],
        widget=forms.DateInput(format="%Y-%m", attrs={"type": "month"}),
        initial=timezone.localdate,
    )
    master = forms.ModelChoiceField(
        label="Мастер",
        queryset=Master.objects.all(),
        empty_label="Все мастера",
        required=False,
    )

    def clean_month(self):
        day = self.cleaned_data["month"]
        if not 1900 <= day.year <= 2100:
            raise forms.ValidationError("Укажите год с 1900 до 2100")
        return day

    def days(self):
        first = self.cleaned_data["month"]
        for i in range(calendar.monthrange(first.year, first.month)[1]):
            yield first + timedelta(days=i)


class ScheduleForm(Period):
    master = forms.ModelChoiceField(
        label="Мастер", queryset=Master.objects.filter(active=True), initial=1
    )
    weekdays = forms.TypedMultipleChoiceField(
        label="Рабочие дни",
        coerce=int,
        choices=list(enumerate("Пн Вт Ср Чт Пт Сб Вс".split())),
        widget=forms.CheckboxSelectMultiple,
        initial=list(range(5)),
    )
    start = forms.TimeField(
        label="Начало", initial="10:00", widget=forms.TimeInput(attrs={"type": "time"})
    )
    end = forms.TimeField(
        label="Окончание",
        initial="18:00",
        widget=forms.TimeInput(attrs={"type": "time"}),
    )
    pause = forms.TimeField(
        label="Перерыв с",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}),
    )
    resume = forms.TimeField(
        label="Перерыв до",
        required=False,
        widget=forms.TimeInput(attrs={"type": "time"}),
    )
    step = forms.IntegerField(
        label="Шаг записи в минутах", min_value=5, max_value=720, initial=30
    )
    exclude = forms.CharField(
        label="Выходные и отпуск",
        required=False,
        help_text="Числа месяца через запятую, например 5, 6, 20",
    )

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        start, end, a, b = (data[k] for k in ("start", "end", "pause", "resume"))
        if (
            start >= end
            or ((a or b) and not (a and b and start < a < b < end))
            or any(t and (t.second or t.microsecond) for t in (start, end, a, b))
        ):
            raise forms.ValidationError(
                "Проверьте границы смены и перерыва. Время укажите с точностью до минуты."
            )
        try:
            days = {int(x.strip()) for x in data["exclude"].split(",") if x.strip()}
            if not days <= {d.day for d in self.days()}:
                raise ValueError
        except ValueError:
            raise forms.ValidationError("Укажите существующие числа выбранного месяца.")
        data["exclude"] = days
        return data

    @transaction.atomic
    def generate(self):
        d = self.cleaned_data
        master = Master.objects.select_for_update().get(pk=d["master"].pk, active=True)
        existing = set(
            Shift.objects.filter(
                master=master, start__date__in=list(self.days())
            ).values_list("start__date", flat=True)
        )
        periods = (
            [(d["start"], d["end"])]
            if not d["pause"]
            else [(d["start"], d["pause"]), (d["resume"], d["end"])]
        )
        shifts = []
        skipped = []
        for day in self.days():
            if (
                day < timezone.localdate()
                or day.weekday() not in d["weekdays"]
                or day.day in d["exclude"]
            ):
                continue
            if day in existing:
                skipped.append(str(day.day))
                continue
            for a, b in periods:
                shifts.append(
                    Shift(
                        master=master,
                        start=timezone.make_aware(datetime.combine(day, a)),
                        end=timezone.make_aware(datetime.combine(day, b)),
                        step=d["step"],
                    )
                )
        Shift.objects.bulk_create(shifts)
        return len(shifts), skipped


@require_http_methods(["GET", "POST"])
def generate(request):
    if not request.user.has_perms(["salon.add_shift", "salon.view_shift"]):
        raise PermissionDenied
    form = ScheduleForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            count, skipped = form.generate()
        except (IntegrityError, Master.DoesNotExist):
            form.add_error(
                None, "Расписание изменилось. Обновите страницу и повторите."
            )
        else:
            messages.success(
                request,
                f"Добавлено интервалов — {count}."
                + (
                    f" Уже были смены в следующие дни — {', '.join(skipped)}."
                    if skipped
                    else ""
                ),
            )
            return redirect("generate")
    return render(
        request,
        "admin/month.html",
        {
            **admin.site.each_context(request),
            "title": "Расписание на месяц",
            "form": form,
            "generate": True,
        },
    )


def totals():
    return dict(
        paid=Count("pk", filter=Q(outcome="paid")),
        attended=Count("pk", filter=Q(outcome__in=["paid", "unpaid"])),
        income=Sum("price", filter=Q(outcome="paid"), default=0),
        missed=Count("pk", filter=Q(outcome="absent")),
        future=Count("pk", filter=Q(start__gt=timezone.now())),
        unmarked=Count("pk", filter=Q(end__lte=timezone.now(), outcome="planned")),
    )


def report(request):
    if not request.user.has_perm("salon.view_visit"):
        raise PermissionDenied
    form = Period(request.GET or {"month": timezone.localdate().strftime("%Y-%m")})
    data = {}
    if form.is_valid():
        visits = Visit.objects.filter(
            start__date__in=list(form.days()), cancelled=False
        )
        if form.cleaned_data["master"]:
            visits = visits.filter(master=form.cleaned_data["master"])
        data["summary"] = visits.aggregate(**totals())
        data["groups"] = (
            visits.values("master__name").annotate(**totals()).order_by("master__name")
        )
        data["cancelled"] = Visit.objects.filter(
            cancelled=True, replacement__isnull=True, start__date__in=list(form.days())
        )
        if form.cleaned_data["master"]:
            data["cancelled"] = data["cancelled"].filter(
                master=form.cleaned_data["master"]
            )
        data["cancelled"] = data["cancelled"].count()
    return render(
        request,
        "admin/month.html",
        {
            **admin.site.each_context(request),
            "title": "Посещения и выручка",
            "form": form,
            **data,
        },
    )


class ProfileForm(forms.ModelForm):
    class Meta:
        model = get_user_model()
        fields = ("first_name", "last_name", "email", "username")
        field_classes = {"username": UsernameField}
        labels = {"username": "Логин", "email": "Электронная почта"}
        help_texts = {"username": "Используйте этот логин при следующем входе."}
        error_messages = {
            "username": {"unique": "Этот логин уже занят. Выберите другой."}
        }


@require_http_methods(["GET", "POST"])
def profile(request):
    form = ProfileForm(
        request.POST if request.method == "POST" else None, instance=request.user
    )
    if form.is_valid():
        try:
            with transaction.atomic():
                user = form.save(commit=False)
                user.save(update_fields=ProfileForm.Meta.fields)
        except IntegrityError:
            form.add_error("username", "Этот логин уже занят. Выберите другой.")
        else:
            messages.success(request, "Изменения сохранены.")
            return redirect("profile")
    return render(
        request,
        "admin/profile.html",
        {**admin.site.each_context(request), "title": "Мой профиль", "form": form},
    )
