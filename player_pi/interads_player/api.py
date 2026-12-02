"""Klient API panelu Inter Ads (te same endpointy, z których korzysta odtwarzacz w przeglądarce)."""
import logging

import requests

from . import VERSION

log = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ApiClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers.update({
            'Authorization': f'Token {cfg.token}',
            'User-Agent': f'InterAdsPlayer/{VERSION} (Raspberry Pi)',
            'Accept': 'application/json',
        })

    def fetch_playlist(self):
        """Aktualna playlista stoiska (z uwzględnieniem harmonogramów — liczy ją serwer)."""
        url = f'{self.cfg.api_base}/stand/{self.cfg.stand_id}/'
        try:
            res = self.session.get(url, timeout=self.cfg.request_timeout)
        except requests.Timeout as exc:
            raise ApiError('Serwer nie odpowiada (przekroczony czas oczekiwania)') from exc
        except requests.ConnectionError as exc:
            raise ApiError('Brak połączenia z serwerem (sprawdź sieć i adres serwera)') from exc
        except requests.RequestException as exc:
            raise ApiError(f'Błąd połączenia: {type(exc).__name__}') from exc
        if res.status_code in (401, 403):
            raise ApiError('Serwer odrzucił token odtwarzacza (sprawdź token i przypisane stoisko)', res.status_code)
        if res.status_code == 404:
            raise ApiError(f'Stoisko {self.cfg.stand_id} nie istnieje', 404)
        if res.status_code != 200:
            raise ApiError(f'Błąd serwera ({res.status_code})', res.status_code)
        try:
            return res.json()
        except ValueError as exc:
            raise ApiError('Nieprawidłowa odpowiedź serwera') from exc

    def report_status(self, screen_resolution, errors=''):
        """Heartbeat — panel pokazuje dzięki temu, że ekran działa."""
        try:
            self.session.post(f'{self.cfg.api_base}/player/status/', timeout=self.cfg.request_timeout, json={
                'screen_resolution': screen_resolution,
                'version': f'pi-{VERSION}',
                'errors': errors[-2000:],
            })
        except requests.RequestException as exc:
            log.debug('Nie udało się wysłać statusu: %s', exc)

    def download(self, url, dest_fh, chunk_size=1024 * 1024):
        """Pobiera plik strumieniowo do otwartego pliku. Zwraca liczbę bajtów."""
        # Pliki z Cloudinary są publiczne — bez nagłówka z tokenem
        with requests.get(url, stream=True, timeout=(self.cfg.request_timeout, 120),
                          headers={'User-Agent': self.session.headers['User-Agent']}) as res:
            if res.status_code != 200:
                raise ApiError(f'Pobieranie nie powiodło się ({res.status_code})', res.status_code)
            expected = int(res.headers.get('Content-Length') or 0)
            written = 0
            for chunk in res.iter_content(chunk_size=chunk_size):
                if chunk:
                    dest_fh.write(chunk)
                    written += len(chunk)
            if expected and written != expected:
                raise ApiError(f'Niekompletny plik ({written} z {expected} bajtów)')
            return written
