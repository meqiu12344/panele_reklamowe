"""
Jedno źródło prawdy dla harmonogramów emisji.

Zasady:
- Materiał bez harmonogramu gra zawsze (o ile jest aktywny i nie wygasł).
- Materiał przypisany do harmonogramu gra tylko wtedy, gdy trwa któryś z jego harmonogramów.
- Harmonogram w trybie „przejmuje ekran” (replace) zastępuje całą playlistę. Gdy kilka takich
  trwa naraz, wygrywa najwyższy priorytet; harmonogramy z tym samym priorytetem są łączone.
- Harmonogram w trybie „dokłada” (add) dopisuje swoje materiały na koniec bazowej playlisty.

Z tych samych funkcji korzysta API odtwarzacza, kalendarz i podgląd, więc to, co widać
w kalendarzu, zawsze zgadza się z tym, co gra na ekranie.
"""
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, date
from typing import Optional

from django.db.models import Prefetch
from django.utils import timezone

from .models import Schedule, ScheduleMaterial, AdvertisementMaterial

# Jak daleko w przód szukamy najbliższej zmiany playlisty
LOOKAHEAD_DAYS = 8


@dataclass
class Occurrence:
    schedule: Schedule
    start: datetime
    end: datetime


@dataclass
class Playlist:
    materials: list
    mode: str  # 'base' | 'add' | 'replace'
    schedules: list = field(default_factory=list)  # harmonogramy, które wpłynęły na wynik
    next_change_at: Optional[datetime] = None

    @property
    def version(self):
        """Odcisk playlisty — odtwarzacz przebudowuje karuzelę tylko, gdy się zmieni."""
        raw = '|'.join(f'{m.id}:{m.duration}:{m.updated_at.timestamp()}' for m in self.materials)
        return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _aware(day, time_value):
    return timezone.make_aware(datetime.combine(day, time_value))


def load_schedules(stand, enabled_only=True):
    qs = Schedule.objects.filter(stand=stand)
    if enabled_only:
        qs = qs.filter(is_enabled=True)
    return list(qs.prefetch_related(
        'slots',
        Prefetch('material_links',
                 queryset=ScheduleMaterial.objects.select_related('material').order_by('order', 'id')),
    ))


def occurrences(schedules, first_day: date, last_day: date):
    """
    Wszystkie wystąpienia harmonogramów, które nachodzą na dni first_day..last_day (włącznie).
    Uwzględnia przedziały z poprzedniego dnia, które trwają przez północ.
    """
    range_start = _aware(first_day, datetime.min.time())
    result = []
    for schedule in schedules:
        for slot in schedule.slots.all():
            weekdays = {int(d) for d in slot.weekdays or []}
            day = first_day - timedelta(days=1)
            while day <= last_day:
                if day.weekday() in weekdays and schedule.is_valid_on(day):
                    start = _aware(day, slot.start_time)
                    end_day = day if slot.end_time > slot.start_time else day + timedelta(days=1)
                    end = _aware(end_day, slot.end_time)
                    if end > range_start:
                        result.append(Occurrence(schedule, start, end))
                day += timedelta(days=1)
    result.sort(key=lambda o: (o.start, -o.schedule.priority, o.schedule.id))
    return result


def is_live(schedule, at):
    at = timezone.localtime(at)
    return any(o.start <= at < o.end for o in occurrences([schedule], at.date(), at.date()))


def is_playable(material, at):
    return material.status == 'active' and (material.expires_at is None or material.expires_at > at)


def _dedupe(materials):
    seen, out = set(), []
    for m in materials:
        if m.id not in seen:
            seen.add(m.id)
            out.append(m)
    return out


def resolve_playlist(stand, at=None) -> Playlist:
    at = timezone.localtime(at or timezone.now())
    schedules = load_schedules(stand)

    # Materiały przypisane do jakiegokolwiek harmonogramu (także wyłączonego) grają tylko w jego czasie
    scheduled_ids = set(ScheduleMaterial.objects.filter(schedule__stand=stand)
                        .values_list('material_id', flat=True))

    upcoming = occurrences(schedules, at.date(), at.date() + timedelta(days=LOOKAHEAD_DAYS))
    live_ids = {o.schedule.id for o in upcoming if o.start <= at < o.end}
    live = [s for s in schedules if s.id in live_ids]

    def playable(schedule):
        return [m for m in schedule.ordered_materials() if is_playable(m, at)]

    replacing = [(s, playable(s)) for s in live if s.mode == Schedule.MODE_REPLACE]
    replacing = [(s, ms) for s, ms in replacing if ms]

    if replacing:
        top = max(s.priority for s, _ in replacing)
        winners = sorted([(s, ms) for s, ms in replacing if s.priority == top], key=lambda x: x[0].id)
        materials = _dedupe(m for _, ms in winners for m in ms)
        used, mode = [s for s, _ in winners], 'replace'
    else:
        base = [m for m in stand.materials.all().order_by('order', 'id')
                if m.id not in scheduled_ids and is_playable(m, at)]
        adding = sorted([s for s in live if s.mode == Schedule.MODE_ADD], key=lambda s: (-s.priority, s.id))
        adding = [(s, playable(s)) for s in adding]
        adding = [(s, ms) for s, ms in adding if ms]
        materials = _dedupe(base + [m for _, ms in adding for m in ms])
        used, mode = [s for s, _ in adding], ('add' if adding else 'base')

    # Najbliższy moment, w którym wynik może się zmienić
    boundaries = [t for o in upcoming for t in (o.start, o.end) if t > at]
    boundaries += [e for e in AdvertisementMaterial.objects.filter(
        stand=stand, status='active', expires_at__gt=at).values_list('expires_at', flat=True)]
    next_change_at = timezone.localtime(min(boundaries)) if boundaries else None

    return Playlist(materials=materials, mode=mode, schedules=used, next_change_at=next_change_at)


def find_conflicts(occs):
    """
    Nakładające się wystąpienia harmonogramów „przejmujących ekran” z tym samym priorytetem.
    Nie są błędem (materiały zostaną połączone), ale zwykle nie o to chodziło.
    """
    replacing = [o for o in occs if o.schedule.mode == Schedule.MODE_REPLACE]
    conflicts = []
    for i, a in enumerate(replacing):
        for b in replacing[i + 1:]:
            if b.start >= a.end:
                break
            if a.schedule.id != b.schedule.id and a.schedule.priority == b.schedule.priority:
                conflicts.append({
                    'schedule_ids': sorted([a.schedule.id, b.schedule.id]),
                    'start': max(a.start, b.start),
                    'end': min(a.end, b.end),
                })
    return conflicts


def schedule_status(schedule, at=None):
    """Krótki opis stanu harmonogramu do listy w kalendarzu: (kod, etykieta)."""
    at = timezone.localtime(at or timezone.now())
    if not schedule.is_enabled:
        return 'disabled', 'Wyłączony'
    if schedule.valid_to and schedule.valid_to < at.date():
        return 'ended', 'Zakończony'
    if not schedule.slots.all():
        return 'empty', 'Brak przedziałów czasu'
    occs = occurrences([schedule], at.date(), at.date() + timedelta(days=LOOKAHEAD_DAYS * 8))
    for o in occs:
        if o.start <= at < o.end:
            # Sklej przedziały, które na siebie zachodzą lub stykają się (np. sobota + niedziela, cała doba)
            end = o.end
            for nxt in occs:
                if nxt.start <= end < nxt.end:
                    end = nxt.end
            end = timezone.localtime(end)
            if end.date() == at.date() or (end.date() == at.date() + timedelta(days=1) and end.hour == 0 and end.minute == 0):
                return 'live', f'Trwa do {end:%H:%M}'
            return 'live', f'Trwa do {end:%d.%m %H:%M}'
        if o.start > at:
            start = timezone.localtime(o.start)
            if start.date() == at.date():
                return 'upcoming', f'Dziś od {start:%H:%M}'
            if start.date() == at.date() + timedelta(days=1):
                return 'upcoming', f'Jutro od {start:%H:%M}'
            return 'upcoming', f'Od {start:%d.%m %H:%M}'
    return 'idle', 'Brak najbliższych emisji'
