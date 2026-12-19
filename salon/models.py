from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models as m
from django.utils import timezone


class Client(m.Model):
    accepted_at = m.DateTimeField("Согласие на обработку", null=True, blank=True)
    edition = m.ForeignKey(
        "Edition",
        verbose_name="Принятая редакция",
        null=True,
        blank=True,
        on_delete=m.PROTECT,
    )
    ads_at = m.DateTimeField("Подписка на акции", null=True, blank=True)
    stopped_at = m.DateTimeField("Отписка", null=True, blank=True)
    id = m.BigIntegerField("Telegram ID", primary_key=True)
    name = m.CharField("Имя", max_length=160)
    username = m.CharField("Имя в Telegram", blank=True, max_length=64)
    subscribed = m.BooleanField("Получает акции", default=False)

    def __str__(self):
        return (
            f"{self.name} (@{self.username})"
            if self.username
            else f"{self.name} ({self.pk})"
        )

    class Meta:
        verbose_name = "клиент"
        verbose_name_plural = "Клиенты"


class Service(m.Model):
    name = m.CharField("Название", max_length=48, unique=True)
    minutes = m.PositiveSmallIntegerField(
        "Длительность, мин", validators=[MinValueValidator(1), MaxValueValidator(1439)]
    )
    price = m.PositiveIntegerField("Цена, ₽")
    active = m.BooleanField("Доступна", default=True)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "услуга"
        verbose_name_plural = "Услуги"
        ordering = ["name"]


class Master(m.Model):
    name = m.CharField("Мастер", max_length=60, unique=True)
    active = m.BooleanField("Принимает записи", default=True)
    services = m.ManyToManyField(
        Service,
        blank=True,
        verbose_name="Услуги",
        help_text="Оставьте пустым, если мастер выполняет все услуги",
    )

    def __str__(self):
        return self.name

    class Meta:
        ordering = ["name"]
        verbose_name = "мастер"
        verbose_name_plural = "Мастера"


def constraints(name, condition=None):
    period = m.Func(
        "start", "end", function="TSTZRANGE", output_field=DateTimeRangeField()
    )
    return [
        m.CheckConstraint(condition=m.Q(end__gt=m.F("start")), name=name + "_positive"),
        ExclusionConstraint(
            name=name + "_no_overlap",
            expressions=[("master", "="), (period, "&&")],
            condition=condition,
            violation_error_message="Интервалы пересекаются",
        ),
    ]


class Interval(m.Model):
    master = m.ForeignKey(Master, on_delete=m.PROTECT, default=1, verbose_name="Мастер")
    start = m.DateTimeField("Начало", db_index=True)
    end = m.DateTimeField("Окончание")

    class Meta:
        abstract = True


class Shift(Interval):
    step = m.PositiveSmallIntegerField(
        "Шаг начала записи, мин",
        default=30,
        validators=[MinValueValidator(5), MaxValueValidator(720)],
    )

    def clean(self):
        if not self.start or not self.end:
            return
        a, b = map(timezone.localtime, [self.start, self.end])
        if (
            a.date() != b.date()
            or b <= a
            or a.second
            or b.second
            or a.microsecond
            or b.microsecond
        ):
            raise ValidationError(
                "Задайте начало и конец в пределах одного дня с точностью до минуты. Секунды должны быть 00."
            )
        if (
            self.pk
            and self.visits.filter(cancelled=False)
            .exclude(start__gte=self.start, end__lte=self.end, master_id=self.master_id)
            .exists()
        ):
            raise ValidationError(
                "Нельзя менять мастера или оставлять действующие записи за пределами смены."
            )

    def __str__(self):
        return f"{timezone.localtime(self.start):%d.%m.%Y %H:%M} – {timezone.localtime(self.end):%H:%M}"

    class Meta:
        constraints = constraints("shift")
        verbose_name = "рабочий интервал"
        verbose_name_plural = "Расписание"
        ordering = ["start"]


class Visit(Interval):
    previous = m.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=m.PROTECT,
        related_name="replacement",
        verbose_name="Прежняя запись",
    )
    outcome = m.CharField(
        "Итог визита",
        max_length=10,
        default="planned",
        choices=[
            ("planned", "Запланирован"),
            ("paid", "Посещён и оплачен"),
            ("unpaid", "Посещён без оплаты"),
            ("absent", "Неявка"),
        ],
    )

    @property
    def status(self):
        if self.cancelled:
            return "Перенесена" if hasattr(self, "replacement") else "Отменена"
        return self.get_outcome_display()

    client = m.ForeignKey(Client, on_delete=m.PROTECT, verbose_name="Клиент")
    shift = m.ForeignKey(Shift, on_delete=m.SET_NULL, null=True, related_name="visits")
    service = m.ForeignKey(Service, on_delete=m.PROTECT)
    title = m.CharField("Услуга", max_length=48)
    price = m.PositiveIntegerField("Цена, ₽")
    cancelled = m.BooleanField("Отменена", default=False)

    def __str__(self):
        return f"{self.title} · {self.master} · {timezone.localtime(self.start):%d.%m.%Y %H:%M}–{timezone.localtime(self.end):%H:%M} · {self.price} ₽"

    class Meta:
        constraints = constraints("visit", m.Q(cancelled=False)) + [
            ExclusionConstraint(
                name="client_no_overlap",
                expressions=[
                    ("client", "="),
                    (
                        m.Func(
                            "start",
                            "end",
                            function="TSTZRANGE",
                            output_field=DateTimeRangeField(),
                        ),
                        "&&",
                    ),
                ],
                condition=m.Q(cancelled=False),
            ),
            m.CheckConstraint(
                condition=m.Q(cancelled=False) | m.Q(outcome="planned"),
                name="cancel_only_planned",
            ),
        ]
        verbose_name = "запись"
        verbose_name_plural = "Записи"
        ordering = ["start"]


class Campaign(m.Model):
    text = m.TextField("Текст", max_length=3900)
    planned = m.DateTimeField("Отправить после", default=timezone.now)
    launched = m.DateTimeField("В очереди с", null=True, editable=False)
    cancelled_at = m.DateTimeField("Рассылка остановлена", null=True, editable=False)

    def __str__(self):
        return self.text[:60]

    class Meta:
        verbose_name = "рассылка"
        verbose_name_plural = "Рассылки"


class Delivery(m.Model):
    client = m.ForeignKey(Client, on_delete=m.CASCADE, verbose_name="Клиент")
    campaign = m.ForeignKey(
        Campaign, null=True, on_delete=m.PROTECT, verbose_name="Рассылка"
    )
    visit = m.ForeignKey(Visit, null=True, on_delete=m.PROTECT, verbose_name="Запись")
    kind = m.CharField(
        "Тип",
        max_length=12,
        choices=[("promo", "Акция"), ("reminder", "Напоминание"), ("cancel", "Отмена")],
    )
    due = m.DateTimeField("Срок", db_index=True)
    state = m.CharField(
        "Статус",
        max_length=12,
        default="pending",
        choices=[
            ("pending", "Ожидает"),
            ("sent", "Отправлено"),
            ("failed", "Ошибка"),
            ("skipped", "Пропущено"),
        ],
    )
    attempts = m.PositiveSmallIntegerField("Попытки", default=0)

    class Meta:
        constraints = [
            m.UniqueConstraint(fields=["campaign", "client"], name="one_promo"),
            m.UniqueConstraint(fields=["visit", "kind"], name="one_notice"),
        ]
        verbose_name = "доставка"
        verbose_name_plural = "Доставка сообщений"


class LegalSettings(m.Model):
    operator = m.CharField("Оператор данных", max_length=180, blank=True)
    address = m.CharField("Адрес оператора", max_length=220, blank=True)
    contact = m.CharField(
        "Контакт для обращений и отзыва согласия", max_length=160, blank=True
    )
    jurisdiction = m.CharField("Страна и применимое право", max_length=120, blank=True)
    storage = m.CharField(
        "Где хранятся база и резервные копии", max_length=240, blank=True
    )
    retention = m.CharField(
        "Сроки хранения и порядок удаления", max_length=320, blank=True
    )
    processors = m.CharField(
        "Кто имеет доступ и кому поручена обработка", max_length=320, blank=True
    )
    cross_border = m.CharField(
        "Передача данных за рубеж и получатели", max_length=320, blank=True
    )
    published = m.BooleanField(
        "Тексты проверены, открыть запись",
        default=False,
        help_text="Включайте после проверки реквизитов и документов. Изменение текстов потребует повторного согласия.",
    )

    class Meta:
        verbose_name = "настройки документов"
        verbose_name_plural = "Документы салона"
        constraints = [
            m.CheckConstraint(condition=m.Q(id=1), name="one_legal_settings")
        ]

    def __str__(self):
        return "Документы салона" if self.published else "Документы салона · черновик"

    def clean(self):
        if self.published:
            errors = {
                k: "Заполните поле перед публикацией"
                for k, v in self.info().items()
                if not v
            }
            if errors:
                raise ValidationError(errors)
            from .documents import documents

            if max(map(len, documents(self.info()).values())) > 3900:
                raise ValidationError("Сократите сведения для отправки в Telegram.")

    def info(self):
        return {
            f.name: getattr(self, f.name).strip()
            for f in self._meta.fields
            if f.name not in ("id", "published")
        }


class Edition(m.Model):
    digest = m.CharField("Версия", max_length=64, primary_key=True)
    texts = m.JSONField("Документы")
    created = m.DateTimeField("Впервые приняты", auto_now_add=True)

    def __str__(self):
        return self.pk[:12]

    class Meta:
        verbose_name = "редакция"
        verbose_name_plural = "Архив документов"


class Acceptance(m.Model):
    client = m.ForeignKey(Client, verbose_name="Клиент", on_delete=m.CASCADE)
    edition = m.ForeignKey(Edition, verbose_name="Редакция", on_delete=m.PROTECT)
    event = m.CharField(
        "Действие",
        max_length=12,
        choices=[
            ("terms", "Принятие соглашения"),
            ("consent", "Обработка данных"),
            ("ads", "Подписка на акции"),
            ("off", "Отписка от акций"),
        ],
    )
    at = m.DateTimeField("Время", default=timezone.now)
    origin = m.CharField("Канал", max_length=12)

    class Meta:
        verbose_name = "согласие"
        verbose_name_plural = "История согласий"
        ordering = ["-at", "-pk"]
