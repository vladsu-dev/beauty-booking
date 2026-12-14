from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from salon.models import Client, Service, Shift


class Command(BaseCommand):
    help = "Добавляет примеры услуг и расписание в пустую базу салона"

    @transaction.atomic
    def handle(self, *args, **kwargs):
        if (
            Client.objects.exists()
            or Shift.objects.exists()
            or Service.objects.exists()
        ):
            raise CommandError("Данные салона уже есть, примеры не добавлены")
        Service.objects.create(name="Оформление бровей", minutes=30, price=1200)
        Service.objects.create(name="Уход за лицом", minutes=90, price=3500)
        for day in range(1, 8):
            start = timezone.localtime().replace(
                hour=10, minute=0, second=0, microsecond=0
            ) + timedelta(days=day)
            for a, b in [(0, 3), (4, 8)]:
                Shift.objects.create(
                    start=start + timedelta(hours=a), end=start + timedelta(hours=b)
                )
