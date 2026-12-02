import json
from datetime import date, datetime, time, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from accounts.models import User
from .models import Store, Department, Stand, AdvertisementMaterial, Schedule, ScheduleSlot, ScheduleMaterial, ActivityLog
from .scheduling import resolve_playlist, occurrences, is_live, find_conflicts, schedule_status

WARSAW = ZoneInfo('Europe/Warsaw')
ALL_DAYS = list(range(7))


def at(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=WARSAW)


class ScheduleTestBase(TestCase):
    def setUp(self):
        store = Store.objects.create(name='Sklep', location='Miasto')
        dept = Department.objects.create(name='Dział', store=store)
        self.stand = Stand.objects.create(name='Stoisko', department=dept)
        self.other_stand = Stand.objects.create(name='Inne', department=dept)
        self.base1 = self.material()
        self.base2 = self.material()
        self.promo = self.material()
        self.extra = self.material()

    def material(self, stand=None, **kwargs):
        return AdvertisementMaterial.objects.create(
            stand=stand or self.stand, material_type='image', file='advertisements/test', **kwargs)

    def schedule(self, materials, slots, mode=Schedule.MODE_REPLACE, priority=5, **kwargs):
        s = Schedule.objects.create(stand=self.stand, name=kwargs.pop('name', 'H'), mode=mode, priority=priority, **kwargs)
        for weekdays, start, end in slots:
            ScheduleSlot.objects.create(schedule=s, weekdays=weekdays, start_time=start, end_time=end)
        for i, m in enumerate(materials):
            ScheduleMaterial.objects.create(schedule=s, material=m, order=i)
        return s

    def ids(self, playlist):
        return [m.id for m in playlist.materials]


class ResolvePlaylistTests(ScheduleTestBase):
    def test_no_schedules_plays_all_active_in_order(self):
        self.promo.status = 'inactive'
        self.promo.save()
        p = resolve_playlist(self.stand, at(2026, 11, 30, 12))
        self.assertEqual(self.ids(p), [self.base1.id, self.base2.id, self.extra.id])
        self.assertEqual(p.mode, 'base')
        self.assertIsNone(p.next_change_at)

    def test_scheduled_material_only_plays_during_its_slot(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))], mode=Schedule.MODE_ADD)
        outside = resolve_playlist(self.stand, at(2026, 11, 30, 13))
        self.assertNotIn(self.promo.id, self.ids(outside))
        inside = resolve_playlist(self.stand, at(2026, 11, 30, 9))
        self.assertEqual(self.ids(inside), [self.base1.id, self.base2.id, self.extra.id, self.promo.id])
        self.assertEqual(inside.mode, 'add')

    def test_replace_takes_over_screen(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        p = resolve_playlist(self.stand, at(2026, 11, 30, 9))
        self.assertEqual(self.ids(p), [self.promo.id])
        self.assertEqual(p.mode, 'replace')

    def test_slot_end_is_exclusive(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 8)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 12)).mode, 'base')

    def test_higher_priority_wins_equal_priorities_merge(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))], priority=5)
        self.schedule([self.extra], [(ALL_DAYS, time(8), time(12))], priority=8)
        self.assertEqual(self.ids(resolve_playlist(self.stand, at(2026, 11, 30, 9))), [self.extra.id])

        Schedule.objects.filter(priority=8).update(priority=5)
        self.assertEqual(set(self.ids(resolve_playlist(self.stand, at(2026, 11, 30, 9)))), {self.promo.id, self.extra.id})

    def test_replace_without_playable_materials_is_ignored(self):
        self.promo.status = 'inactive'
        self.promo.save()
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        p = resolve_playlist(self.stand, at(2026, 11, 30, 9))
        self.assertEqual(p.mode, 'base')
        self.assertEqual(self.ids(p), [self.base1.id, self.base2.id, self.extra.id])

    def test_weekdays(self):
        # 30.11.2026 to poniedziałek
        self.schedule([self.promo], [([5, 6], time(0), time(0))])
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 12)).mode, 'base')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 5, 12)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 6, 23, 59)).mode, 'replace')

    def test_overnight_slot_uses_start_day(self):
        # Piątek 22:00 – sobota 06:00
        self.schedule([self.promo], [([4], time(22), time(6))])
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 4, 23)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 5, 5, 59)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 5, 6)).mode, 'base')
        # Czwartek w nocy nie jest objęty
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 4, 3)).mode, 'base')

    def test_validity_range_inclusive(self):
        self.schedule([self.promo], [(ALL_DAYS, time(0), time(0))],
                      valid_from=date(2026, 12, 1), valid_to=date(2026, 12, 3))
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 23)).mode, 'base')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 1, 0)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 3, 23, 59)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 4, 0)).mode, 'base')

    def test_overnight_on_last_valid_day_spills_into_next_day(self):
        self.schedule([self.promo], [(ALL_DAYS, time(22), time(2))], valid_to=date(2026, 12, 3))
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 4, 1)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 12, 4, 23)).mode, 'base')

    def test_disabled_schedule_keeps_material_out_of_base_pool(self):
        self.schedule([self.promo], [(ALL_DAYS, time(0), time(0))], is_enabled=False)
        p = resolve_playlist(self.stand, at(2026, 11, 30, 12))
        self.assertNotIn(self.promo.id, self.ids(p))

    def test_expired_material_is_skipped_and_marks_next_change(self):
        expires = at(2026, 11, 30, 15)
        self.base2.expires_at = expires
        self.base2.save()
        p = resolve_playlist(self.stand, at(2026, 11, 30, 12))
        self.assertIn(self.base2.id, self.ids(p))
        self.assertEqual(p.next_change_at, expires)
        self.assertNotIn(self.base2.id, self.ids(resolve_playlist(self.stand, at(2026, 11, 30, 16))))

    def test_next_change_at(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 7)).next_change_at, at(2026, 11, 30, 8))
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 9)).next_change_at, at(2026, 11, 30, 12))
        self.assertEqual(resolve_playlist(self.stand, at(2026, 11, 30, 13)).next_change_at, at(2026, 12, 1, 8))

    def test_material_order_in_schedule(self):
        self.schedule([self.extra, self.promo], [(ALL_DAYS, time(8), time(12))])
        self.assertEqual(self.ids(resolve_playlist(self.stand, at(2026, 11, 30, 9))), [self.extra.id, self.promo.id])

    def test_version_changes_with_content(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        v_base = resolve_playlist(self.stand, at(2026, 11, 30, 7)).version
        self.assertEqual(v_base, resolve_playlist(self.stand, at(2026, 11, 30, 13)).version)
        self.assertNotEqual(v_base, resolve_playlist(self.stand, at(2026, 11, 30, 9)).version)

    def test_dst_change_day(self):
        # 29.03.2026: zmiana czasu na letni (02:00 -> 03:00)
        self.schedule([self.promo], [(ALL_DAYS, time(1), time(5))])
        self.assertEqual(resolve_playlist(self.stand, at(2026, 3, 29, 4)).mode, 'replace')
        self.assertEqual(resolve_playlist(self.stand, at(2026, 3, 29, 5, 30)).mode, 'base')


class OccurrenceTests(ScheduleTestBase):
    def test_occurrences_in_range(self):
        s = self.schedule([self.promo], [([0, 2], time(8), time(10))])
        occs = occurrences([s], date(2026, 11, 30), date(2026, 12, 6))
        self.assertEqual([(o.start, o.end) for o in occs], [
            (at(2026, 11, 30, 8), at(2026, 11, 30, 10)),
            (at(2026, 12, 2, 8), at(2026, 12, 2, 10)),
        ])

    def test_overnight_from_previous_day_included(self):
        s = self.schedule([self.promo], [([6], time(22), time(6))])  # niedziela w nocy
        occs = occurrences([s], date(2026, 11, 30), date(2026, 11, 30))
        self.assertEqual(len(occs), 1)
        self.assertEqual(occs[0].start, at(2026, 11, 29, 22))

    def test_conflicts_only_same_priority_replace(self):
        a = self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))], name='A')
        self.schedule([self.extra], [(ALL_DAYS, time(10), time(14))], name='B')
        self.schedule([self.extra], [(ALL_DAYS, time(10), time(14))], name='C', mode=Schedule.MODE_ADD)
        self.schedule([self.extra], [(ALL_DAYS, time(10), time(14))], name='D', priority=9)
        from .scheduling import load_schedules
        occs = occurrences(load_schedules(self.stand), date(2026, 11, 30), date(2026, 11, 30))
        conflicts = find_conflicts(occs)
        self.assertEqual(len(conflicts), 1)
        self.assertIn(a.id, conflicts[0]['schedule_ids'])
        self.assertEqual((conflicts[0]['start'], conflicts[0]['end']), (at(2026, 11, 30, 10), at(2026, 11, 30, 12)))

    def test_status(self):
        s = self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        self.assertEqual(schedule_status(s, at(2026, 11, 30, 9))[0], 'live')
        self.assertEqual(schedule_status(s, at(2026, 11, 30, 7)), ('upcoming', 'Dziś od 08:00'))
        self.assertEqual(schedule_status(s, at(2026, 11, 30, 13)), ('upcoming', 'Jutro od 08:00'))
        weekend = self.schedule([self.extra], [([5, 6], time(0), time(0))], name='Weekend')
        self.assertEqual(schedule_status(weekend, at(2026, 12, 5, 12)), ('live', 'Trwa do 07.12 00:00'))
        self.assertEqual(schedule_status(weekend, at(2026, 12, 6, 12)), ('live', 'Trwa do 00:00'))
        s.valid_to = date(2026, 11, 1)
        self.assertEqual(schedule_status(s, at(2026, 11, 30, 9))[0], 'ended')
        self.assertTrue(is_live(Schedule.objects.get(pk=s.pk), at(2026, 11, 30, 9)))


class ScheduleViewTests(ScheduleTestBase):
    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user('ed', password='x', role='editor', managed_stand=self.stand)
        self.stranger = User.objects.create_user('obcy', password='x', role='editor', managed_stand=self.other_stand)
        self.foreign = self.material(stand=self.other_stand)

    def post_data(self, **overrides):
        data = {
            'name': 'Weekend', 'mode': 'replace', 'priority': 5, 'valid_from': '', 'valid_to': '', 'is_enabled': 'on',
            'materials': [str(self.extra.id), str(self.promo.id)],
            'slots-TOTAL_FORMS': '1', 'slots-INITIAL_FORMS': '0', 'slots-MIN_NUM_FORMS': '1', 'slots-MAX_NUM_FORMS': '1000',
            'slots-0-weekdays': ['5', '6'], 'slots-0-start_time': '10:00', 'slots-0-end_time': '18:00',
        }
        data.update(overrides)
        return data

    def test_create_saves_slots_and_material_order(self):
        self.client.force_login(self.editor)
        res = self.client.post(reverse('schedule-create', kwargs={'stand_id': self.stand.id}), self.post_data())
        self.assertRedirects(res, reverse('schedule-calendar', kwargs={'stand_id': self.stand.id}))
        s = Schedule.objects.get()
        self.assertEqual(s.stand, self.stand)
        self.assertEqual(s.slots.get().weekdays, [5, 6])
        self.assertEqual([m.id for m in s.ordered_materials()], [self.extra.id, self.promo.id])

    def test_cannot_attach_material_from_other_stand(self):
        self.client.force_login(self.editor)
        res = self.client.post(reverse('schedule-create', kwargs={'stand_id': self.stand.id}),
                               self.post_data(materials=[str(self.foreign.id)]))
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Schedule.objects.exists())

    def test_requires_a_slot_with_days(self):
        self.client.force_login(self.editor)
        res = self.client.post(reverse('schedule-create', kwargs={'stand_id': self.stand.id}),
                               self.post_data(**{'slots-0-weekdays': []}))
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Schedule.objects.exists())

    def test_update_replaces_materials(self):
        s = self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        slot = s.slots.get()
        self.client.force_login(self.editor)
        data = self.post_data(materials=[str(self.base1.id)], **{
            'slots-INITIAL_FORMS': '1', 'slots-0-id': str(slot.id), 'slots-0-schedule': str(s.id)})
        res = self.client.post(reverse('schedule-update', kwargs={'pk': s.id}), data)
        self.assertEqual(res.status_code, 302)
        s.refresh_from_db()
        self.assertEqual(s.name, 'Weekend')
        self.assertEqual([m.id for m in s.ordered_materials()], [self.base1.id])

    def test_other_stand_editor_has_no_access(self):
        s = self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        self.client.force_login(self.stranger)
        for url in [reverse('schedule-calendar', kwargs={'stand_id': self.stand.id}),
                    reverse('schedule-update', kwargs={'pk': s.id}),
                    reverse('schedule-delete', kwargs={'pk': s.id})]:
            self.assertRedirects(self.client.get(url), reverse('dashboard'), fetch_redirect_response=False)
        for name in ['api-schedule-occurrences', 'api-playlist-preview']:
            self.assertEqual(self.client.get(reverse(name, kwargs={'stand_id': self.stand.id})).status_code, 403)

    def test_anonymous_has_no_access_to_api(self):
        res = self.client.get(reverse('api-schedule-occurrences', kwargs={'stand_id': self.stand.id}))
        self.assertEqual(res.status_code, 302)

    def test_calendar_and_form_render(self):
        self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))])
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(reverse('schedule-calendar', kwargs={'stand_id': self.stand.id})).status_code, 200)
        self.assertEqual(self.client.get(reverse('schedule-create', kwargs={'stand_id': self.stand.id})).status_code, 200)
        res = self.client.get(reverse('api-schedule-occurrences', kwargs={'stand_id': self.stand.id}),
                              {'start': '2026-11-30', 'end': '2026-12-06'})
        self.assertEqual(len(res.json()['occurrences']), 7)

    def test_player_api(self):
        self.schedule([self.promo], [(ALL_DAYS, time(0), time(0))])
        player = User.objects.create_user('player', password='x', role='player', managed_stand=self.stand)
        token = Token.objects.create(user=player)
        res = self.client.get(reverse('api-stand-materials', kwargs={'stand_id': self.stand.id}),
                              HTTP_AUTHORIZATION=f'Token {token.key}')
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual([m['id'] for m in data['materials']], [self.promo.id])
        self.assertEqual(data['playlist_mode'], 'replace')
        # Wersja 4K dla odtwarzacza Raspberry Pi
        material = data['materials'][0]
        self.assertIn('/image/upload/c_limit,h_2160,w_3840/', material['uhd_url'])
        self.assertTrue(material['uhd_url'].endswith('.jpg'))
        self.assertIn('media_duration', material)
        self.assertTrue(data['playlist_version'])
        self.assertIsNotNone(data['next_change_at'])


def signed_upload(resource_type='video', fmt='mp4', duration=None, name='spot.mp4', public_id='advertisements/abc'):
    data = {'public_id': public_id, 'version': 1, 'signature': 'sig', 'resource_type': resource_type,
            'format': fmt, 'name': name}
    if duration is not None:
        data['duration'] = duration
    return data


@mock.patch('advertisements.forms.verify_api_response_signature', return_value=True)
class MediaDurationTests(ScheduleTestBase):
    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user('ed', password='x', role='editor', managed_stand=self.stand)
        self.client.force_login(self.editor)

    def bulk(self, uploads, duration=7):
        return self.client.post(reverse('material-bulk-create'), {
            'stand': self.stand.id, 'status': 'active', 'duration': duration, 'never_expires': 'on',
            'uploads': json.dumps(uploads)})

    def test_bulk_video_plays_full_length_image_uses_form_duration(self, _sig):
        res = self.bulk([signed_upload(duration=31.4, name='reklama.mp4'),
                         signed_upload('image', 'png', name='baner.png', public_id='advertisements/img')])
        self.assertEqual(res.status_code, 200, res.content)
        video = AdvertisementMaterial.objects.get(material_type='video')
        image = AdvertisementMaterial.objects.get(original_name='baner.png')
        self.assertEqual(video.duration, 32)
        self.assertAlmostEqual(video.media_duration, 31.4)
        self.assertEqual(video.original_name, 'reklama.mp4')
        self.assertEqual(video.media_duration_display, '0:31')
        self.assertEqual(image.duration, 7)
        self.assertIsNone(image.media_duration)
        self.assertEqual(ActivityLog.objects.filter(action='create', object_type='material').count(), 2)

    def test_whole_second_video_is_not_extended(self, _sig):
        self.bulk([signed_upload(duration=15.0)])
        self.assertEqual(AdvertisementMaterial.objects.get(material_type='video').duration, 15)

    def test_implausible_duration_is_ignored(self, _sig):
        self.bulk([signed_upload(duration=-3), signed_upload(duration='abc', public_id='advertisements/b'),
                   signed_upload(duration=10 ** 9, public_id='advertisements/c')], duration=9)
        for m in AdvertisementMaterial.objects.filter(material_type='video'):
            self.assertIsNone(m.media_duration)
            self.assertEqual(m.duration, 9)

    def test_single_upload_sets_duration_and_edit_cannot_shorten_video(self, _sig):
        res = self.client.post(reverse('material-create', kwargs={'stand_id': self.stand.id}), {
            'stand': self.stand.id, 'material_type': 'image', 'status': 'active', 'duration': 5,
            'never_expires': 'on', 'cloudinary_upload': json.dumps(signed_upload(duration=12.2))})
        self.assertEqual(res.status_code, 302)
        video = AdvertisementMaterial.objects.get(material_type='video')
        self.assertEqual(video.duration, 13)

        res = self.client.post(reverse('material-update', kwargs={'pk': video.id}), {
            'stand': self.stand.id, 'material_type': 'video', 'status': 'inactive', 'duration': 3,
            'never_expires': 'on'})
        self.assertEqual(res.status_code, 302)
        video.refresh_from_db()
        self.assertEqual(video.duration, 13)
        self.assertEqual(video.status, 'inactive')

    def test_thumbnail_urls(self, _sig):
        self.bulk([signed_upload(duration=5)])
        video = AdvertisementMaterial.objects.get(material_type='video')
        self.assertIn('/video/upload/', video.thumbnail_url)
        self.assertIn('so_auto', video.thumbnail_url)
        self.assertTrue(video.thumbnail_url.endswith('.jpg'))
        self.assertIn('/image/upload/', AdvertisementMaterial.objects.get(pk=self.base1.pk).thumbnail_url)


class ActivityLogTests(ScheduleTestBase):
    def setUp(self):
        super().setUp()
        self.editor = User.objects.create_user('ed', password='x', role='editor', managed_stand=self.stand)
        self.stranger = User.objects.create_user('obcy', password='x', role='editor', managed_stand=self.other_stand)
        self.admin = User.objects.create_user('szef', password='x', role='store_admin',
                                              managed_store=self.stand.department.store)
        self.client.force_login(self.editor)

    def update_material(self, material, **overrides):
        data = {'stand': self.stand.id, 'material_type': 'image', 'status': material.status,
                'duration': material.duration, 'never_expires': 'on'}
        data.update(overrides)
        return self.client.post(reverse('material-update', kwargs={'pk': material.id}), data)

    def test_material_update_records_changes(self):
        res = self.update_material(self.base1, status='inactive', duration=12)
        self.assertEqual(res.status_code, 302)
        entry = ActivityLog.objects.get()
        self.assertEqual((entry.action, entry.object_type, entry.object_id), ('update', 'material', self.base1.id))
        self.assertEqual(entry.user, self.editor)
        self.assertEqual(entry.stand, self.stand)
        self.assertIn({'field': 'Status', 'old': 'Aktywny', 'new': 'Nieaktywny'}, entry.changes)
        self.assertIn({'field': 'Czas wyświetlania (sekundy)', 'old': '5', 'new': '12'}, entry.changes)

    def test_saving_without_changes_is_not_logged(self):
        self.update_material(self.base1)
        self.assertFalse(ActivityLog.objects.exists(), list(ActivityLog.objects.values_list('changes', flat=True)))

    def test_delete_is_logged_and_message_shown(self):
        res = self.client.post(reverse('material-delete', kwargs={'pk': self.base2.id}), follow=True)
        self.assertFalse(AdvertisementMaterial.objects.filter(pk=self.base2.id).exists())
        entry = ActivityLog.objects.get()
        self.assertEqual((entry.action, entry.object_id), ('delete', self.base2.id))
        self.assertContains(res, 'Materiał został usunięty.')

    def test_reorder_logged_once(self):
        order = [self.extra.id, self.promo.id, self.base2.id, self.base1.id]
        self.client.post(reverse('update-material-order', kwargs={'stand_id': self.stand.id}),
                         {'materials[]': order})
        self.client.post(reverse('update-material-order', kwargs={'stand_id': self.stand.id}),
                         {'materials[]': order})  # ta sama kolejność — bez wpisu
        entry = ActivityLog.objects.get()
        self.assertEqual((entry.action, entry.object_type), ('reorder', 'stand'))

    def test_schedule_update_records_slots_and_materials(self):
        s = self.schedule([self.promo], [(ALL_DAYS, time(8), time(12))], name='Rano')
        slot = s.slots.get()
        data = ScheduleViewTests.post_data(self, materials=[str(self.base1.id)], **{
            'slots-INITIAL_FORMS': '1', 'slots-0-id': str(slot.id), 'slots-0-schedule': str(s.id)})
        self.client.post(reverse('schedule-update', kwargs={'pk': s.id}), data)
        entry = ActivityLog.objects.get()
        changes = {c['field']: (c['old'], c['new']) for c in entry.changes}
        self.assertEqual(changes['Nazwa harmonogramu'], ('Rano', 'Weekend'))
        self.assertEqual(changes['Przedziały czasu'], ('Codziennie 08:00–12:00', 'Weekendy 10:00–18:00'))
        self.assertIn('Materiały', changes)

    def test_visibility_by_role(self):
        self.update_material(self.base1, status='inactive')
        other = self.material(stand=self.other_stand)
        self.client.force_login(self.stranger)
        self.client.post(reverse('material-delete', kwargs={'pk': other.id}))

        url = reverse('activity-log')
        self.client.force_login(self.editor)
        self.assertEqual([e.object_id for e in self.client.get(url).context['entries']], [self.base1.id])
        self.client.force_login(self.stranger)
        self.assertEqual([e.object_id for e in self.client.get(url).context['entries']], [other.id])
        self.client.force_login(self.admin)
        res = self.client.get(url)
        self.assertEqual(len(res.context['entries']), 2)
        self.assertContains(res, 'Historia zmian')
        res = self.client.get(url, {'stand': self.other_stand.id})
        self.assertEqual([e.object_id for e in res.context['entries']], [other.id])


class SecurityTests(TestCase):
    """Próby dostępu do cudzych danych, które przed poprawkami się udawały."""

    def setUp(self):
        self.store = Store.objects.create(name='Mój sklep', location='A')
        self.other_store = Store.objects.create(name='Obcy sklep', location='B')
        self.dept = Department.objects.create(name='Dział', store=self.store)
        self.other_dept = Department.objects.create(name='Obcy dział', store=self.other_store)
        self.stand = Stand.objects.create(name='Moje', department=self.dept)
        self.other_stand = Stand.objects.create(name='Obce', department=self.other_dept)
        self.material = AdvertisementMaterial.objects.create(stand=self.stand, material_type='image', file='advertisements/a')
        self.foreign_material = AdvertisementMaterial.objects.create(
            stand=self.other_stand, material_type='image', file='advertisements/b')
        self.editor = User.objects.create_user('ed', password='x', role='editor', managed_stand=self.stand)
        self.admin = User.objects.create_user('adm', password='x', role='store_admin', managed_store=self.store)
        self.unassigned = User.objects.create_user('nikt', password='x', role='editor')
        self.player = User.objects.create_user('pl', password='x', role='player', managed_stand=self.stand)

    def assertDenied(self, response):
        self.assertRedirects(response, reverse('dashboard'), fetch_redirect_response=False)

    def test_editor_cannot_touch_foreign_material_or_stand(self):
        self.client.force_login(self.editor)
        m = self.foreign_material
        self.assertDenied(self.client.get(reverse('material-update', kwargs={'pk': m.id})))
        self.assertDenied(self.client.post(reverse('material-update', kwargs={'pk': m.id}), {
            'stand': self.other_stand.id, 'material_type': 'image', 'status': 'inactive', 'duration': 99,
            'never_expires': 'on'}))
        self.assertDenied(self.client.post(reverse('material-delete', kwargs={'pk': m.id})))
        self.assertDenied(self.client.post(reverse('stand-update', kwargs={'pk': self.other_stand.id}),
                                           {'name': 'PRZEJETE', 'display_time': 5, 'transition_animation': 'fade'}))
        self.assertDenied(self.client.get(reverse('stand-materials', kwargs={'pk': self.other_stand.id})))
        self.assertDenied(self.client.get(reverse('material-create', kwargs={'stand_id': self.other_stand.id})))
        m.refresh_from_db()
        self.other_stand.refresh_from_db()
        self.assertEqual((m.status, m.duration), ('active', 5))
        self.assertEqual(self.other_stand.name, 'Obce')

    def test_editor_can_manage_own_material(self):
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(reverse('material-update', kwargs={'pk': self.material.id})).status_code, 200)
        self.assertEqual(self.client.get(reverse('stand-materials', kwargs={'pk': self.stand.id})).status_code, 200)

    def test_editor_cannot_move_material_to_foreign_stand(self):
        self.client.force_login(self.editor)
        res = self.client.post(reverse('material-update', kwargs={'pk': self.material.id}), {
            'stand': self.other_stand.id, 'material_type': 'image', 'status': 'active', 'duration': 5,
            'never_expires': 'on'})
        self.assertEqual(res.status_code, 200)  # błąd walidacji pola „Stoisko”
        self.material.refresh_from_db()
        self.assertEqual(self.material.stand, self.stand)

    def test_store_admin_limited_to_own_store(self):
        self.client.force_login(self.admin)
        self.assertDenied(self.client.get(reverse('store-detail', kwargs={'pk': self.other_store.id})))
        self.assertDenied(self.client.post(reverse('department-delete', kwargs={'pk': self.other_dept.id})))
        self.assertDenied(self.client.post(reverse('stand-delete', kwargs={'pk': self.other_stand.id})))
        self.assertTrue(Department.objects.filter(pk=self.other_dept.id).exists())
        self.assertTrue(Stand.objects.filter(pk=self.other_stand.id).exists())
        self.assertEqual(self.client.get(reverse('store-detail', kwargs={'pk': self.store.id})).status_code, 200)
        self.assertEqual(self.client.get(reverse('api-departments-for-store', kwargs={'store_id': self.other_store.id})).status_code, 403)

    def test_unassigned_account_sees_and_changes_nothing(self):
        self.client.force_login(self.unassigned)
        self.assertDenied(self.client.post(reverse('material-delete', kwargs={'pk': self.material.id})))
        self.assertTrue(AdvertisementMaterial.objects.filter(pk=self.material.id).exists())
        self.assertDenied(self.client.get(reverse('stand-materials', kwargs={'pk': self.stand.id})))
        self.assertEqual(self.client.post(reverse('material-upload-signature'), {'resource_type': 'image'}).status_code, 403)
        res = self.client.post(reverse('materials-report'), {'report_format': 'csv'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(res.content.decode('utf-8-sig').strip().splitlines()), 1)  # tylko nagłówek

    def test_player_has_no_panel_access(self):
        self.client.force_login(self.player)
        self.assertDenied(self.client.get(reverse('stand-materials', kwargs={'pk': self.stand.id})))
        res = self.client.post(reverse('materials-report'), {'report_format': 'csv'})
        self.assertEqual(len(res.content.decode('utf-8-sig').strip().splitlines()), 1)

    def test_anonymous_redirected_to_login(self):
        for url in [reverse('material-update', kwargs={'pk': self.material.id}),
                    reverse('stand-materials', kwargs={'pk': self.stand.id}),
                    reverse('store-list'), reverse('activity-log')]:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
            self.assertIn(reverse('login'), res['Location'])

    def test_registration_disabled(self):
        self.assertEqual(self.client.get('/accounts/register/').status_code, 404)
        self.assertNotContains(self.client.get(reverse('login')), 'Zarejestruj')
