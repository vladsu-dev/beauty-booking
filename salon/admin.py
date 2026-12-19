from datetime import date, datetime, time

from django import forms
from django.contrib import admin
from django.utils import timezone

from .access import LoginForm
from .booking import cancel, launch, withdraw
from .models import (
    Acceptance,
    Campaign,
    Client,
    Delivery,
    Edition,
    LegalSettings,
    Master,
    Service,
    Shift,
    Visit,
)

admin.site.login_form = LoginForm
admin.site.site_header = "Запись в салон"
admin.site.site_url = None
admin.site.site_title = "Салон"
admin.site.index_title = "Управление"


@admin.register(Master)
class Masters(admin.ModelAdmin):
    list_display = ("name", "active")
    filter_horizontal = ("services",)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Service)
class Services(admin.ModelAdmin):
    list_display = ("name", "minutes", "price", "active")
    list_filter = ("active",)

    def has_delete_permission(self, request, obj=None):
        return False


class ShiftForm(forms.ModelForm):
    def clean(self):
        if self.instance.pk:
            Shift.objects.select_for_update().get(pk=self.instance.pk)
        return super().clean()


@admin.register(Shift)
class Schedule(admin.ModelAdmin):
    form = ShiftForm
    list_display = ("start", "end", "master", "step")
    list_filter = ("master",)
    date_hierarchy = "start"
    actions = None

    def get_changeform_initial_data(self, request):
        try:
            day = date.fromisoformat(request.GET.get("date", ""))
        except ValueError:
            return {}
        return {
            key: timezone.make_aware(datetime.combine(day, time(hour)))
            for key, hour in [("start", 10), ("end", 18)]
        }

    def has_delete_permission(self, request, obj=None):
        if not obj or not super().has_delete_permission(request, obj):
            return False
        if (
            request.method == "POST"
            and request.resolver_match.url_name == "salon_shift_delete"
        ):
            Shift.objects.select_for_update().get(pk=obj.pk)
        return not obj.visits.filter(cancelled=False).exists()


class ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class History(admin.TabularInline):
    model = Visit
    fields = ("start", "end", "title", "master", "price", "result")
    readonly_fields = fields
    extra = 0
    ordering = ("-start",)
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("replacement", "master")

    @admin.display(description="Статус")
    def result(self, obj):
        return obj.status


@admin.register(Client)
class Clients(ReadOnly):
    inlines = [History]
    list_display = ("name", "username", "id", "subscribed")
    search_fields = ("name", "username", "=id")
    list_filter = ("subscribed",)


@admin.register(Visit)
class Visits(ReadOnly):
    def has_view_permission(self, request, obj=None):
        return request.user.has_perm(
            "salon.view_client"
        ) and super().has_view_permission(request, obj)

    list_display = ("start", "end", "master", "client", "title", "price", "result")
    list_filter = ("master", "cancelled", "outcome", "service", "start")
    search_fields = ("client__name", "client__username", "title")
    date_hierarchy = "start"
    actions = ["paid", "unpaid", "absent", "reset", "cancel_selected"]
    list_select_related = ("client", "master", "replacement")

    @admin.display(description="Статус")
    def result(self, obj):
        return obj.status

    def mark(self, request, queryset, outcome):
        count = queryset.filter(cancelled=False, end__lte=timezone.now()).update(
            outcome=outcome
        )
        self.message_user(request, f"Обновлено завершённых визитов — {count}.")

    @admin.action(description="Посещён и оплачен", permissions=["cancel"])
    def paid(self, request, queryset):
        self.mark(request, queryset, "paid")

    @admin.action(description="Посещён без оплаты", permissions=["cancel"])
    def unpaid(self, request, queryset):
        self.mark(request, queryset, "unpaid")

    @admin.action(description="Клиент не пришёл", permissions=["cancel"])
    def absent(self, request, queryset):
        self.mark(request, queryset, "absent")

    @admin.action(description="Снять отметку о визите", permissions=["cancel"])
    def reset(self, request, queryset):
        self.mark(request, queryset, "planned")

    def has_cancel_permission(self, request):
        return request.user.has_perm("salon.change_visit")

    @admin.action(
        description="Отменить выбранные записи и уведомить клиентов",
        permissions=["cancel"],
    )
    def cancel_selected(self, request, queryset):
        count = sum(cancel(pk) for pk in queryset.values_list("pk", flat=True))
        self.message_user(request, f"Отменено записей — {count}")


@admin.register(Campaign)
class Campaigns(admin.ModelAdmin):
    list_display = ("__str__", "planned", "launched", "cancelled_at")
    actions = ["enqueue", "stop"]

    def has_delete_permission(self, request, obj=None):
        return bool(
            obj and not obj.launched and super().has_delete_permission(request, obj)
        )

    def has_change_permission(self, request, obj=None):
        return (obj is None or not obj.launched) and super().has_change_permission(
            request, obj
        )

    @admin.action(
        description="Поставить в очередь для подписчиков", permissions=["change"]
    )
    def enqueue(self, request, queryset):
        from django.conf import settings

        from .privacy import current

        if not settings.PROMOTIONS_ENABLED or not current()[2]:
            self.message_user(
                request,
                "Рассылки выключены или документы не опубликованы.",
                level="warning",
            )
            return
        count = sum(launch(pk) for pk in queryset.values_list("pk", flat=True))
        self.message_user(request, f"Добавлено сообщений — {count}")

    @admin.action(
        description="Остановить рассылку и пропустить ожидающие сообщения",
        permissions=["change"],
    )
    def stop(self, request, queryset):
        count = sum(withdraw(pk) for pk in queryset.values_list("pk", flat=True))
        self.message_user(request, f"Пропущено ожидающих сообщений — {count}.")


@admin.register(Delivery)
class Deliveries(ReadOnly):
    def has_view_permission(self, request, obj=None):
        return request.user.has_perms(
            ["salon.view_client", "salon.view_visit", "salon.view_campaign"]
        ) and super().has_view_permission(request, obj)

    list_display = ("due", "client", "kind", "campaign", "state", "attempts")
    list_filter = ("state", "kind", "campaign")


@admin.register(LegalSettings)
class LegalAdmin(admin.ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False


@admin.register(Edition)
class Versions(ReadOnly):
    list_display = ("digest", "created")

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser


@admin.register(Acceptance)
class Events(ReadOnly):
    list_display = ("at", "client", "event", "edition", "origin")
    list_filter = ("event", "origin")

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser
