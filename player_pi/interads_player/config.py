"""
Konfiguracja odtwarzacza: plik TOML (domyślnie /etc/interads-player/config.toml)
z możliwością nadpisania zmiennymi środowiskowymi INTERADS_*.
"""
import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

DEFAULT_CONFIG_PATH = '/etc/interads-player/config.toml'


class ConfigError(Exception):
    pass


@dataclass
class Config:
    # --- serwer ---
    server_url: str = ''
    token: str = ''
    stand_id: int = 0

    # --- odtwarzanie ---
    cache_dir: str = '/var/lib/interads-player'
    fit: str = 'cover'                # 'cover' (wypełnij ekran, jak odtwarzacz w przeglądarce) | 'contain'
    transition_duration: float = 0.8  # sekundy, tak jak w odtwarzaczu webowym
    audio: bool = False
    hwdec: str = 'auto'               # dekodowanie sprzętowe mpv: auto | drm | drm-copy | v4l2m2m-copy | no
    gl_api: str = 'auto'              # 'gles' | 'gl' | 'auto' (Linux: GLES, macOS/Windows: GL)

    # --- synchronizacja ---
    poll_interval: int = 60           # zapasowe sprawdzanie zmian (s), poza sprawdzaniem przy każdym przejściu
    status_interval: int = 30         # co ile sekund raportować stan odtwarzacza do panelu
    request_timeout: int = 15

    # --- ekran / diagnostyka ---
    windowed: str = ''                # np. "1280x720" — okno zamiast pełnego ekranu (do testów)
    show_fps: bool = False
    log_level: str = 'INFO'

    # Opcje tylko do testów (nie w pliku konfiguracyjnym)
    capture_dir: str = field(default='', repr=False)
    exit_after: float = field(default=0.0, repr=False)

    @property
    def api_base(self):
        return self.server_url.rstrip('/') + '/advertisements/api'

    @property
    def window_size(self):
        if not self.windowed:
            return None
        try:
            w, h = self.windowed.lower().split('x')
            return int(w), int(h)
        except ValueError:
            raise ConfigError(f'Nieprawidłowy rozmiar okna: {self.windowed!r} (oczekiwano np. 1280x720)')

    def validate(self):
        if not self.server_url:
            raise ConfigError('Brak adresu serwera (server.url)')
        if not self.token:
            raise ConfigError('Brak tokenu odtwarzacza (server.token)')
        if self.stand_id <= 0:
            raise ConfigError('Brak numeru stoiska (server.stand_id)')
        if self.fit not in ('cover', 'contain'):
            raise ConfigError("player.fit musi mieć wartość 'cover' albo 'contain'")
        if self.gl_api not in ('auto', 'gl', 'gles'):
            raise ConfigError("player.gl_api musi mieć wartość 'auto', 'gl' albo 'gles'")
        self.window_size  # sprawdza format


# Mapowanie sekcji pliku TOML na pola konfiguracji
_SECTIONS = {
    'server': {'url': 'server_url', 'token': 'token', 'stand_id': 'stand_id'},
    'player': {'cache_dir': 'cache_dir', 'fit': 'fit', 'transition_duration': 'transition_duration',
               'audio': 'audio', 'hwdec': 'hwdec', 'gl_api': 'gl_api'},
    'sync': {'poll_interval': 'poll_interval', 'status_interval': 'status_interval',
             'request_timeout': 'request_timeout'},
    'display': {'windowed': 'windowed', 'show_fps': 'show_fps'},
    'log': {'level': 'log_level'},
}


def _coerce(value, target_type):
    if target_type is bool and isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 'yes', 'on', 'tak')
    return target_type(value)


def load_config(path=None, overrides=None):
    cfg = Config()
    types = {f.name: type(getattr(cfg, f.name)) for f in fields(cfg)}

    path = path or os.environ.get('INTERADS_CONFIG') or DEFAULT_CONFIG_PATH
    if Path(path).exists():
        with open(path, 'rb') as fh:
            data = tomllib.load(fh)
        for section, mapping in _SECTIONS.items():
            for key, attr in mapping.items():
                if key in data.get(section, {}):
                    setattr(cfg, attr, _coerce(data[section][key], types[attr]))
    elif path != DEFAULT_CONFIG_PATH:
        raise ConfigError(f'Nie znaleziono pliku konfiguracyjnego: {path}')

    # Zmienne środowiskowe, np. INTERADS_TOKEN, INTERADS_STAND_ID, INTERADS_SERVER_URL
    for name in types:
        env = os.environ.get(f'INTERADS_{name.upper()}')
        if env is not None:
            setattr(cfg, name, _coerce(env, types[name]))

    for name, value in (overrides or {}).items():
        if value is not None:
            setattr(cfg, name, _coerce(value, types[name]))

    cfg.validate()
    return cfg
