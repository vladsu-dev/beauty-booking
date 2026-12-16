"""Ограничение повторных попыток входа в административную панель"""

from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.core.exceptions import ValidationError
from django.utils.crypto import salted_hmac
from redis.exceptions import RedisError

fallback = LocMemCache("local-login", {})


class LoginForm(AdminAuthenticationForm):
    def clean(self):
        username = self.cleaned_data.get("username")
        if not username or not self.cleaned_data.get("password"):
            return super().clean()
        key = (
            "salon:login:" + salted_hmac("admin-login", username.casefold()).hexdigest()
        )
        try:
            attempts = self.count(cache, key)
        except RedisError:
            attempts = self.count(fallback, key)
        if attempts > 8:
            raise ValidationError(
                "Слишком много попыток. Повторите вход через пять минут."
            )
        result = super().clean()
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
