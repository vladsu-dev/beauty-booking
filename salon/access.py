"""Ограничение повторных попыток входа в административную панель"""

from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac
from redis.exceptions import RedisError

from .throttle import client_address

fallback = LocMemCache("local-login", {})


class LoginForm(AdminAuthenticationForm):
    def keys(self, username):
        request = getattr(self, "request", None)
        address = client_address(request) if request else ""
        if address == "unknown":
            address = ""
        account = salted_hmac(
            "admin-login-account", f"{username.casefold()}\0{address}"
        ).hexdigest()
        keys = [("salon:login:account:" + account, 8)]
        if address:
            keys.append(
                (
                    "salon:login:address:"
                    + salted_hmac("admin-login-address", address).hexdigest(),
                    30,
                )
            )
        return keys

    def clean(self):
        username = self.cleaned_data.get("username")
        if not username or not self.cleaned_data.get("password"):
            return super().clean()
        keys = self.keys(username)
        for key, limit in keys:
            try:
                attempts = self.count(cache, key)
            except RedisError:
                attempts = self.count(fallback, key)
            if attempts > limit:
                raise ValidationError(
                    "Слишком много попыток. Повторите вход через пять минут."
                )
        result = super().clean()
        for key, _ in keys:
            fallback.delete(key)
            try:
                cache.delete(key)
            except RedisError:
                pass
        return result

    @staticmethod
    def count(store, key):
        if store.add(key, 1, timeout=300):
            return 1
        try:
            return store.incr(key)
        except ValueError:
            store.add(key, 1, timeout=300)
            return 1
