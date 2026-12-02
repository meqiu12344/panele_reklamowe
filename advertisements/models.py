from django.db import models
from django.core.validators import FileExtensionValidator, MinValueValidator, MaxValueValidator
from cloudinary.models import CloudinaryField
from cloudinary.utils import cloudinary_url
from .validators import CloudinaryFileExtensionValidator
import cloudinary
from django.db.models.signals import post_delete
from django.dispatch import receiver

import logging
import math
import traceback
from django.utils import timezone
logger = logging.getLogger(__name__)

class Store(models.Model):
    name = models.CharField(max_length=255, verbose_name="Nazwa sklepu")
    location = models.CharField(max_length=255, verbose_name="Lokalizacja")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Sklep"
        verbose_name_plural = "Sklepy"
    
    def __str__(self):
        return self.name

class Department(models.Model):
    name = models.CharField(max_length=255, verbose_name="Nazwa działu")
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="departments", verbose_name="Sklep")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Dział"
        verbose_name_plural = "Działy"
        
    def __str__(self):
        return f"{self.name} ({self.store.name})"

class Stand(models.Model):
    ANIMATION_CHOICES = (
        ('fade', 'Przenikanie'),
        ('slide', 'Przesunięcie'),
        ('zoom', 'Powiększenie'),
        ('flip', 'Obrót'),
        ('none', 'Bez animacji'),
    )
    
    name = models.CharField(max_length=255, verbose_name="Nazwa stoiska")
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="stands", verbose_name="Dział")
    display_time = models.IntegerField(default=5, verbose_name="Czas wyświetlania (sekundy)")
    transition_animation = models.CharField(max_length=20, choices=ANIMATION_CHOICES, default='fade', verbose_name="Animacja przejścia")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Stoisko"
        verbose_name_plural = "Stoiska"
        
    def __str__(self):
        return f"{self.name} ({self.department.name}, {self.department.store.name})"

# Jedna transformacja wideo używana w dwóch miejscach: do wygenerowania wersji w tle przy wysyłce
# (eager_async) i w adresie dla odtwarzacza. Dzięki temu odtwarzacz trafia w gotowy plik.
VIDEO_DELIVERY_TRANSFORMATION = {'width': 3840, 'height': 2160, 'crop': 'limit', 'video_codec': 'auto'}
VIDEO_DELIVERY_FORMAT = 'mp4'

# Wersja dla odtwarzacza Raspberry Pi 4B na ekranach 4K. Pi 4B dekoduje sprzętowo HEVC (H.265)
# do 4K60, a H.264 tylko do 1080p — dlatego filmy 4K muszą być w HEVC. Obrazy jako JPEG
# (AVIF/WebP z f_auto dekodowałby procesor), przezroczystość na czarnym tle.
UHD_VIDEO_TRANSFORMATION = {'width': 3840, 'height': 2160, 'crop': 'limit',
                            'video_codec': 'h265', 'quality': 'auto:good'}
UHD_IMAGE_TRANSFORMATION = [{'width': 3840, 'height': 2160, 'crop': 'limit'},
                            {'quality': 'auto:best', 'background': 'black'}]

# Wersje filmów generowane w tle zaraz po wysyłce (odtwarzacz od razu trafia w gotowy plik)
EAGER_VIDEO_VERSIONS = [
    {**VIDEO_DELIVERY_TRANSFORMATION, 'format': VIDEO_DELIVERY_FORMAT},
    {**UHD_VIDEO_TRANSFORMATION, 'format': 'mp4'},
]


def advertisement_file_path(instance, filename):
    # Generate a file path for the advertisement material
    ext = filename.split('.')[-1]
    return f"advertisements/{instance.stand.id}/{instance.id}.{ext}"

class AdvertisementMaterial(models.Model):
    TYPE_CHOICES = (
        ('image', 'Obraz'),
        ('video', 'Film'),
    )
    
    STATUS_CHOICES = (
        ('active', 'Aktywny'),
        ('inactive', 'Nieaktywny'),
    )
    
    stand = models.ForeignKey(Stand, on_delete=models.CASCADE, related_name="materials", verbose_name="Stoisko")
    material_type = models.CharField(max_length=10, choices=TYPE_CHOICES, verbose_name="Typ materiału")
    # Uwaga: celowo bez parametru `transformation`. W CloudinaryField jest to transformacja
    # "incoming" — Cloudinary przetwarza plik synchronicznie przed odpowiedzią, co wydłużało
    # dodawanie materiału nawet do minut (szczególnie wideo). Optymalizacja odbywa się teraz
    # przy dostarczaniu (zob. `file_url`), a wersja mp4 wideo jest generowana w tle (eager_async).
    file = CloudinaryField(
            'file',
            resource_type='auto',
            folder='advertisements/',
            validators=[CloudinaryFileExtensionValidator(allowed_extensions=['jpg', 'jpeg', 'png', 'mp4', 'webm', 'mov', 'avi', 'mkv'])],
            help_text="Wybierz plik obrazu lub wideo. Obsługiwane formaty: jpg, jpeg, png, mp4, webm, mov, avi, mkv.",
        )
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name="Data wygaśnięcia")
    order = models.PositiveIntegerField(default=0, verbose_name="Kolejność")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='active', verbose_name="Status")
    duration = models.IntegerField(default=5, verbose_name="Czas wyświetlania (sekundy)")
    # Rzeczywista długość filmu odczytana z Cloudinary. Gdy jest znana, film gra w całości
    # (czas wyświetlania = długość filmu), bo odtwarzacz przełącza slajd po `duration` sekundach.
    media_duration = models.FloatField(null=True, blank=True, verbose_name="Długość filmu (sekundy)")
    original_name = models.CharField(max_length=255, blank=True, default='', verbose_name="Nazwa pliku")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Materiał reklamowy"
        verbose_name_plural = "Materiały reklamowe"
        ordering = ['order']

    def __str__(self):
        return self.label

    @property
    def label(self):
        return self.original_name or f"{self.get_material_type_display()} #{self.pk}"

    @property
    def has_auto_duration(self):
        return self.material_type == 'video' and bool(self.media_duration)

    @staticmethod
    def seconds_for(media_duration):
        """Czas wyświetlania filmu: pełne sekundy, zaokrąglone w górę (film nie zostanie ucięty)."""
        return max(1, math.ceil(media_duration - 0.05))

    @property
    def media_duration_display(self):
        if not self.media_duration:
            return ''
        total = int(round(self.media_duration))
        return f"{total // 60}:{total % 60:02d}"

    def save(self, *args, **kwargs):
        if self.has_auto_duration:
            self.duration = self.seconds_for(self.media_duration)
        # Nowy materiał trafia na koniec listy stoiska (wcześniej każdy dostawał order=0
        # i lądował w przypadkowym miejscu karuzeli).
        if self._state.adding and not self.order and self.stand_id:
            last = (AdvertisementMaterial.objects.filter(stand_id=self.stand_id)
                    .aggregate(models.Max('order'))['order__max'])
            self.order = 0 if last is None else last + 1
        super().save(*args, **kwargs)

    @property
    def file_url(self):
        """Poprawny URL do pliku (video -> mp4, image -> auto)."""
        try:
            if not self.file or not getattr(self.file, 'public_id', None):
                return ''
            public_id = self.file.public_id  # np. advertisements/abc123
            if self.material_type == 'video':
                url, _ = cloudinary_url(
                    public_id,
                    resource_type='video',
                    transformation=[VIDEO_DELIVERY_TRANSFORMATION],
                    format=VIDEO_DELIVERY_FORMAT,  # mp4/h264 — zgodność z każdym ekranem
                    secure=True,
                )
                return url
            else:
                # Optymalizacja przy dostarczaniu: nowoczesny format, automatyczna jakość
                # i limit 4K (wcześniej robione synchronicznie przy wysyłce).
                url, _ = cloudinary_url(
                    public_id,
                    resource_type='image',
                    secure=True,
                    transformation=[
                        {'width': 3840, 'height': 2160, 'crop': 'limit'},
                        {'fetch_format': 'auto', 'quality': 'auto'},
                    ]
                )
                return url
        except Exception as e:
            logger.error(f'Błąd generowania URL: {e}')
            return ''
        
    @property
    def uhd_url(self):
        """Plik dla odtwarzacza Raspberry Pi (4K): film HEVC/mp4, obraz JPEG."""
        try:
            public_id = getattr(self.file, 'public_id', None) if self.file else None
            if not public_id:
                return ''
            if self.material_type == 'video':
                url, _ = cloudinary_url(public_id, resource_type='video', format='mp4', secure=True,
                                        transformation=[UHD_VIDEO_TRANSFORMATION])
            else:
                url, _ = cloudinary_url(public_id, resource_type='image', format='jpg', secure=True,
                                        transformation=UHD_IMAGE_TRANSFORMATION)
            return url
        except Exception as e:
            logger.error(f'Błąd generowania URL 4K: {e}')
            return ''

    @property
    def thumbnail_url(self):
        """Lekka miniatura do list i kart (dla filmu: wybrana automatycznie klatka jako JPG)."""
        try:
            public_id = getattr(self.file, 'public_id', None) if self.file else None
            if not public_id:
                return ''
            size = {'width': 640, 'height': 640, 'crop': 'limit'}
            if self.material_type == 'video':
                url, _ = cloudinary_url(
                    public_id, resource_type='video', format='jpg', secure=True,
                    transformation=[{'start_offset': 'auto'}, size, {'quality': 'auto'}],
                )
            else:
                url, _ = cloudinary_url(
                    public_id, resource_type='image', secure=True,
                    transformation=[size, {'fetch_format': 'auto', 'quality': 'auto'}],
                )
            return url
        except Exception as e:
            logger.error(f'Błąd generowania miniatury: {e}')
            return ''

    @property
    def is_expired(self):
        """Sprawdza czy materiał wygasł i ustawia status na nieaktywny"""
        if self.expires_at is None:
            return False

        from django.utils import timezone
        if timezone.now() > self.expires_at:
            if self.status != 'inactive':
                self.status = 'inactive'
                try:
                    self.save(update_fields=["status"])
                except Exception as e:
                    logger.warning(f"Błąd podczas automatycznej zmiany statusu na 'inactive': {e}")
            return True
        return False
        
    def delete(self, *args, **kwargs):
        logger.debug(f"Wywołano delete() dla AdvertisementMaterial id={self.id}")
        file_id = None
        if self.file:
            file_id = self.file.public_id
            logger.debug(f"Znaleziono file_id: {file_id}")
        else:
            logger.debug("Brak pliku do usunięcia (self.file jest None lub puste)")

        super().delete(*args, **kwargs)
        logger.debug("Obiekt AdvertisementMaterial usunięty z bazy")

        if file_id:
            try:
                # Ustal właściwy resource_type
                if self.material_type == 'image':
                    resource_type = 'image'
                elif self.material_type == 'video':
                    resource_type = 'video'
                else:
                    resource_type = 'raw'

                logger.debug(f"Próba usunięcia pliku z Cloudinary: {file_id}, resource_type: {resource_type}")
                result = cloudinary.uploader.destroy(
                    file_id,
                    resource_type=resource_type,
                    invalidate=True
                )
                logger.info(f"Usunięto plik Cloudinary (przez metodę delete): {file_id}, rezultat: {result}")
            except Exception as e:
                logger.error(f"Błąd podczas usuwania pliku Cloudinary (przez metodę delete) ID={file_id}: {str(e)}")
                logger.error(traceback.format_exc())
        else:
            logger.debug("Nie znaleziono file_id, nie usuwam z Cloudinary")

    def __str__(self):
        return f"Materiał {self.id} ({self.get_material_type_display()}) - {self.stand.name}"
    

# Dodaj ten model na końcu pliku models.py
class PlayerStatus(models.Model):
    stand = models.OneToOneField(Stand, on_delete=models.CASCADE, related_name='player_status', verbose_name="Stoisko")
    is_online = models.BooleanField(default=False, verbose_name="Czy aktywny")
    last_seen = models.DateTimeField(null=True, blank=True, verbose_name="Ostatnia aktywność")
    ip_address = models.GenericIPAddressField(null=True, blank=True, verbose_name="Adres IP")
    user_agent = models.TextField(blank=True, null=True, verbose_name="User Agent")
    screen_resolution = models.CharField(max_length=50, blank=True, null=True, verbose_name="Rozdzielczość ekranu")
    version = models.CharField(max_length=20, blank=True, null=True, verbose_name="Wersja odtwarzacza")
    errors = models.TextField(blank=True, null=True, verbose_name="Błędy")
    
    class Meta:
        verbose_name = "Status odtwarzacza"
        verbose_name_plural = "Statusy odtwarzaczy"
    
    def __str__(self):
        return f"Status odtwarzacza - {self.stand.name}"
    
    
# --------------------------------------------------------------------------
# Harmonogramy emisji
#
# Harmonogram należy do stoiska i składa się z przedziałów czasu (ScheduleSlot):
# „w te dni tygodnia, od godziny do godziny”. Przedział, w którym koniec jest
# wcześniejszy niż początek, trwa przez północ; równe godziny oznaczają całą dobę.
#
# Harmonogram NIE zmienia statusu materiałów. O tym, co gra w danej chwili,
# decyduje wyłącznie advertisements.scheduling.resolve_playlist().
# --------------------------------------------------------------------------

WEEKDAY_CHOICES = (
    (0, 'Poniedziałek'),
    (1, 'Wtorek'),
    (2, 'Środa'),
    (3, 'Czwartek'),
    (4, 'Piątek'),
    (5, 'Sobota'),
    (6, 'Niedziela'),
)
WEEKDAY_SHORT = ('Pn', 'Wt', 'Śr', 'Cz', 'Pt', 'So', 'Nd')

# Paleta dopasowana do motywu (czytelna z białym tekstem)
SCHEDULE_COLORS = (
    '#3d6488', '#3f7f6b', '#a0606a', '#66638f', '#a87a32',
    '#4a7fa3', '#5f7f5a', '#8a6a8f', '#5b6672',
)


class Schedule(models.Model):
    MODE_REPLACE = 'replace'
    MODE_ADD = 'add'
    MODE_CHOICES = (
        (MODE_REPLACE, 'Przejmuje ekran'),
        (MODE_ADD, 'Dokłada do playlisty'),
    )

    stand = models.ForeignKey(Stand, on_delete=models.CASCADE, related_name='schedules', verbose_name="Stoisko")
    name = models.CharField(max_length=100, verbose_name="Nazwa harmonogramu")
    valid_from = models.DateField(null=True, blank=True, verbose_name="Obowiązuje od",
                                  help_text="Puste = od teraz")
    valid_to = models.DateField(null=True, blank=True, verbose_name="Obowiązuje do",
                                help_text="Puste = bezterminowo (włącznie z tym dniem)")
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default=MODE_REPLACE, verbose_name="Tryb")
    priority = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(10)], verbose_name="Priorytet",
        help_text="1–10. Gdy kilka harmonogramów „przejmuje ekran” naraz, wygrywa wyższy priorytet.")
    is_enabled = models.BooleanField(default=True, verbose_name="Włączony")
    color = models.CharField(max_length=7, blank=True, verbose_name="Kolor")
    materials = models.ManyToManyField(
        AdvertisementMaterial, through='ScheduleMaterial', related_name='schedules', verbose_name="Materiały")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Harmonogram emisji"
        verbose_name_plural = "Harmonogramy emisji"
        ordering = ['-priority', 'name', 'id']

    def __str__(self):
        return f"{self.name} ({self.stand.name})"

    def save(self, *args, **kwargs):
        if not self.color:
            used = Schedule.objects.filter(stand_id=self.stand_id).count() if self.stand_id else 0
            self.color = SCHEDULE_COLORS[used % len(SCHEDULE_COLORS)]
        super().save(*args, **kwargs)

    def is_valid_on(self, day):
        """Czy harmonogram obowiązuje w danym dniu kalendarzowym (zakres dat, włącznie)."""
        if self.valid_from and day < self.valid_from:
            return False
        if self.valid_to and day > self.valid_to:
            return False
        return True

    def ordered_materials(self):
        """Materiały w kolejności ustalonej w harmonogramie."""
        return [link.material for link in self.material_links.all()]


class ScheduleSlot(models.Model):
    schedule = models.ForeignKey(Schedule, on_delete=models.CASCADE, related_name='slots')
    weekdays = models.JSONField(default=list, verbose_name="Dni tygodnia",
                                help_text="Lista 0–6 (0 = poniedziałek)")
    start_time = models.TimeField(verbose_name="Od")
    end_time = models.TimeField(verbose_name="Do")

    class Meta:
        verbose_name = "Przedział czasu"
        verbose_name_plural = "Przedziały czasu"
        ordering = ['start_time', 'id']

    def __str__(self):
        return f"{self.weekdays_display} {self.time_display}"

    @property
    def is_overnight(self):
        return self.end_time < self.start_time

    @property
    def is_full_day(self):
        return self.end_time == self.start_time

    @property
    def weekdays_display(self):
        days = sorted(set(int(d) for d in self.weekdays or []))
        if days == list(range(7)):
            return 'Codziennie'
        if days == list(range(5)):
            return 'Pn–Pt'
        if days == [5, 6]:
            return 'Weekendy'
        return ', '.join(WEEKDAY_SHORT[d] for d in days) or '—'

    @property
    def time_display(self):
        if self.is_full_day and self.start_time.hour == 0 and self.start_time.minute == 0:
            return 'cała doba'
        text = f"{self.start_time:%H:%M}–{self.end_time:%H:%M}"
        if self.is_overnight or self.is_full_day:
            text += ' (następnego dnia)'
        return text


class ScheduleMaterial(models.Model):
    schedule = models.ForeignKey(Schedule, on_delete=models.CASCADE, related_name='material_links')
    material = models.ForeignKey(AdvertisementMaterial, on_delete=models.CASCADE, related_name='schedule_links')
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order', 'id']
        unique_together = ('schedule', 'material')


class ActivityLog(models.Model):
    """Historia zmian: kto, kiedy i co zmienił w panelu."""
    ACTION_CREATE, ACTION_UPDATE, ACTION_DELETE, ACTION_REORDER = 'create', 'update', 'delete', 'reorder'
    ACTION_CHOICES = (
        (ACTION_CREATE, 'Dodano'),
        (ACTION_UPDATE, 'Zmieniono'),
        (ACTION_DELETE, 'Usunięto'),
        (ACTION_REORDER, 'Zmieniono kolejność'),
    )
    OBJECT_CHOICES = (
        ('material', 'Materiał'),
        ('schedule', 'Harmonogram'),
        ('stand', 'Stoisko'),
        ('department', 'Dział'),
        ('store', 'Sklep'),
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="Data")
    user = models.ForeignKey('accounts.User', on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='activity', verbose_name="Użytkownik")
    # Nazwa zapamiętana na wypadek usunięcia konta
    user_name = models.CharField(max_length=150, blank=True, verbose_name="Nazwa użytkownika")
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, verbose_name="Akcja")
    object_type = models.CharField(max_length=12, choices=OBJECT_CHOICES, verbose_name="Obiekt")
    object_id = models.PositiveIntegerField(null=True, blank=True)
    object_label = models.CharField(max_length=255, blank=True, verbose_name="Nazwa obiektu")
    # Zakres widoczności wpisu (administrator sklepu widzi swój sklep, edytor swoje stoisko)
    store = models.ForeignKey(Store, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    stand = models.ForeignKey(Stand, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    context_label = models.CharField(max_length=255, blank=True, verbose_name="Miejsce")
    changes = models.JSONField(default=list, blank=True, verbose_name="Zmiany")
    note = models.CharField(max_length=255, blank=True, verbose_name="Uwagi")

    class Meta:
        verbose_name = "Wpis historii zmian"
        verbose_name_plural = "Historia zmian"
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.get_action_display()}: {self.get_object_type_display()} {self.object_label}"
