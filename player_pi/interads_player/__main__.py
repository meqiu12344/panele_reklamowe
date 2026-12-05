"""
Uruchomienie:  python -m interads_player [--config ŚCIEŻKA] [--windowed 1280x720]
"""
import argparse
import logging
import sys

from . import VERSION
from .config import ConfigError, load_config


def parse_args(argv):
    parser = argparse.ArgumentParser(prog='interads-player', description='Odtwarzacz reklam Inter Ads')
    parser.add_argument('--config', help='plik konfiguracyjny TOML (domyślnie /etc/interads-player/config.toml)')
    parser.add_argument('--windowed', help='okno zamiast pełnego ekranu, np. 1280x720')
    parser.add_argument('--cache-dir', help='katalog pamięci podręcznej')
    parser.add_argument('--show-fps', action='store_true', default=None, help='loguj płynność przejść')
    parser.add_argument('--log-level', help='DEBUG / INFO / WARNING')
    parser.add_argument('--capture-dir', help=argparse.SUPPRESS)       # testy: zrzuty ekranu
    parser.add_argument('--exit-after', type=float, help=argparse.SUPPRESS)
    parser.add_argument('--version', action='version', version=f'%(prog)s {VERSION}')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        cfg = load_config(args.config, overrides={
            'windowed': args.windowed, 'cache_dir': args.cache_dir, 'show_fps': args.show_fps,
            'log_level': args.log_level, 'capture_dir': args.capture_dir, 'exit_after': args.exit_after,
        })
    except ConfigError as exc:
        print(f'Błąd konfiguracji: {exc}', file=sys.stderr)
        return 2

    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO),
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    log = logging.getLogger('interads_player')
    log.info('Inter Ads Player %s — stoisko %s, serwer %s', VERSION, cfg.stand_id, cfg.server_url)

    from .api import ApiClient
    from .cache import MediaCache
    from .sync import StatusReporter, Syncer

    api = ApiClient(cfg)
    cache = MediaCache(cfg.cache_dir, api)
    initial = cache.load_manifest()
    if initial and initial.slides:
        log.info('Start z pamięci podręcznej: %d slajdów (działa bez internetu)', len(initial.slides))

    syncer = Syncer(cfg, api, cache, initial=initial)
    syncer.start()
    syncer.request_check()

    from .app import Player
    player = Player(cfg, syncer, initial)
    reporter = StatusReporter(cfg, api, player.state_for_report)
    reporter.start()
    try:
        player.run()
    except KeyboardInterrupt:
        pass
    finally:
        syncer.stop()
        reporter.stop()
    return player.exit_code


if __name__ == '__main__':
    sys.exit(main())
