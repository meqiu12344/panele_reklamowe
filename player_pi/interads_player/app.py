"""
Pętla odtwarzania karuzeli.

Cykl życia slajdu:
  1. przygotowanie (obraz: dekodowanie w tle + wgrywanie pasami, film: załadowanie w mpv do 1. klatki),
  2. przejście (wybrana animacja; nowy film gra już w trakcie przejścia),
  3. wyświetlanie (obraz: przez czas z panelu, film: do końca pliku),
  przy każdym przejściu odtwarzacz prosi wątek synchronizacji o sprawdzenie zmian w panelu.
Nowa playlista jest podmieniana płynnie — najpóźniej przy najbliższym przejściu.
"""
import logging
import os
import socket
import sys
import time

log = logging.getLogger(__name__)

# Kod wyjścia po Ctrl+Q — w usłudze systemd: RestartPreventExitStatus=64 (bez ponownego startu)
EXIT_STOPPED_BY_USER = 64


# ---------------------------------------------------------------------------
# systemd (watchdog: jeśli pętla się zawiesi, systemd zrestartuje odtwarzacz)
# ---------------------------------------------------------------------------

class SystemdNotifier:
    def __init__(self):
        addr = os.environ.get('NOTIFY_SOCKET')
        self.sock = None
        self.last_ping = 0.0
        if addr:
            if addr.startswith('@'):
                addr = '\0' + addr[1:]
            self.addr = addr
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    def notify(self, msg):
        if self.sock:
            try:
                self.sock.sendto(msg.encode(), self.addr)
            except OSError:
                pass

    def ping(self, now):
        if self.sock and now - self.last_ping > 5:
            self.last_ping = now
            self.notify('WATCHDOG=1')


# ---------------------------------------------------------------------------
# Ekran i OpenGL
# ---------------------------------------------------------------------------

def init_display(cfg):
    headless_linux = sys.platform.startswith('linux') and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    if headless_linux:
        os.environ.setdefault('SDL_VIDEODRIVER', 'kmsdrm')   # bez pulpitu, prosto na KMS/DRM
        os.environ.setdefault('PYOPENGL_PLATFORM', 'egl')
    import pygame
    from .media import platform_default_gl_api

    pygame.display.init()
    pygame.font.init()
    api = platform_default_gl_api() if cfg.gl_api == 'auto' else cfg.gl_api
    if api == 'gles':
        pygame.display.gl_set_attribute(pygame.GL_CONTEXT_PROFILE_MASK, pygame.GL_CONTEXT_PROFILE_ES)
        pygame.display.gl_set_attribute(pygame.GL_CONTEXT_MAJOR_VERSION, 2)
        pygame.display.gl_set_attribute(pygame.GL_CONTEXT_MINOR_VERSION, 0)
    pygame.display.gl_set_attribute(pygame.GL_DOUBLEBUFFER, 1)

    size = cfg.window_size
    flags = pygame.OPENGL | pygame.DOUBLEBUF
    if size is None:
        flags |= pygame.FULLSCREEN
        size = (0, 0)  # natywna rozdzielczość ekranu
    try:
        pygame.display.set_mode(size, flags, vsync=1)  # synchronizacja z odświeżaniem = brak rozdarć obrazu
    except (pygame.error, TypeError):
        log.warning('Brak obsługi vsync — możliwe rozdarcia obrazu')
        pygame.display.set_mode(size, flags)
    pygame.display.set_caption('Inter Ads')
    pygame.mouse.set_visible(False)
    width, height = pygame.display.get_window_size()
    log.info('Ekran %dx%d (%s, %s)', width, height, pygame.display.get_driver(), api.upper())
    return pygame, width, height


# ---------------------------------------------------------------------------
# Slajdy przygotowane do wyświetlenia
# ---------------------------------------------------------------------------

class TexturePool:
    """Kilka tekstur w rozmiarze ekranu, używanych na zmianę (bez alokacji 33 MB przy każdym slajdzie)."""

    def __init__(self, width, height):
        self.width, self.height = width, height
        self.free = []

    def acquire(self):
        from .gl import Texture
        return self.free.pop() if self.free else Texture(self.width, self.height, flip_y=True)

    def release(self, texture):
        if texture is not None and texture.id:
            if len(self.free) < 3:
                self.free.append(texture)
            else:
                texture.delete()


class Visual:
    """Slajd w drodze na ekran."""
    PENDING, LOADING, READY, FAILED = 'pending', 'loading', 'ready', 'failed'

    def __init__(self, slide):
        self.slide = slide
        self.state = self.PENDING
        self.error = ''
        self.index = None

    @property
    def ready(self):
        return self.state == self.READY

    @property
    def failed(self):
        return self.state == self.FAILED


class ImageVisual(Visual):
    def __init__(self, slide, loader, pool):
        super().__init__(slide)
        self.loader, self.pool = loader, pool
        self.future = None
        self.upload = None
        self.texture = None

    def prepare(self):
        if self.state == self.PENDING:
            self.future = self.loader.load(self.slide.path)
            self.state = self.LOADING

    def pump(self, rows=None):
        """Krok przygotowania; zwraca True, jeśli wykonano pracę na GPU."""
        from .gl import ProgressiveUpload
        if self.state != self.LOADING:
            return False
        if self.upload is None:
            if not self.future.done():
                return False
            try:
                data = self.future.result()
            except Exception as exc:
                self.state, self.error = self.FAILED, f'Nie udało się wczytać obrazu: {exc}'
                log.error('%s (materiał %s)', self.error, self.slide.id)
                return False
            self.texture = self.pool.acquire()
            self.upload = ProgressiveUpload(self.texture, data)
        self.upload.step(rows)
        if self.upload.done:
            self.upload = None
            self.state = self.READY
        return True

    def finish(self):
        """Dokończ przygotowanie natychmiast (gdy ekran i tak czeka na ten slajd)."""
        if self.state == self.LOADING:
            self.future.result()
            while self.state == self.LOADING:
                self.pump(rows=10_000)

    def release(self):
        if self.future is not None:
            self.future.cancel()
        self.pool.release(self.texture)
        self.texture = None


class VideoVisual(Visual):
    def __init__(self, slide, engine):
        super().__init__(slide)
        self.engine = engine
        self.load_started = None

    @property
    def loop(self):
        # Film bez znanej długości (starsze materiały) gra przez czas z panelu — w razie potrzeby w pętli
        return not self.slide.plays_to_end

    def prepare(self):
        if self.state == self.PENDING:
            if self.engine is None:
                self.state, self.error = self.FAILED, 'Odtwarzanie filmów niedostępne (brak libmpv)'
                return
            self.engine.load(self.slide.path, loop=self.loop)
            self.load_started = time.monotonic()
            self.state = self.LOADING

    def pump(self, rows=None):
        if self.state != self.LOADING:
            return False
        if self.engine.error:
            self.state, self.error = self.FAILED, self.engine.error
        elif self.engine.first_frame_ready:
            self.state = self.READY
        elif time.monotonic() - self.load_started > 15:
            self.state, self.error = self.FAILED, 'Film nie wystartował w ciągu 15 s'
        if self.failed:
            log.error('%s (materiał %s)', self.error, self.slide.id)
        return False

    def release(self):
        # PENDING: plik nie był ładowany — dekoder może właśnie odtwarzać inny slajd z tym samym plikiem
        if self.state != self.PENDING and self.engine is not None and self.engine.loaded_path == self.slide.path:
            self.engine.stop()


# ---------------------------------------------------------------------------
# Odtwarzacz
# ---------------------------------------------------------------------------

class Player:
    def __init__(self, cfg, syncer, initial_playlist):
        from .gl import Framebuffer, Renderer
        from .media import ImageLoader, create_video_engine
        from .playlist import Playlist

        self.cfg = cfg
        self.syncer = syncer
        self.pygame, self.width, self.height = init_display(cfg)
        self.renderer = Renderer(self.width, self.height)
        self.pool = TexturePool(self.width, self.height)
        self.loader = ImageLoader(self.width, self.height, cfg.fit)
        self.engine = create_video_engine(cfg, self.width, self.height)
        self.out_fb = Framebuffer(self.width, self.height) if self.engine else None  # zamrożona klatka filmu
        self.in_fb = Framebuffer(self.width, self.height) if self.engine else None   # film wchodzący
        self.notifier = SystemdNotifier()

        self.playlist = initial_playlist or Playlist()
        self.had_content = bool(self.playlist.slides)
        self.current = None          # Visual na ekranie
        self.next = None             # Visual w przygotowaniu
        self.index = -1              # pozycja bieżącego slajdu w playliście
        self.deadline = None         # kiedy kończy się bieżący slajd (monotonic)
        self.started_at = 0.0
        self.transition = None       # słownik z danymi trwającego przejścia
        self.current_ended = False   # bieżący film dobiegł końca (zapamiętane — dekoder może już ładować kolejny)
        self.out_frozen = False      # ostatnia klatka bieżącego filmu jest już w out_fb
        self.redraw = True
        self.status_texture = None
        self.status_text = None
        self.capture_count = 0
        self.errors = []
        self.running = True
        self.exit_code = 0   # EXIT_STOPPED_BY_USER = wyłączony z klawiatury (systemd nie wznawia)

    # --- stan dla raportu do panelu ---

    def state_for_report(self):
        errs = [e for e in [self.syncer.last_error] + self.errors[-5:] if e]
        return f'{self.width}x{self.height}', '\n'.join(errs)

    # --- playlista ---

    def make_visual(self, slide):
        if slide.kind == 'video':
            return VideoVisual(slide, self.engine)
        return ImageVisual(slide, self.loader, self.pool)

    def following_index(self, start):
        slides = self.playlist.slides
        if not slides:
            return None
        return (start + 1) % len(slides)

    def apply_playlist(self, playlist):
        old_current_id = self.current.slide.id if self.current else None
        self.playlist = playlist
        if playlist.slides:
            self.had_content = True
        pos = playlist.index_of(old_current_id) if old_current_id is not None else None
        if self.current is not None and pos is None:
            # Bieżący materiał zniknął (usunięty, wygasł, harmonogram się skończył) — kończymy go teraz
            log.info('Bieżący materiał %s nie jest już w playliście — przejście do nowej', old_current_id)
            self.deadline = time.monotonic()
            self.index = -1
        else:
            self.index = pos if pos is not None else -1
        # Następny slajd mógł się zmienić — przygotuj właściwy
        wanted = self.following_index(self.index)
        wanted_id = playlist.slides[wanted].id if wanted is not None else None
        if self.next is not None and (self.next.slide.id != wanted_id
                                      or self.next.slide.path != playlist.slides[wanted].path):
            self.cancel_next()
        if self.current is not None and pos is not None:
            self.current.slide = playlist.slides[pos]  # np. zmieniony czas wyświetlania
            self._set_deadline(self.started_at)
        self.redraw = True

    def cancel_next(self):
        if self.next is not None:
            self.next.release()
            self.next = None

    def ensure_next(self):
        """Wybiera i zaczyna przygotowywać następny slajd."""
        if self.next is not None or not self.playlist.slides:
            return
        idx = self.following_index(self.index)
        slide = self.playlist.slides[idx]
        if (self.current is not None and len(self.playlist.slides) == 1
                and self.current.slide.id == slide.id):
            # Jeden materiał w playliście: obraz zostaje na ekranie, film zaczyna się od nowa
            if slide.kind == 'image':
                return
        visual = self.make_visual(slide)
        visual.index = idx
        self.next = visual
        # Film można załadować tylko, gdy dekoder jest wolny (bieżący slajd nie jest filmem)
        if slide.kind == 'image' or not isinstance(self.current, VideoVisual):
            visual.prepare()

    # --- czas trwania slajdu ---

    def _set_deadline(self, started):
        slide = self.current.slide
        if slide.kind == 'video' and slide.plays_to_end:
            self.deadline = started + slide.media_duration + 10.0  # zabezpieczenie; normalnie koniec pliku
        else:
            self.deadline = started + slide.duration

    def current_finished(self, now):
        if self.current is None or self.current_ended:
            return True
        if isinstance(self.current, VideoVisual) and self.current.slide.plays_to_end and self.engine:
            if self.engine.loaded_path == self.current.slide.path and self.engine.ended:
                self.current_ended = True
                return True
        if now >= self.deadline:
            self.current_ended = True
        return self.current_ended

    def freeze_current_video(self):
        """Zapisz bieżącą klatkę filmu w out_fb (zanim dekoder przejmie kolejny plik)."""
        if not self.out_frozen and isinstance(self.current, VideoVisual) and self.engine:
            self.engine.render(self.out_fb.id)
            self.out_frozen = True

    # --- przejście ---

    def start_transition(self, now):
        from .transitions import duration_for
        outgoing = self.current
        incoming = self.next
        out_texture = None
        if isinstance(outgoing, ImageVisual):
            out_texture = outgoing.texture
        elif isinstance(outgoing, VideoVisual) and self.engine:
            # Ostatnia klatka filmu zostaje w teksturze (dekoder przejmie następny materiał)
            self.freeze_current_video()
            out_texture = self.out_fb.texture
        kind = self.playlist.transition
        if outgoing is not None and outgoing.slide.id == incoming.slide.id:
            kind = 'none'  # ten sam materiał (jeden film w pętli) — bez animacji
        self.transition = {
            'start': now, 'duration': duration_for(kind, self.cfg.transition_duration), 'kind': kind,
            'out': outgoing, 'out_texture': out_texture, 'in': incoming,
            'frames': 0, 'worst': 0.0, 'last': now, 'captured': False,
        }
        if isinstance(incoming, VideoVisual):
            self.engine.start()
        self.syncer.request_check()   # przy każdym przejściu sprawdzamy zmiany w panelu

    def finish_transition(self, now):
        t = self.transition
        if t['out'] is not None and t['out'] is not t['in']:
            if isinstance(t['out'], ImageVisual):
                t['out'].release()
            elif isinstance(t['out'], VideoVisual) and not isinstance(t['in'], VideoVisual) and self.engine:
                self.engine.stop()  # zwolnij dekoder (kolejny film załaduje się w tle)
        self.current_ended = False
        self.out_frozen = False
        self.current = t['in']
        self.index = getattr(t['in'], 'index', 0)
        self.next = None
        self.started_at = t['start']
        self._set_deadline(self.started_at)
        if self.cfg.show_fps and t['frames']:
            log.info('Przejście %s: %d klatek, najdłuższa %.1f ms', t['kind'], t['frames'], t['worst'] * 1000)
        self.transition = None
        self.redraw = True
        self.ensure_next()

    def draw_transition(self, now):
        from .transitions import layers
        t = self.transition
        progress = 1.0 if t['duration'] <= 0 else (now - t['start']) / t['duration']
        out_layer, in_layer = layers(t['kind'], progress)
        in_visual = t['in']
        if isinstance(in_visual, VideoVisual):
            self.engine.new_frame()
            self.engine.render(self.in_fb.id)
            in_texture = self.in_fb.texture
        else:
            in_texture = in_visual.texture
        r = self.renderer
        r.begin()
        if t['out_texture'] is not None:
            r.draw(t['out_texture'], out_layer)
        r.draw(in_texture, in_layer)
        r.end()
        capture = None
        if self.cfg.capture_dir and not t['captured'] and progress >= 0.5:
            t['captured'] = True
            capture = f"transition-{t['kind']}"
        self.flip(capture=capture)
        frame_time = now - t['last']
        t['last'] = now
        t['frames'] += 1
        if t['frames'] > 1:
            t['worst'] = max(t['worst'], frame_time)
        if progress >= 1.0:
            self.finish_transition(now)

    # --- rysowanie w trakcie wyświetlania ---

    def draw_current(self):
        from .transitions import Layer
        cur = self.current
        if isinstance(cur, VideoVisual):
            if self.engine.new_frame() or self.redraw:
                self.engine.render(0)
                self.flip(video=True)
                self.redraw = False
                return True
            return False
        if self.redraw:
            self.renderer.begin()
            if cur is not None and cur.texture is not None:
                self.renderer.draw(cur.texture, Layer())
            self.renderer.end()
            self.flip(capture=f'slide-{cur.slide.id}' if cur is not None else None)
            self.redraw = False
            return True
        return False

    def draw_status(self, text):
        """Komunikat dla instalatora (tylko zanim odtwarzacz cokolwiek wyświetlił)."""
        from .gl import Texture
        from .transitions import Layer
        if text != self.status_text:
            pygame = self.pygame
            surface = pygame.Surface((self.width, self.height))
            surface.fill((0, 0, 0))
            font = pygame.font.Font(None, max(24, self.height // 28))
            small = pygame.font.Font(None, max(18, self.height // 48))
            lines = text.split('\n')
            y = self.height // 2 - font.get_height()
            for i, line in enumerate(lines):
                f = font if i == 0 else small
                img = f.render(line, True, (230, 230, 230) if i == 0 else (150, 150, 150))
                surface.blit(img, ((self.width - img.get_width()) // 2, y))
                y += int(f.get_height() * 1.5)
            if self.status_texture is None:
                self.status_texture = Texture(self.width, self.height, flip_y=True)
            from .gl import ProgressiveUpload
            ProgressiveUpload(self.status_texture, pygame.image.tobytes(surface, 'RGB')
                              if hasattr(pygame.image, 'tobytes') else pygame.image.tostring(surface, 'RGB')).finish()
            self.status_text = text
            self.redraw = True
        if self.redraw:
            self.renderer.begin()
            self.renderer.draw(self.status_texture, Layer())
            self.renderer.end()
            self.flip(capture='status')
            self.redraw = False

    def flip(self, video=False, capture=None):
        if capture and self.cfg.capture_dir:
            self.capture(capture)  # przed zamianą buforów — po niej tylny bufor ma poprzednią klatkę
        self.pygame.display.flip()
        if self.engine is not None and (video or self.transition):
            self.engine.report_swap()

    def capture(self, name):
        from PIL import Image
        data = self.renderer.read_pixels()
        img = Image.frombytes('RGBA', (self.width, self.height), data).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        os.makedirs(self.cfg.capture_dir, exist_ok=True)
        self.capture_count += 1
        img.convert('RGB').save(os.path.join(self.cfg.capture_dir, f'{self.capture_count:03d}-{name}.png'))

    # --- główna pętla ---

    def handle_events(self):
        pygame = self.pygame
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                self.running = False
            elif event.type == pygame.KEYDOWN and event.key == pygame.K_q and event.mod & pygame.KMOD_CTRL:
                # Ctrl+Q — wyłączenie odtwarzacza do restartu Pi i powrót do ekranu logowania
                log.info('Ctrl+Q — odtwarzacz wyłączony z klawiatury')
                self.exit_code = EXIT_STOPPED_BY_USER
                self.running = False
            elif event.type == pygame.KEYDOWN and event.key in (pygame.K_ESCAPE, pygame.K_q):
                self.running = False   # systemd uruchomi odtwarzacz ponownie po 3 s
            elif event.type in (pygame.VIDEOEXPOSE, getattr(pygame, 'WINDOWEXPOSED', -1)):
                self.redraw = True

    def step(self, now):
        # 1. Nowa playlista z panelu — podmiana poza przejściem
        if self.transition is None:
            fresh = self.syncer.take_ready()
            if fresh is not None:
                self.apply_playlist(fresh)

        # 2. Brak materiałów
        if not self.playlist.slides and self.current is None and self.transition is None:
            if not self.had_content:
                self.draw_status(self.status_message())
            return False

        # 3. Przygotowanie następnego slajdu
        self.ensure_next()
        nxt = self.next
        if nxt is not None and nxt.state == Visual.PENDING and isinstance(self.current, VideoVisual) \
                and self.engine and self.current_finished(now):
            # Bieżący film się skończył: zamroź ostatnią klatkę i załaduj kolejny film do dekodera
            self.freeze_current_video()
            nxt.prepare()
        # Gdy gra film, wgrywamy kolejny obraz najwyżej jednym pasem na klatkę filmu (bez przycięć)
        video_playing = isinstance(self.current, VideoVisual) and self.transition is None \
            and not self.current_finished(now)
        did_gpu_work = nxt.pump() if nxt is not None and not video_playing else False

        # 4. Przejście w toku
        if self.transition is not None:
            self.draw_transition(now)
            return True

        # 5. Koniec slajdu → przejście (jeśli następny gotowy)
        if self.current_finished(now) and nxt is not None:
            if nxt.failed:
                self.errors = (self.errors + [nxt.error])[-20:]
                self.index = getattr(nxt, 'index', self.index)  # pomiń wadliwy materiał
                self.cancel_next()
                if self.current is None and len(self.playlist.slides) == 1:
                    return False
                return did_gpu_work
            if nxt.state == Visual.LOADING and self.current is None and isinstance(nxt, ImageVisual):
                nxt.finish()  # pierwszy slajd — ekran i tak jest pusty
            if nxt.ready:
                self.start_transition(now)
                self.draw_transition(now)
                return True
        elif self.current is not None and self.current_finished(now) and nxt is None:
            # Jeden obraz w playliście — zostaje na ekranie; sprawdzaj zmiany co jego „przejście”
            self.syncer.request_check()
            self.started_at = now
            self.current_ended = False
            self._set_deadline(now)

        # 6. Zwykłe wyświetlanie
        drew = self.draw_current() if self.current is not None else False
        if video_playing and drew and nxt is not None:
            did_gpu_work = nxt.pump()
        return drew or did_gpu_work

    def status_message(self):
        if self.syncer.last_error:
            return f'{self.syncer.last_error[:120]}\n{self.cfg.server_url} · stoisko {self.cfg.stand_id}'
        if self.syncer.ever_connected:
            return f'Brak materiałów do wyświetlenia\nStoisko {self.cfg.stand_id} · dodaj materiały w panelu Inter Ads'
        return f'Łączenie z serwerem…\n{self.cfg.server_url}'

    def run(self):
        self.notifier.notify('READY=1')
        started = time.monotonic()
        while self.running:
            now = time.monotonic()
            self.handle_events()
            busy = self.step(now)
            self.notifier.ping(now)
            if self.cfg.exit_after and now - started > self.cfg.exit_after:
                break
            if not busy:
                time.sleep(0.004)   # nic do narysowania — nie zajmuj procesora
        self.shutdown()

    def shutdown(self):
        self.notifier.notify('STOPPING=1')
        self.loader.shutdown()
        if self.engine is not None:
            self.engine.shutdown()
        self.pygame.quit()
