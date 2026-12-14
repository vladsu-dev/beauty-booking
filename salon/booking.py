from datetime import timedelta

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from redis.exceptions import RedisError

from .models import Campaign, Client, Delivery, Service, Shift, Visit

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


def available(first, last, services):
    """Свободные начала в диапазоне дат [first, last) и запас минут до ближайшей границы"""
    if not services:
        return {}
    now = timezone.now()
    minimum = min(s.minutes for s in services)
    result = {}
    shifts = Shift.objects.filter(
        start__date__gte=first, start__date__lt=last, end__gt=now
    )
    busy = list(
        Visit.objects.filter(
            cancelled=False, start__date__gte=first, start__date__lt=last
        ).values_list("start", "end")
    )
    for shift in shifts:
        start = shift.start
        while start < shift.end:
            if start > now:
                limit = shift.end
                for a, b in busy:
                    if b > start:
                        limit = min(limit, a)
                        break
                minutes = (limit - start) // timedelta(minutes=1)
                if minutes >= minimum:
                    result[timezone.localtime(start)] = minutes
            start += timedelta(minutes=shift.step)
    return result


def signature(client, start, service):
    previous = (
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
        previous,
    )
    return salted_hmac("booking", repr(data), algorithm="sha256").hexdigest()[:16]


@transaction.atomic
def reserve(client, start, pk, token):
    shift = (
        Shift.objects.select_for_update()
        .filter(start__lte=start, end__gt=start)
        .first()
    )
    item = Service.objects.select_for_update().filter(pk=pk, active=True).first()
    if not shift or not item or start <= timezone.now():
        return
    end = start + timedelta(minutes=item.minutes)
    if end > shift.end or (start - shift.start) % timedelta(minutes=shift.step):
        return
    if not constant_time_compare(token, signature(client, start, item)):
        return
    try:
        with transaction.atomic():
            visit = Visit.objects.create(
                client=client,
                shift=shift,
                service=item,
                title=item.name,
                price=item.price,
                start=start,
                end=end,
            )
    except IntegrityError as exc:
        if exc.__cause__.diag.constraint_name == "visit_no_overlap":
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
    if campaign.launched:
        return 0
    clients = Client.objects.filter(subscribed=True).values_list("pk", flat=True)
    jobs = [
        Delivery(client_id=i, campaign=campaign, kind="promo", due=campaign.planned)
        for i in clients
    ]
    Delivery.objects.bulk_create(jobs, batch_size=500)
    campaign.launched = timezone.now()
    campaign.save(update_fields=["launched"])
    return len(jobs)
