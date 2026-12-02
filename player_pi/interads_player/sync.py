"""
Synchronizacja w tle: pobiera playlistę z serwera, ściąga brakujące pliki i przekazuje gotową
playlistę do pętli odtwarzania. Sieć nigdy nie blokuje wyświetlania.

Kiedy sprawdzamy zmiany:
- przy każdym przejściu karuzeli (request_check() z pętli odtwarzania),
- w chwili najbliższej zmiany z harmonogramu (next_change_at z serwera),
- zapasowo co poll_interval sekund (np. gdy gra jeden długi film).
"""
import logging
import queue
import threading
import time
from datetime import datetime, timezone

from .api import ApiError
from .cache import CacheError

log = logging.getLogger(__name__)


class Syncer(threading.Thread):
    def __init__(self, cfg, api, cache, initial=None):
        super().__init__(name='sync', daemon=True)
        self.cfg = cfg
        self.api = api
        self.cache = cache
        self.ready = queue.Queue()        # gotowe playlisty dla pętli odtwarzania
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._published_key = initial.key if initial else None
        self._published_paths = {s.path for s in initial.slides} if initial else set()
        self._next_change_at = initial.next_change_at if initial else None
        self._incomplete = False
        self.last_error = ''
        self.last_success = None
        self.ever_connected = False

    # --- API dla pętli odtwarzania ---

    def request_check(self):
        self._wake.set()

    def stop(self):
        self._stopping.set()
        self._wake.set()

    def take_ready(self):
        """Najnowsza gotowa playlista albo None (starsze, nieodebrane, są pomijane)."""
        latest = None
        while True:
            try:
                latest = self.ready.get_nowait()
            except queue.Empty:
                return latest

    # --- wątek ---

    def _timeout(self):
        timeout = float(self.cfg.poll_interval)
        if self._incomplete:
            timeout = min(timeout, 15.0)   # część plików jeszcze się nie pobrała — ponów szybciej
        if self.last_error:
            timeout = min(timeout, 10.0)   # brak połączenia — próbuj częściej
        if self._next_change_at:
            delta = (self._next_change_at - datetime.now(timezone.utc)).total_seconds() + 1.0
            timeout = min(timeout, max(0.5, delta))
        return timeout

    def run(self):
        while not self._stopping.is_set():
            self._wake.wait(self._timeout())
            self._wake.clear()
            if self._stopping.is_set():
                break
            try:
                self.check()
                self.last_error = ''
            except (ApiError, CacheError) as exc:
                if str(exc) != self.last_error:
                    log.warning('%s', exc)
                self.last_error = str(exc)
            except Exception as exc:  # wątek synchronizacji nie może zginąć
                log.exception('Nieoczekiwany błąd synchronizacji')
                self.last_error = f'{type(exc).__name__}: {exc}'

    def check(self):
        from .playlist import Playlist
        data = self.api.fetch_playlist()
        self.ever_connected = True
        self.last_success = time.monotonic()
        playlist = Playlist.from_api(data)
        self._next_change_at = playlist.next_change_at

        if playlist.key == self._published_key and not self._incomplete:
            return

        # Pobieranie w kolejności playlisty — pierwsze slajdy są gotowe najszybciej
        ready_slides, missing = [], 0
        for slide in playlist.slides:
            if self._stopping.is_set():
                return
            try:
                path = self.cache.fetch(slide)
                ready_slides.append(slide.with_path(str(path)))
            except (ApiError, CacheError, OSError) as exc:
                missing += 1
                # 423/404 z Cloudinary: wersja 4K filmu jeszcze się generuje — spróbujemy później
                log.warning('Materiał %s chwilowo niedostępny: %s', slide.id, exc)

        self._incomplete = missing > 0
        playlist.slides = ready_slides
        if playlist.key == self._published_key:
            return
        self.cache.save_manifest(playlist)
        previous_paths = self._published_paths
        self._published_key = playlist.key
        self._published_paths = {s.path for s in ready_slides}
        self.ready.put(playlist)
        log.info('Nowa playlista: %d slajdów, przejście %s%s', len(ready_slides), playlist.transition,
                 f' (brakuje {missing})' if missing else '')
        # Zostawiamy pliki obecnej i poprzedniej playlisty (poprzednia może jeszcze grać)
        self.cache.cleanup(keep=self._published_paths | previous_paths)


class StatusReporter(threading.Thread):
    """Co status_interval sekund wysyła heartbeat do panelu."""

    def __init__(self, cfg, api, get_state):
        super().__init__(name='status', daemon=True)
        self.cfg, self.api, self.get_state = cfg, api, get_state
        self._stopping = threading.Event()

    def stop(self):
        self._stopping.set()

    def run(self):
        while not self._stopping.is_set():
            resolution, errors = self.get_state()
            self.api.report_status(resolution, errors)
            self._stopping.wait(self.cfg.status_interval)
