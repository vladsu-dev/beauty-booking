"""Фиксированные окна ограничения частоты для публичного API мини-приложения."""

import hashlib
import ipaddress
import time

from django.conf import settings
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from redis.exceptions import RedisError

fallback = LocMemCache("mini-throttle", {})


def client_address(request):
    """Возвращает адрес клиента с учётом только заданного числа прокси."""
    peer = request.META.get("REMOTE_ADDR", "")
    hops = settings.TRUSTED_PROXY_HOPS
    if hops <= 0:
        return peer or "unknown"
    chain = [
        part.strip()
        for part in request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
        if part.strip()
    ]
    if len(chain) < hops:
        return peer or "unknown"
    try:
        return str(ipaddress.ip_address(chain[-hops]))
    except ValueError:
        return peer or "unknown"


def _hit(store, key, window):
    if store.add(key, 1, timeout=window):
        return 1
    try:
        return store.incr(key)
    except ValueError:
        # Ключ успел истечь между add и incr.
        store.add(key, 1, timeout=window)
        return 1


def consume(scope, limit, window):
    """Учитывает запрос и возвращает Retry-After в секундах при превышении."""
    if limit <= 0 or window <= 0:
        return None
    now = int(time.time())
    bucket = now // window
    key = hashlib.sha256(f"{scope}:{bucket}".encode()).hexdigest()
    try:
        count = _hit(cache, key, window)
    except RedisError:
        count = _hit(fallback, key, window)
    if count > limit:
        return (bucket + 1) * window - now
    return None
