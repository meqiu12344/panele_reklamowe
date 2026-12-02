"""Testy części odtwarzacza niezależnych od ekranu:  python -m unittest discover -s tests"""
import io
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from interads_player.api import ApiError
from interads_player.cache import MediaCache
from interads_player.config import Config
from interads_player.playlist import Playlist, Slide
from interads_player.sync import Syncer
from interads_player.transitions import ease, layers


def api_response(materials, transition='fade', version='v1', next_change_at=None):
    return {
        'display_time': 5, 'transition_animation': transition, 'playlist_version': version,
        'next_change_at': next_change_at,
        'materials': [{'id': i, 'material_type': kind, 'duration': 7, 'media_duration': md,
                       'uhd_url': f'https://cdn.test/{i}.{"mp4" if kind == "video" else "jpg"}', 'file_url': 'x'}
                      for i, kind, md in materials],
    }


class FakeApi:
    def __init__(self, responses):
        self.responses = list(responses)
        self.downloads = []
        self.fail_urls = set()

    def fetch_playlist(self):
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    def download(self, url, fh):
        if url in self.fail_urls:
            raise ApiError('423', 423)
        self.downloads.append(url)
        data = f'data:{url}'.encode()
        fh.write(data)
        return len(data)


class PlaylistTests(unittest.TestCase):
    def test_from_api(self):
        p = Playlist.from_api(api_response([(1, 'image', None), (2, 'video', 31.4)], transition='zoom',
                                           next_change_at='2026-11-30T12:00:00+01:00'))
        self.assertEqual(p.transition, 'zoom')
        self.assertEqual([s.id for s in p.slides], [1, 2])
        self.assertFalse(p.slides[0].plays_to_end)
        self.assertTrue(p.slides[1].plays_to_end)
        self.assertEqual(p.slides[1].url, 'https://cdn.test/2.mp4')
        self.assertEqual(p.next_change_at.utcoffset(), timedelta(hours=1))

    def test_unknown_transition_falls_back_to_fade(self):
        self.assertEqual(Playlist.from_api(api_response([], transition='rotate')).transition, 'fade')

    def test_key_changes_with_settings(self):
        a = Playlist.from_api(api_response([(1, 'image', None)]))
        b = Playlist.from_api(api_response([(1, 'image', None)], transition='slide'))
        self.assertNotEqual(a.key, b.key)
        self.assertEqual(a.key, Playlist.from_api(api_response([(1, 'image', None)])).key)

    def test_roundtrip(self):
        p = Playlist.from_api(api_response([(1, 'image', None), (2, 'video', 12.0)]))
        p.slides = [s.with_path(f'/tmp/{s.id}') for s in p.slides]
        self.assertEqual(Playlist.from_dict(p.to_dict()).to_dict(), p.to_dict())


class TransitionTests(unittest.TestCase):
    def test_ease_endpoints_and_monotonic(self):
        self.assertAlmostEqual(ease(0), 0)
        self.assertAlmostEqual(ease(1), 1)
        values = [ease(i / 50) for i in range(51)]
        self.assertTrue(all(b >= a - 1e-9 for a, b in zip(values, values[1:])))

    def test_every_transition_starts_with_old_and_ends_with_new(self):
        for kind in ('fade', 'slide', 'zoom', 'flip'):
            out0, in0 = layers(kind, 0.0)
            self.assertTrue(out0.visible, kind)
            self.assertTrue(not in0.visible or in0.alpha == 0 or abs(in0.offset_x) == 1
                            or math.isclose(abs(in0.rotate_y), math.pi / 2), kind)
            out1, in1 = layers(kind, 1.0)
            self.assertFalse(out1.visible, kind)
            self.assertEqual((in1.alpha, in1.scale, in1.offset_x, in1.rotate_y), (1.0, 1.0, 0.0, 0.0), kind)

    def test_none_is_a_cut(self):
        out, inc = layers('none', 0.0)
        self.assertFalse(out.visible)
        self.assertEqual(inc.alpha, 1.0)


class CacheAndSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(server_url='https://s', token='t', stand_id=1, cache_dir=self.tmp.name, poll_interval=60)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, responses):
        api = FakeApi(responses)
        cache = MediaCache(self.tmp.name, api)
        return api, cache, Syncer(self.cfg, api, cache)

    def test_downloads_once_and_publishes_once(self):
        api, cache, syncer = self.make([api_response([(1, 'image', None), (2, 'video', 10.0)])])
        syncer.check()
        first = syncer.take_ready()
        self.assertEqual([s.id for s in first.slides], [1, 2])
        self.assertTrue(all(Path(s.path).exists() for s in first.slides))
        syncer.check()  # bez zmian
        self.assertIsNone(syncer.take_ready())
        self.assertEqual(len(api.downloads), 2)

    def test_change_publishes_and_cleans_old_files(self):
        api, cache, syncer = self.make([
            api_response([(1, 'image', None)]),
            api_response([(2, 'image', None)], version='v2'),
            api_response([(3, 'image', None)], version='v3'),
        ])
        syncer.check(); syncer.take_ready()
        syncer.check(); syncer.take_ready()
        syncer.check()
        latest = syncer.take_ready()
        self.assertEqual([s.id for s in latest.slides], [3])
        names = sorted(p.name.split('-')[0] for p in cache.media_dir.iterdir())
        self.assertEqual(names, ['2', '3'])  # poprzednia playlista może jeszcze grać — zostaje

    def test_unavailable_file_is_skipped_then_added(self):
        resp = api_response([(1, 'image', None), (2, 'video', 10.0)])
        api, cache, syncer = self.make([resp])
        api.fail_urls.add('https://cdn.test/2.mp4')
        syncer.check()
        self.assertEqual([s.id for s in syncer.take_ready().slides], [1])
        api.fail_urls.clear()
        syncer.check()
        self.assertEqual([s.id for s in syncer.take_ready().slides], [1, 2])

    def test_offline_start_from_manifest(self):
        api, cache, syncer = self.make([api_response([(1, 'image', None), (2, 'image', None)], transition='slide')])
        syncer.check()
        restored = MediaCache(self.tmp.name, FakeApi([ApiError('offline')])).load_manifest()
        self.assertEqual([s.id for s in restored.slides], [1, 2])
        self.assertEqual(restored.transition, 'slide')

    def test_api_error_keeps_last_playlist(self):
        api, cache, syncer = self.make([api_response([(1, 'image', None)]), ApiError('Brak połączenia')])
        syncer.check()
        syncer.take_ready()
        with self.assertRaises(ApiError):
            syncer.check()
        self.assertIsNone(syncer.take_ready())

    def test_wakes_up_at_next_schedule_change(self):
        soon = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        api, cache, syncer = self.make([api_response([(1, 'image', None)], next_change_at=soon)])
        syncer.check()
        self.assertLess(syncer._timeout(), 7)


if __name__ == '__main__':
    unittest.main()
