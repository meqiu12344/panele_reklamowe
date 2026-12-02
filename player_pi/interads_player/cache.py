"""
Pamięć podręczna materiałów na dysku Pi.

- Pliki pobierane raz, odtwarzane lokalnie (brak doczytywania z sieci w trakcie emisji).
- Zapis atomowy (plik .part → rename), więc odcięcie prądu nie zostawi uszkodzonego materiału.
- manifest.json z ostatnią playlistą — po restarcie bez internetu odtwarzacz od razu gra.
"""
import hashlib
import json
import logging
import os
import shutil
from pathlib import Path
from urllib.parse import urlparse

from .playlist import Playlist

log = logging.getLogger(__name__)

MIN_FREE_BYTES = 500 * 1024 * 1024  # nie zapełniaj karty do zera


class CacheError(Exception):
    pass


class MediaCache:
    def __init__(self, root, api):
        self.root = Path(root)
        self.media_dir = self.root / 'media'
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / 'manifest.json'
        self.api = api
        # Pozostałości po przerwanych pobraniach
        for part in self.media_dir.glob('*.part'):
            part.unlink(missing_ok=True)

    def path_for(self, slide):
        ext = os.path.splitext(urlparse(slide.url).path)[1].lower() or ('.mp4' if slide.kind == 'video' else '.jpg')
        digest = hashlib.sha1(slide.url.encode()).hexdigest()[:16]
        return self.media_dir / f'{slide.id}-{digest}{ext}'

    def has(self, slide):
        path = self.path_for(slide)
        return path.exists() and path.stat().st_size > 0

    def fetch(self, slide):
        """Zwraca ścieżkę do pliku (pobiera go, jeśli trzeba)."""
        path = self.path_for(slide)
        if self.has(slide):
            return path
        if shutil.disk_usage(self.media_dir).free < MIN_FREE_BYTES:
            self.cleanup(keep=set())  # spróbuj zwolnić miejsce po starych materiałach
            if shutil.disk_usage(self.media_dir).free < MIN_FREE_BYTES:
                raise CacheError('Za mało miejsca na dysku')
        tmp = path.with_name(path.name + '.part')
        try:
            with open(tmp, 'wb') as fh:
                size = self.api.download(slide.url, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        log.info('Pobrano materiał %s (%.1f MB)', slide.id, size / 1024 / 1024)
        return path

    # --- manifest ---

    def save_manifest(self, playlist):
        tmp = self.manifest_path.with_suffix('.tmp')
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(playlist.to_dict(), fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.manifest_path)

    def load_manifest(self):
        """Ostatnia zapisana playlista — tylko z materiałami, które faktycznie są na dysku."""
        try:
            with open(self.manifest_path, encoding='utf-8') as fh:
                playlist = Playlist.from_dict(json.load(fh))
        except FileNotFoundError:
            return None
        except (ValueError, TypeError, KeyError) as exc:
            log.warning('Uszkodzony manifest pamięci podręcznej: %s', exc)
            return None
        playlist.slides = [s.with_path(str(self.path_for(s))) for s in playlist.slides if self.has(s)]
        return playlist

    def cleanup(self, keep):
        """Usuwa pliki, których nie ma w żadnej z podanych playlist (zbiór ścieżek do zachowania)."""
        keep = {str(Path(p)) for p in keep}
        removed = 0
        for path in self.media_dir.iterdir():
            if path.suffix == '.part' or str(path) in keep:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                log.warning('Nie udało się usunąć %s: %s', path, exc)
        if removed:
            log.info('Usunięto nieużywane materiały: %d', removed)
