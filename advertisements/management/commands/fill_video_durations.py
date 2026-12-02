import logging

import cloudinary.api
from django.core.management.base import BaseCommand

from advertisements.models import AdvertisementMaterial

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        'Odczytuje z Cloudinary długość istniejących filmów i ustawia ich czas wyświetlania '
        'na pełną długość (odtwarzacz nie będzie ich ucinał). Nowe filmy dostają długość '
        'automatycznie przy wysyłce. Uruchom raz po wdrożeniu.'
    )

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Tylko pokaż, co by się zmieniło.')
        parser.add_argument('--all', action='store_true',
                            help='Odczytaj ponownie także filmy, które mają już zapisaną długość.')

    def handle(self, *args, dry_run=False, all=False, **options):
        videos = AdvertisementMaterial.objects.filter(material_type='video').exclude(file='')
        if not all:
            videos = videos.filter(media_duration__isnull=True)
        self.stdout.write(f'Filmów do sprawdzenia: {videos.count()}')

        updated = skipped = failed = 0
        for material in videos.iterator():
            public_id = getattr(material.file, 'public_id', None)
            if not public_id:
                skipped += 1
                continue
            try:
                info = cloudinary.api.resource(public_id, resource_type='video')
            except Exception as exc:  # pojedynczy błąd nie przerywa całej operacji
                failed += 1
                logger.error('Nie udało się odczytać filmu %s: %s', public_id, exc)
                self.stdout.write(self.style.WARNING(f'  ✗ materiał {material.id} ({public_id}): {exc}'))
                continue

            duration = info.get('duration')
            if not duration:
                skipped += 1
                self.stdout.write(f'  – materiał {material.id}: Cloudinary nie podał długości')
                continue

            new_seconds = AdvertisementMaterial.seconds_for(float(duration))
            self.stdout.write(f'  ✓ materiał {material.id}: {material.duration} s → {new_seconds} s '
                              f'(film {float(duration):.1f} s)')
            if not dry_run:
                material.media_duration = float(duration)
                fields = ['media_duration', 'duration']
                if not material.original_name and info.get('original_filename'):
                    material.original_name = f"{info['original_filename']}.{info.get('format', '')}".rstrip('.')
                    fields.append('original_name')
                material.save(update_fields=fields)  # save() ustawia duration na pełną długość filmu
            updated += 1

        prefix = '[próba] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'{prefix}Zaktualizowano: {updated}, pominięto: {skipped}, błędy: {failed}.'))
