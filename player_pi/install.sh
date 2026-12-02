#!/usr/bin/env bash
# Instalacja odtwarzacza Inter Ads na Raspberry Pi 4B (Raspberry Pi OS Lite 64-bit, Bookworm).
#
#   sudo ./install.sh                                    # instalacja / aktualizacja
#   sudo ./install.sh --url https://... --token ABC --stand 3   # od razu z konfiguracją
#   sudo ./install.sh --refresh 30                       # ekran 4K @ 30 Hz zamiast 60 Hz
#
# Skrypt można uruchamiać wielokrotnie (aktualizacja kodu nie nadpisuje konfiguracji).
set -euo pipefail

APP_DIR=/opt/interads-player
CONF_DIR=/etc/interads-player
CACHE_DIR=/var/lib/interads-player
SERVICE=interads-player
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
URL="" TOKEN="" STAND="" REFRESH=60

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url) URL="$2"; shift 2 ;;
    --token) TOKEN="$2"; shift 2 ;;
    --stand) STAND="$2"; shift 2 ;;
    --refresh) REFRESH="$2"; shift 2 ;;
    *) echo "Nieznana opcja: $1"; exit 1 ;;
  esac
done

[[ $EUID -eq 0 ]] || { echo "Uruchom przez sudo: sudo $0"; exit 1; }
[[ "$REFRESH" == "60" || "$REFRESH" == "30" ]] || { echo "--refresh musi być 60 albo 30"; exit 1; }

step() { echo -e "\n\033[1;34m==> $*\033[0m"; }

step "Pakiety systemowe"
apt-get update
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pygame python3-opengl python3-pil python3-requests \
  libmpv2 mpv libgles2 libegl1 fonts-dejavu-core

step "Użytkownik i katalogi"
id interads &>/dev/null || useradd --system --create-home --home-dir /home/interads --shell /usr/sbin/nologin interads
usermod -aG video,render,input,audio,tty interads
install -d -o root -g root -m 755 "$APP_DIR"
install -d -o root -g interads -m 750 "$CONF_DIR"
install -d -o interads -g interads -m 755 "$CACHE_DIR"

step "Aplikacja"
rm -rf "$APP_DIR/interads_player"
cp -r "$SRC_DIR/interads_player" "$APP_DIR/"
# venv z pakietami systemowymi (pygame z apt ma obsługę KMS/DRM bez pulpitu)
[[ -d "$APP_DIR/venv" ]] || python3 -m venv --system-site-packages "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --quiet --upgrade "python-mpv>=1.0,<2"

step "Konfiguracja"
CONF="$CONF_DIR/config.toml"
if [[ ! -f "$CONF" ]]; then
  cp "$SRC_DIR/config.example.toml" "$CONF"
fi
[[ -n "$URL" ]] && sed -i "s|^url = .*|url = \"$URL\"|" "$CONF"
[[ -n "$TOKEN" ]] && sed -i "s|^token = .*|token = \"$TOKEN\"|" "$CONF"
[[ -n "$STAND" ]] && sed -i "s|^stand_id = .*|stand_id = $STAND|" "$CONF"
chown root:interads "$CONF"
chmod 640 "$CONF"   # zawiera token — tylko do odczytu dla odtwarzacza

step "Ekran 4K, pamięć dla dekodera, bez wygaszania"
BOOT=/boot/firmware; [[ -d $BOOT ]] || BOOT=/boot
CFG="$BOOT/config.txt"; CMD="$BOOT/cmdline.txt"
cp -n "$CFG" "$CFG.przed-interads" || true
cp -n "$CMD" "$CMD.przed-interads" || true
# Więcej pamięci CMA: dekoder HEVC 4K + bufory obrazu 4K (domyślne 64 MB to za mało)
if grep -q '^dtoverlay=vc4-kms-v3d' "$CFG"; then
  sed -i 's/^dtoverlay=vc4-kms-v3d.*/dtoverlay=vc4-kms-v3d,cma-512/' "$CFG"
else
  echo 'dtoverlay=vc4-kms-v3d,cma-512' >> "$CFG"
fi
grep -q '^hdmi_enable_4kp60=1' "$CFG" || echo 'hdmi_enable_4kp60=1' >> "$CFG"
grep -q '^disable_overscan=1' "$CFG" || echo 'disable_overscan=1' >> "$CFG"
# Linia poleceń jądra: tryb 4K, brak wygaszania konsoli, brak kursora i logo
LINE="$(head -n1 "$CMD")"
LINE="$(echo "$LINE" | sed -E 's/ ?video=HDMI-A-1:[^ ]*//; s/ ?consoleblank=[^ ]*//; s/ ?vt.global_cursor_default=[^ ]*//; s/ ?logo.nologo//')"
echo "$LINE video=HDMI-A-1:3840x2160@$REFRESH consoleblank=0 vt.global_cursor_default=0 logo.nologo" > "$CMD"

step "Watchdog sprzętowy (restart Pi, gdy system się zawiesi)"
install -d /etc/systemd/system.conf.d
cat > /etc/systemd/system.conf.d/interads-watchdog.conf <<'EOF'
[Manager]
RuntimeWatchdogSec=15
EOF

step "Usługa systemd"
install -m 644 "$SRC_DIR/systemd/$SERVICE.service" /etc/systemd/system/
# Start bez pulpitu (konsola) — odtwarzacz rysuje prosto na ekranie przez KMS/DRM
if command -v raspi-config &>/dev/null; then raspi-config nonint do_boot_behaviour B1 || true; fi
systemctl disable getty@tty1.service 2>/dev/null || true
systemctl daemon-reload
systemctl enable "$SERVICE"

echo
if grep -q 'WKLEJ_TUTAJ_TOKEN' "$CONF"; then
  echo "Uzupełnij konfigurację:  sudo nano $CONF   (adres serwera, token, numer stoiska)"
  echo "Potem uruchom ponownie:  sudo reboot"
else
  echo "Gotowe. Uruchom ponownie Raspberry Pi:  sudo reboot"
fi
echo "Podgląd logów:            journalctl -u $SERVICE -f"
