from django.utils import timezone

from .models import Edition, LegalSettings
from .privacy import current


def publish_fixture():
    LegalSettings.objects.update_or_create(
        pk=1,
        defaults={**dict.fromkeys(LegalSettings().info(), "Тест"), "published": True},
    )


def accept_fixture(client, ads=False):
    publish_fixture()
    texts, digest, _ = current()
    client.edition, _ = Edition.objects.get_or_create(
        digest=digest, defaults={"texts": texts}
    )
    client.accepted_at = timezone.now()
    client.subscribed = ads
    client.ads_at = timezone.now() if ads else None
    client.save()
