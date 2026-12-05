# Inter Ads Player — Raspberry Pi 4B / ekrany 4K

Natywny odtwarzacz karuzeli reklam. Zastępuje odtwarzacz w przeglądarce na urządzeniach Raspberry Pi.

## Jak działa

```
 panel Inter Ads ──API──▶ synchronizacja (wątek) ──▶ pamięć podręczna na dysku
                                                          │
            ekran 4K ◀── OpenGL: przejścia ◀── mpv (HEVC, sprzętowo) / obrazy (Pillow)
```

- **Filmy** dekoduje sprzętowo mpv (HEVC/H.265 do 4K60 — jedyny format 4K, który Pi 4B dekoduje sprzętowo).
  Klatki trafiają do tekstury OpenGL, więc przejścia działają także między filmami.
- **Obrazy** są dekodowane i skalowane w tle, a na GPU wgrywane pasami — bez przycięć trwającego filmu.
- **Przejścia** z panelu (przenikanie, przesunięcie, powiększenie, obrót, brak) liczone na GPU,
  z tą samą krzywą czasu co odtwarzacz w przeglądarce.
- **Zmiany w panelu** są sprawdzane przy każdym przejściu karuzeli, w chwili zmiany z harmonogramu
  (`next_change_at`) i zapasowo co minutę. Nowa playlista wchodzi przy najbliższym przejściu; materiał
  usunięty z panelu znika od razu.
- **Bez internetu** odtwarzacz gra ostatnią playlistę z dysku (także po restarcie).
- **Panel** widzi, że ekran działa (heartbeat co 30 s — kropka „online” przy stoisku).
- **Watchdog**: zawieszenie programu → restart usługi; zawieszenie systemu → restart Pi.

Serwer przygotowuje dla Pi osobne wersje plików (`uhd_url` w API): filmy HEVC 4K w mp4, obrazy JPEG 4K.
Nowe filmy dostają tę wersję w tle zaraz po wysyłce. Dla filmów wgranych wcześniej uruchom raz na serwerze:

```
python manage.py prepare_video_versions
```

## Sprzęt

- Raspberry Pi 4B (zalecane 4 GB RAM; minimum 2 GB), **oryginalny zasilacz 5 V / 3 A**
- **Chłodzenie aktywne** (radiator + wentylator) — przegrzane Pi zwalnia i klatkuje
- Dysk: SSD na USB 3 albo karta A2 (filmy 4K to setki MB)
- Kabel **micro-HDMI → HDMI 2.0** w porcie **HDMI0** (bliżej zasilania), najlepiej Ethernet zamiast Wi-Fi

## Instalacja

1. Nagraj **Raspberry Pi OS Lite (64-bit)** przez Raspberry Pi Imager (ustaw tam Wi-Fi/SSH i strefę czasową).
2. W panelu załóż konto typu **Odtwarzacz** przypisane do stoiska (admin → Użytkownicy) i zaloguj się nim raz,
   żeby zobaczyć token.
3. Na Pi:

```bash
git clone <repozytorium> && cd zarzadzanie_reklamami/player_pi
sudo ./install.sh --url https://twoj-panel.up.railway.app --token TOKEN --stand 3
sudo reboot
```

Po restarcie Pi od razu uruchamia odtwarzacz na pełnym ekranie.

Instalator:
- instaluje pakiety i aplikację do `/opt/interads-player`;
- tworzy konfigurację `/etc/interads-player/config.toml`;
- ustawia ekran 4K @ 60 Hz, więcej pamięci dla dekodera (`cma-512`), brak wygaszania, watchdog i start bez pulpitu.

Kopie oryginalnych plików startowych zostają jako `config.txt.przed-interads` i `cmdline.txt.przed-interads`.

**Aktualizacja:** `git pull && sudo ./install.sh && sudo systemctl restart interads-player`.

## Sprawdzenie po instalacji

```bash
journalctl -u interads-player -f
```

Szukaj w logu:
- `Ekran 3840x2160 (KMSDRM, GLES)` — pełna rozdzielczość;
- `Dekodowanie sprzętowe: drm …` (albo `v4l2m2m…`) — **najważniejsze**. Ostrzeżenie „dekodowany PROGRAMOWO”
  oznacza, że film 4K będzie klatkował: sprawdź, czy serwer wysyła wersję HEVC (`vc_h265` w adresie) i spróbuj
  `hwdec = "drm"` w konfiguracji;
- przy `show_fps = true`: `Przejście fade: 48 klatek, najdłuższa 18.0 ms` — przy 60 Hz klatka trwa ~16,7 ms;
  stałe wartości > 30 ms oznaczają, że warto przejść na 30 Hz (`sudo ./install.sh --refresh 30`).

## Wyłączenie odtwarzacza

- **Ctrl+Q** na klawiaturze podłączonej do Pi — odtwarzacz się wyłącza, a na ekranie pojawia się logowanie.
  Po restarcie Pi odtwarzacz znowu startuje sam.
- **Esc** albo **Q** — tylko ponowne uruchomienie odtwarzacza (wraca po ~3 s).
- Przez SSH: `sudo systemctl stop interads-player` (do restartu) albo
  `sudo systemctl disable --now interads-player` (na stałe; włączenie: `enable --now`).

## Konfiguracja

Wszystkie opcje z opisami: [`config.example.toml`](config.example.toml). Każdą można też nadpisać zmienną
środowiskową, np. `INTERADS_STAND_ID=4`.

## Rozwój i testy na komputerze

Odtwarzacz działa też w oknie na macOS/Linuksie (bez libmpv filmy są pomijane):

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Python 3.13+: pygame-ce zamiast pygame
PYTHONPATH=. .venv/bin/python -m interads_player --config moj-config.toml --windowed 1280x720 --show-fps
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests
```

## Ograniczenia (świadome)

- Jeden dekoder: przy przejściu **film → film** ostatnia klatka poprzedniego filmu jest zatrzymywana na ułamek
  sekundy, zanim wystartuje kolejny (dwa filmy 4K naraz przekraczają możliwości Pi 4B).
- Harmonogramy liczy serwer — bez internetu zmiany z harmonogramu nie wejdą, dopóki połączenie nie wróci
  (odtwarzacz gra wtedy ostatnią znaną playlistę).
- Głębia 10-bit/HDR nie jest obsługiwana świadomie — Cloudinary generuje 8-bit HEVC, co Pi dekoduje najpewniej.
