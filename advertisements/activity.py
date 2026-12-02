"""
Historia zmian w panelu.

Użycie w widoku:
    before = activity.snapshot(obj)          # przed zapisem formularza
    ...zapis...
    activity.record(request.user, 'update', obj, changes=activity.diff(before, activity.snapshot(obj)))

Migawka to słownik {etykieta pola: tekst do wyświetlenia}, więc różnice zapisane w bazie
są czytelne także wtedy, gdy obiekt zostanie później usunięty.
"""
import datetime
import logging
import re

from django.utils import timezone

from .models import ActivityLog, AdvertisementMaterial, Department, Schedule, Stand, Store

logger = logging.getLogger(__name__)

# Pola śledzone dla każdego typu obiektu (kolejność = kolejność w historii)
TRACKED_FIELDS = {
    Store: ['name', 'location'],
    Department: ['name', 'store'],
    Stand: ['name', 'department', 'display_time', 'transition_animation'],
    AdvertisementMaterial: ['original_name', 'material_type', 'file', 'status', 'duration', 'expires_at'],
    Schedule: ['name', 'mode', 'priority', 'valid_from', 'valid_to', 'is_enabled'],
}

OBJECT_TYPES = {
    Store: 'store',
    Department: 'department',
    Stand: 'stand',
    AdvertisementMaterial: 'material',
    Schedule: 'schedule',
}


def _display(obj, field):
    value = getattr(obj, field.name)
    if value in (None, ''):
        return '—'
    if field.choices:
        return str(getattr(obj, f'get_{field.name}_display')())
    if isinstance(value, bool):
        return 'Tak' if value else 'Nie'
    if isinstance(value, datetime.datetime):
        return timezone.localtime(value).strftime('%d.%m.%Y %H:%M')
    if isinstance(value, datetime.date):
        return value.strftime('%d.%m.%Y')
    if field.name == 'file':
        # Do porównania wystarczy identyfikator pliku (bez typu, wersji i rozszerzenia);
        # w historii pokażemy tylko „podmieniono plik”
        raw = str(getattr(value, 'public_id', None) or value)
        raw = re.sub(r'^(?:image|video|raw|auto)/upload/', '', raw)
        raw = re.sub(r'^v\d+/', '', raw)
        return re.sub(r'\.[A-Za-z0-9]+$', '', raw)
    return str(value)


# Etykiety pól, które w modelu nie mają polskiej nazwy
FIELD_LABELS = {'file': 'Plik'}


def snapshot(obj):
    """Stan obiektu do porównania: {etykieta: wartość}."""
    model = type(obj)
    data = {}
    for name in TRACKED_FIELDS.get(model, []):
        field = model._meta.get_field(name)
        label = FIELD_LABELS.get(name) or str(field.verbose_name)
        data[label[:1].upper() + label[1:]] = _display(obj, field)

    if isinstance(obj, Schedule) and obj.pk:
        data['Przedziały czasu'] = '; '.join(
            f'{slot.weekdays_display} {slot.time_display}' for slot in obj.slots.all()) or '—'
        data['Materiały'] = ', '.join(m.label for m in obj.ordered_materials()) or '—'
    return data


def diff(before, after):
    """Lista zmian [{field, old, new}] między dwiema migawkami."""
    changes = []
    for key in after:
        old, new = before.get(key, '—'), after[key]
        if old == new:
            continue
        if key == 'Plik':
            changes.append({'field': key, 'old': '', 'new': 'Podmieniono plik'})
        else:
            changes.append({'field': key, 'old': old, 'new': new})
    return changes


def _scope(obj):
    """(sklep, stoisko, opis miejsca) — do filtrowania uprawnień i czytelnego opisu wpisu."""
    stand = store = None
    try:
        if isinstance(obj, (AdvertisementMaterial, Schedule)):
            stand = obj.stand
        elif isinstance(obj, Stand):
            stand = obj
        if stand is not None:
            store = stand.department.store
            label = f'{stand.name} · {stand.department.name} · {store.name}'
        elif isinstance(obj, Department):
            store = obj.store
            label = store.name
        elif isinstance(obj, Store):
            store = obj
            label = ''
        else:
            label = ''
    except Exception:  # obiekt w trakcie usuwania kaskadowego itp.
        label = ''
    return store, stand, label


def _label(obj):
    if isinstance(obj, AdvertisementMaterial):
        return obj.label
    return getattr(obj, 'name', None) or str(obj)


def record(user, action, obj, changes=None, note=''):
    """Zapisuje wpis historii. Nigdy nie przerywa właściwej operacji."""
    if action == ActivityLog.ACTION_UPDATE and not changes and not note:
        return None  # zapis bez faktycznych zmian
    try:
        store, stand, context_label = _scope(obj)
        is_deleted = action == ActivityLog.ACTION_DELETE
        return ActivityLog.objects.create(
            user=user if getattr(user, 'is_authenticated', False) else None,
            user_name=getattr(user, 'username', '') or '',
            action=action,
            object_type=OBJECT_TYPES[type(obj)],
            object_id=obj.pk,
            object_label=_label(obj)[:255],
            # Po usunięciu stoiska/sklepu klucz obcy i tak zostałby wyzerowany
            store=None if is_deleted and isinstance(obj, Store) else store,
            stand=None if is_deleted and isinstance(obj, Stand) else stand,
            context_label=context_label[:255],
            changes=changes or [],
            note=note[:255],
        )
    except Exception:
        logger.exception('Nie udało się zapisać wpisu historii zmian')
        return None


def visible_to(user, qs=None):
    """Wpisy, które dany użytkownik może oglądać."""
    qs = ActivityLog.objects.all() if qs is None else qs
    if user.is_superadmin():
        return qs
    if user.is_store_admin() and user.managed_store_id:
        return qs.filter(store_id=user.managed_store_id)
    if user.is_editor() and user.managed_stand_id:
        return qs.filter(stand_id=user.managed_stand_id)
    return qs.none()
