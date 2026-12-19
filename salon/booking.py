from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from redis.exceptions import RedisError

from .models import Campaign, Client, Delivery, Master, Service, Shift, Visit

KEY = "beauty:services:v1"


@receiver([post_save, post_delete], sender=Service)
def invalidate(**kwargs):
    transaction.on_commit(lambda: cache.delete(KEY), robust=True)


def catalog():
    try:
        items = cache.get(KEY)
        if items is not None:
            return items
    except RedisError:
        pass
    items = list(Service.objects.filter(active=True))
    try:
        cache.set(KEY, items, 30)
    except RedisError:
        pass
    return items


def available(first, last, services, client=None, previous=None):
    """Для каждого времени возвращает услуги и свободных мастеров"""
    if not services:
        return {}
    now = timezone.now()
    shifts = (
        Shift.objects.filter(
            start__date__gte=first,
            start__date__lt=last,
            end__gt=now,
            master__active=True,
        )
        .select_related("master")
        .prefetch_related("master__services")
    )
    visits = Visit.objects.filter(
        cancelled=False, start__date__gte=first, start__date__lt=last
    )
    if previous:
        visits = visits.exclude(pk=previous.pk)
    busy = {}
    personal = []
    for mid, uid, a, b in visits.values_list("master_id", "client_id", "start", "end"):
        busy.setdefault(mid, []).append((a, b))
        if client and client.pk == uid:
            personal.append((a, b))
    result = {}
    for shift in shifts:
        master = shift.master
        allowed = {s.pk for s in master.services.all()}
        options = [s for s in services if not allowed or s.pk in allowed]
        blocks = sorted(busy.get(master.pk, []) + personal)
        # Двигаемся по реальным моментам времени в UTC. При переходе на летнее
        # время локальные часы не должны создавать несуществующие слоты.
        moment = shift.start
        while moment < shift.end:
            start = timezone.localtime(moment)
            if moment > now and not (
                previous
                and previous.master_id == master.pk
                and previous.start == moment
            ):
                limit = min(
                    shift.end, next((a for a, b in blocks if b > moment), shift.end)
                )
                for item in options:
                    if moment + timedelta(minutes=item.minutes) <= limit:
                        result.setdefault(start, {}).setdefault(item.pk, []).append(
                            master
                        )
            moment += timedelta(minutes=shift.step)
    return dict(sorted(result.items()))


def terms(item, previous):
    if previous:
        return Service(
            pk=item.pk,
            name=previous.title,
            price=previous.price,
            minutes=(previous.end - previous.start) // timedelta(minutes=1),
        )
    return item


def signature(client, start, service, master_id=1, previous=None):
    last = (
        Visit.objects.filter(client=client, start=start)
        .order_by("-pk")
        .values_list("id", flat=True)
        .first()
    )
    data = (
        client.pk,
        int(start.timestamp()),
        service.pk,
        service.name,
        service.minutes,
        service.price,
        last,
        master_id,
        previous.pk if previous else None,
    )
    return salted_hmac("booking", repr(data), algorithm="sha256").hexdigest()[:16]


@transaction.atomic
def reserve(client, start, pk, token, master_id=1, move_id=None):
    old = None
    if move_id is not None:
        old = (
            Visit.objects.select_for_update()
            .filter(
                pk=move_id,
                client=client,
                service_id=pk,
                cancelled=False,
                start__gt=timezone.now(),
            )
            .first()
        )
        if not old or (old.master_id == master_id and old.start == start):
            return
    shift = (
        Shift.objects.select_for_update()
        .filter(master_id=master_id, start__lte=start, end__gt=start)
        .first()
    )
    master = (
        Master.objects.select_for_update().filter(pk=master_id, active=True).first()
    )
    item = Service.objects.select_for_update().filter(pk=pk, active=True).first()
    if not shift or not item or not master or start <= timezone.now():
        return
    if old and old.start <= timezone.now():
        return
    allowed = set(master.services.values_list("pk", flat=True))
    if allowed and pk not in allowed:
        return
    offer = terms(item, old)
    end = start + timedelta(minutes=offer.minutes)
    if end > shift.end or (start - shift.start) % timedelta(minutes=shift.step):
        return
    if not constant_time_compare(
        token, signature(client, start, offer, master_id, old)
    ):
        return
    try:
        with transaction.atomic():
            if old:
                old.cancelled = True
                old.save(update_fields=["cancelled"])
                Delivery.objects.filter(visit=old, state="pending").update(
                    state="skipped"
                )
            visit = Visit.objects.create(
                client=client,
                master=master,
                shift=shift,
                service=item,
                title=offer.name,
                price=offer.price,
                start=start,
                end=end,
                previous=old,
            )
    except IntegrityError as exc:
        if exc.__cause__.diag.constraint_name in {
            "visit_no_overlap",
            "client_no_overlap",
        }:
            return
        raise
    due = start - timedelta(hours=24)
    if due > timezone.now():
        Delivery.objects.create(client=client, visit=visit, kind="reminder", due=due)
    return visit


@transaction.atomic
def cancel(pk, client=None):
    rows = Visit.objects.select_for_update().filter(
        pk=pk, cancelled=False, start__gt=timezone.now()
    )
    if client:
        rows = rows.filter(client=client)
    visit = rows.first()
    if not visit:
        return False
    visit.cancelled = True
    visit.save(update_fields=["cancelled"])
    Delivery.objects.filter(visit=visit, state="pending").update(state="skipped")
    if client is None:
        Delivery.objects.create(
            visit=visit, client=visit.client, kind="cancel", due=timezone.now()
        )
    return True


@transaction.atomic
def launch(pk):
    campaign = Campaign.objects.select_for_update().get(pk=pk)
    if campaign.launched or campaign.cancelled_at:
        return 0
    from .privacy import current

    _, digest, ready = current()
    if not ready or not settings.PROMOTIONS_ENABLED:
        return 0
    clients = Client.objects.filter(
        subscribed=True,
        ads_at__isnull=False,
        accepted_at__isnull=False,
        edition_id=digest,
    ).values_list("pk", flat=True)
    jobs = [
        Delivery(client_id=i, campaign=campaign, kind="promo", due=campaign.planned)
        for i in clients
    ]
    Delivery.objects.bulk_create(jobs, batch_size=500)
    campaign.launched = timezone.now()
    campaign.save(update_fields=["launched"])
    return len(jobs)


@transaction.atomic
def withdraw(pk):
    """Снимает ещё не отправленные сообщения кампании; история остаётся."""
    campaign = Campaign.objects.select_for_update().filter(pk=pk).first()
    if not campaign or not campaign.launched or campaign.cancelled_at:
        return 0
    campaign.cancelled_at = timezone.now()
    campaign.save(update_fields=["cancelled_at"])
    return Delivery.objects.filter(
        campaign=campaign, kind="promo", state="pending"
    ).update(state="skipped")
