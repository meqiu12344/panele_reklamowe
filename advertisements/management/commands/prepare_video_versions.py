import logging

import cloudinary.uploader
from django.core.management.base import BaseCommand

from advertisements.models import AdvertisementMaterial, EAGER_VIDEO_VERSIONS

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Zleca w Cloudinary (w tle) wygenerowanie wersji istniejących filmów, których używają '
        'odtwarzacze (mp4 dla przeglądarki, HEVC 4K dla Raspberry Pi). Uruchom raz po wdrożeniu bezpośredniej wysyłki plików.'
    )

    def handle(self, *args, **options):
        eager = EAGER_VIDEO_VERSIONS  # mp4 dla przeglądarki + HEVC 4K dla Raspberry Pi
        videos = AdvertisementMaterial.objects.filter(material_type='video').exclude(file='')
        total = videos.count()
        self.stdout.write(f'Filmów do przygotowania: {total}')

        ok = failed = 0
        for material in videos.iterator():
            public_id = getattr(material.file, 'public_id', None)
            if not public_id:
                continue
            try:
                cloudinary.uploader.explicit(
                    public_id,
                    type='upload',
                    resource_type='video',
                    eager=eager,
                    eager_async=True,
                )
                ok += 1
                self.stdout.write(f'  ✓ materiał {material.id} ({public_id})')
            except Exception as exc:  # pojedynczy błąd nie przerywa całej operacji
                failed += 1
                logger.error('Nie udało się zlecić wersji wideo dla %s: %s', public_id, exc)
                self.stdout.write(self.style.WARNING(f'  ✗ materiał {material.id} ({public_id}): {exc}'))

        self.stdout.write(self.style.SUCCESS(
            f'Zlecono: {ok}, błędy: {failed}. Cloudinary przetworzy filmy w tle (zwykle kilka minut).'
        ))
