"""
Źródła obrazu dla karuzeli:
- ImageLoader: dekoduje i skaluje obrazy w osobnym wątku (Pillow),
- VideoEngine: jeden odtwarzacz mpv z dekodowaniem sprzętowym, rysujący przez OpenGL (render API).
"""
import ctypes
import ctypes.util
import glob
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageOps

log = logging.getLogger(__name__)


class ImageLoader:
    """Dekodowanie w tle — gotowe bajty RGB w rozmiarze ekranu."""

    def __init__(self, width, height, fit):
        self.width, self.height, self.fit = width, height, fit
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='image')

    def load(self, path):
        return self.pool.submit(self._decode, path)

    def _decode(self, path):
        with Image.open(path) as img:
            img.draft('RGB', (self.width, self.height))  # JPEG: szybkie dekodowanie w mniejszej skali
            img = ImageOps.exif_transpose(img)
            if img.mode in ('RGBA', 'LA', 'P'):
                img = img.convert('RGBA')
                background = Image.new('RGBA', img.size, (0, 0, 0, 255))
                img = Image.alpha_composite(background, img)
            img = img.convert('RGB')
            size = (self.width, self.height)
            if self.fit == 'cover':
                img = ImageOps.fit(img, size, Image.Resampling.LANCZOS)
            else:
                img = ImageOps.pad(img, size, Image.Resampling.LANCZOS, color=(0, 0, 0))
            return img.tobytes()

    def shutdown(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# Wideo
# ---------------------------------------------------------------------------

def _sdl_get_proc_address():
    """SDL_GL_GetProcAddress z biblioteki SDL2 już załadowanej przez pygame."""
    candidates = ['libSDL2-2.0.so.0', ctypes.util.find_library('SDL2')]
    try:
        import pygame
        base = os.path.dirname(pygame.__file__)
        candidates += glob.glob(os.path.join(base, '.dylibs', 'libSDL2*.dylib'))
        candidates += glob.glob(os.path.join(base, '..', 'pygame*.libs', 'libSDL2*'))
        candidates += glob.glob(os.path.join(base, 'SDL2*.dll'))
    except ImportError:
        pass
    for name in filter(None, candidates):
        try:
            lib = ctypes.CDLL(name)
            fn = lib.SDL_GL_GetProcAddress
            fn.restype = ctypes.c_void_p
            fn.argtypes = [ctypes.c_char_p]
            return fn
        except (OSError, AttributeError):
            continue
    raise RuntimeError('Nie znaleziono biblioteki SDL2 (SDL_GL_GetProcAddress)')


class VideoEngine:
    """
    Jeden egzemplarz mpv (jeden sprzętowy dekoder HEVC na Pi). Klatki rysuje do wskazanego bufora
    ramki — prosto na ekran, a podczas przejścia do tekstury.
    """

    def __init__(self, cfg, width, height):
        import mpv  # wymaga libmpv (apt install libmpv2)
        self.width, self.height = width, height
        self._lock = threading.Lock()
        self._restarted = False   # pierwsza klatka nowego pliku gotowa
        self._ended = False
        self._error = None
        self.loaded_path = None
        self._hwdec_logged = False

        options = dict(
            vo='libmpv',
            hwdec=cfg.hwdec,
            keep_open='yes',          # po końcu filmu zostaje ostatnia klatka (potrzebna do przejścia)
            idle='yes',
            input_default_bindings=False,
            input_vo_keyboard=False,
            osc=False,
            terminal=False,
            hr_seek='yes',
            demuxer_max_bytes='256MiB',
            cache='yes',
            panscan=1.0 if cfg.fit == 'cover' else 0.0,
            background='color',
            loop_file='no',
        )
        if not cfg.audio:
            options['audio'] = 'no'
        try:
            self.mpv = mpv.MPV(**options)
        except AttributeError:
            options.pop('background')  # starsze mpv
            self.mpv = mpv.MPV(**options)

        get_proc = _sdl_get_proc_address()

        def get_proc_address(_ctx, name):
            return get_proc(name) or 0

        self._proc_fn = mpv.MpvGlGetProcAddressFn(get_proc_address)  # referencja chroni przed GC
        self.ctx = mpv.MpvRenderContext(self.mpv, 'opengl',
                                        opengl_init_params={'get_proc_address': self._proc_fn})
        self._event_ids = mpv.MpvEventID
        self.mpv.register_event_callback(self._on_event)
        log.info('mpv %s gotowy (hwdec=%s)', getattr(self.mpv, 'mpv_version', ''), cfg.hwdec)

    # --- zdarzenia z wątku mpv ---

    def _on_event(self, event):
        eid = event.event_id.value if hasattr(event, 'event_id') else event.get('event_id')
        with self._lock:
            if eid == self._event_ids.PLAYBACK_RESTART:
                self._restarted = True
            elif eid == self._event_ids.END_FILE:
                self._ended = True
                reason = getattr(getattr(event, 'data', None), 'reason', None)
                if reason is not None and getattr(reason, 'value', reason) == 4:  # MPV_END_FILE_REASON_ERROR
                    self._error = 'Błąd odtwarzania pliku'

    # --- sterowanie ---

    def load(self, path, loop=False):
        """Ładuje plik wstrzymany na pierwszej klatce (start() rusza odtwarzanie)."""
        with self._lock:
            self._restarted = False
            self._ended = False
            self._error = None
        self.loaded_path = path
        self.mpv.pause = True
        self.mpv.loop_file = 'inf' if loop else 'no'
        self.mpv.loadfile(path, 'replace')

    @property
    def first_frame_ready(self):
        with self._lock:
            return self._restarted

    @property
    def ended(self):
        with self._lock:
            if self._ended or self._error:
                return True
        try:
            return bool(self.mpv.eof_reached)
        except Exception:
            return False

    @property
    def error(self):
        with self._lock:
            return self._error

    def start(self):
        self.mpv.pause = False
        if not self._hwdec_logged:
            self._hwdec_logged = True
            threading.Timer(1.5, self._log_hwdec).start()

    def _log_hwdec(self):
        """Najważniejsza diagnostyka na Pi: czy film 4K jest dekodowany sprzętowo."""
        try:
            current = self.mpv.hwdec_current or 'brak'
            codec = self.mpv.video_format or '?'
            size = f"{self.mpv.width}x{self.mpv.height}"
            if current in ('brak', 'no', ''):
                log.warning('Film %s %s dekodowany PROGRAMOWO — 4K może klatkować (sprawdź hwdec i wersję HEVC)', codec, size)
            else:
                log.info('Dekodowanie sprzętowe: %s (%s %s)', current, codec, size)
        except Exception as exc:
            log.debug('Nie udało się odczytać hwdec: %s', exc)

    def stop(self):
        self.loaded_path = None
        try:
            self.mpv.command('stop')
        except Exception:
            pass

    def new_frame(self):
        """Czy mpv ma nową klatkę do narysowania."""
        return self.ctx.update()

    def render(self, fbo=0):
        # flip_y=True: ta sama orientacja na ekranie i w teksturze bufora ramki (Framebuffer, flip_y=False)
        self.ctx.render(flip_y=True, opengl_fbo={'w': self.width, 'h': self.height, 'fbo': fbo})

    def report_swap(self):
        self.ctx.report_swap()

    def shutdown(self):
        try:
            self.ctx.free()
        finally:
            self.mpv.terminate()


def create_video_engine(cfg, width, height):
    try:
        return VideoEngine(cfg, width, height)
    except (OSError, ImportError) as exc:
        log.error('Odtwarzanie filmów niedostępne (brak libmpv?): %s', exc)
    except Exception:
        log.exception('Nie udało się uruchomić mpv — filmy będą pomijane')
    return None


def platform_default_gl_api():
    return 'gl' if sys.platform in ('darwin', 'win32') else 'gles'
