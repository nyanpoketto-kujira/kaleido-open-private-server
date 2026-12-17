#!/usr/bin/env bash
# Kaleido Open Private Server (KOPS) — installer satu perintah.
#   curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
# Interaktif 2 bahasa (Indonesia / English). Aman dijalankan ulang (idempotent):
# config dan player.db yang sudah ada tidak ditimpa.
#
# Mode non-interaktif (untuk tes/otomasi), semua lewat env atau flag:
#   KALEIDO_LANG=id|en KALEIDO_SERVER_NAME=... KALEIDO_PUBLIC_HOST=...
#   KALEIDO_GAME_PORT=11033 KALEIDO_API_PORT=21000 KALEIDO_ADMIN_PORT=21110
#   KALEIDO_LINK=yes|no KALEIDO_INSTALL_DIR=~/kaleido-server
#   KALEIDO_RESOURCE_URL=http://nyanpo.my.id:30035/Resources
#   KALEIDO_REPO_URL=https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git
# Flag: --help --dry-run --yes --no-systemd --no-venv --force-config
set -euo pipefail

REPO_URL="${KALEIDO_REPO_URL:-https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git}"
DEFAULT_RESOURCE_URL="http://nyanpo.my.id:30035/Resources"
DRY_RUN=0; ASSUME_YES=0; USE_SYSTEMD=1; USE_VENV=1; FORCE_CONFIG=0
for arg in "$@"; do
  case "$arg" in
    --help|-h)
      cat <<'EOF'
Kaleido Open Private Server installer
  curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash

Flags: --dry-run (tampilkan rencana saja) --yes (tanpa tanya, pakai env/default)
       --no-systemd --no-venv --force-config (tulis ulang config.py)
Env:   KALEIDO_LANG=id|en KALEIDO_SERVER_NAME KALEIDO_PUBLIC_HOST
       KALEIDO_GAME_PORT KALEIDO_API_PORT KALEIDO_ADMIN_PORT
       KALEIDO_LINK=yes|no KALEIDO_INSTALL_DIR KALEIDO_RESOURCE_URL KALEIDO_REPO_URL
EOF
      exit 0 ;;
    --dry-run) DRY_RUN=1 ;;
    --yes) ASSUME_YES=1 ;;
    --no-systemd) USE_SYSTEMD=0 ;;
    --no-venv) USE_VENV=0 ;;
    --force-config) FORCE_CONFIG=1 ;;
    *) echo "Unknown flag: $arg (see --help)" >&2; exit 2 ;;
  esac
done
[ -n "${KALEIDO_LANG:-}" ] && ASSUME_YES="${KALEIDO_YES:-$ASSUME_YES}"

# --- terminal untuk prompt interaktif -----------------------------------------
# Lewat curl | bash, stdin adalah pipa script, bukan terminal. Jawaban harus
# dibaca dari /dev/tty supaya pertanyaan benar-benar muncul. Bila tidak ada
# tty sama sekali, lanjut non-interaktif dengan default + pesan jelas.
TTY_IN=""
if [ -t 0 ]; then
  TTY_IN="/dev/stdin"
elif [ "$ASSUME_YES" != 1 ] && [ -r /dev/tty ] && [ -w /dev/tty ]; then
  if exec 3</dev/tty 2>/dev/null; then TTY_IN="/dev/tty"; fi
fi
prompt_read() {
  local _v="$1" _a=""
  if [ "$TTY_IN" = "/dev/tty" ]; then IFS= read -r _a <&3 || _a=""
  else IFS= read -r _a || _a=""; fi
  printf -v "$_v" '%s' "$_a"
}
prompt_out() {
  if [ "$TTY_IN" = "/dev/tty" ]; then printf '%s' "$*" > /dev/tty
  else printf '%s' "$*"; fi
}

LANG_SEL="${KALEIDO_LANG:-}"
# --- bahasa / language -------------------------------------------------------
if [ -z "$LANG_SEL" ]; then
  if [ -n "$TTY_IN" ] && [ "$ASSUME_YES" != 1 ]; then
    prompt_out "Kaleido Open Private Server
  1) Bahasa Indonesia
  2) English
Pilih bahasa / Choose language [1]: "
    prompt_read choice
    case "$choice" in 2|en|EN|english|English) LANG_SEL=en ;; *) LANG_SEL=id ;; esac
  else
    LANG_SEL=id
  fi
fi
case "$LANG_SEL" in id|en) ;; *) echo "KALEIDO_LANG must be id or en" >&2; exit 2 ;; esac

# t "teks id" "text en"
t() { if [ "$LANG_SEL" = id ]; then printf '%s' "$1"; else printf '%s' "$2"; fi; }
say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

# ask VAR "prompt id" "prompt en" "default"
ask() {
  local var="$1" pid="$2" pen="$3" def="$4" cur="${!1:-}" ans=""
  if [ -n "$cur" ]; then return 0; fi
  if [ "$ASSUME_YES" = 1 ] || [ -z "$TTY_IN" ]; then printf -v "$var" '%s' "$def"; return 0; fi
  prompt_out "$(printf '%s [%s]: ' "$(t "$pid" "$pen")" "$def")"
  prompt_read ans
  [ -z "$ans" ] && ans="$def"
  printf -v "$var" '%s' "$ans"
}

if [ -z "$TTY_IN" ] && [ "$ASSUME_YES" != 1 ]; then
  say "$(t 'Tidak ada terminal interaktif (/dev/tty) - lanjut non-interaktif dengan nilai default/env.' 'No interactive terminal (/dev/tty) - continuing non-interactively with defaults/env.')"
fi
say ""
say "== Kaleido Open Private Server =="
say "$(t 'Installer ini mengambil source dari GitHub, menyiapkan config + admin,' 'This installer fetches the source from GitHub, sets up config + admin,')"
say "$(t 'dan memasang service. Resource in-game tidak diunduh (redirect).' 'and installs the service. In-game resources are not downloaded (redirect).')"
say ""

# --- prasyarat / prerequisites ----------------------------------------------
command -v python3 >/dev/null || die "$(t 'python3 tidak ditemukan. Pasang Python 3.11+ dulu.' 'python3 not found. Install Python 3.11+ first.')"
command -v git >/dev/null || die "$(t 'git tidak ditemukan. Pasang git dulu.' 'git not found. Install git first.')"
PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' \
  || die "$(t "Python $PYVER terlalu lama, perlu 3.11+." "Python $PYVER is too old, need 3.11+.")"
if [ "$USE_SYSTEMD" = 1 ] && ! command -v systemctl >/dev/null; then
  say "$(t 'systemctl tidak ada — lanjut tanpa systemd (jalankan manual).' 'No systemctl — continuing without systemd (run manually).')"
  USE_SYSTEMD=0
fi
say "$(t "Prasyarat OK: python3 $PYVER, git." "Prerequisites OK: python3 $PYVER, git.")"

# --- pertanyaan / questions ---------------------------------------------------
SERVER_NAME="${KALEIDO_SERVER_NAME:-}"
PUBLIC_HOST="${KALEIDO_PUBLIC_HOST:-}"
GAME_PORT="${KALEIDO_GAME_PORT:-}"
API_PORT="${KALEIDO_API_PORT:-}"
ADMIN_PORT="${KALEIDO_ADMIN_PORT:-}"
LINK="${KALEIDO_LINK:-}"
INSTALL_DIR="${KALEIDO_INSTALL_DIR:-}"
RESOURCE_URL="${KALEIDO_RESOURCE_URL:-}"

ask SERVER_NAME "Nama server" "Server name" "Kaleido"
ask PUBLIC_HOST "Domain/IP publik server ini" "Public domain/IP of this server" "127.0.0.1"
ask GAME_PORT "Port game (TCP)" "Game port (TCP)" "11033"
ask API_PORT "Port API/dispatch (HTTP)" "API/dispatch port (HTTP)" "21000"
ask ADMIN_PORT "Port admin panel" "Admin panel port" "21110"
ask LINK "Ikut Interconnection (ketemu pemain server lain)? yes/no" "Join Interconnection (meet players from other servers)? yes/no" "yes"
ask INSTALL_DIR "Folder instalasi" "Install folder" "$HOME/kaleido-server"
ask RESOURCE_URL "URL resource in-game (redirect, kosongkan = server Kaleido)" "In-game resource URL (redirect, empty = Kaleido server)" "$DEFAULT_RESOURCE_URL"
[ -z "$RESOURCE_URL" ] && RESOURCE_URL="$DEFAULT_RESOURCE_URL"
case "$LINK" in y|yes|ya|true|1) LINK=yes ;; *) LINK=no ;; esac

# --- validasi port / port validation ------------------------------------------
check_port() { # name value
  case "$2" in ''|*[!0-9]*) die "$(t "Port $1 tidak valid: $2" "Invalid $1 port: $2")" ;; esac
  if [ "$2" -lt 1024 ] || [ "$2" -gt 65535 ]; then
    die "$(t "Port $1 harus 1024-65535: $2" "$1 port must be 1024-65535: $2")"
  fi
  if [ "$DRY_RUN" != 1 ]; then
    python3 - "$2" <<'PY' || die "$(t "Port $1 ($2) sudah dipakai proses lain. Pilih port lain." "$1 port ($2) is already in use. Pick another port.")"
import socket, sys
s = socket.socket()
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
  fi
}
check_port game "$GAME_PORT"
check_port api "$API_PORT"
check_port admin "$ADMIN_PORT"
if [ "$GAME_PORT" = "$API_PORT" ] || [ "$GAME_PORT" = "$ADMIN_PORT" ] || [ "$API_PORT" = "$ADMIN_PORT" ]; then
  die "$(t 'Port game/API/admin harus berbeda.' 'Game/API/admin ports must differ.')"
fi

say ""
say "$(t 'Rencana:' 'Plan:')"
say "  $(t 'Server' 'Server')        : $SERVER_NAME @ $PUBLIC_HOST"
say "  $(t 'Port' 'Ports')          : game=$GAME_PORT api=$API_PORT admin=$ADMIN_PORT"
say "  Interconnection: $LINK"
say "  $(t 'Folder' 'Folder')        : $INSTALL_DIR"
say "  Resource       : $RESOURCE_URL $(t '(redirect, tidak diunduh)' '(redirect, not downloaded)')"
say "  Source         : $REPO_URL"
if [ "$DRY_RUN" = 1 ]; then
  say ""
  say "$(t 'Dry-run: tidak ada yang diubah.' 'Dry-run: nothing was changed.')"
  exit 0
fi

# --- clone / update dari GitHub ------------------------------------------------
if [ -d "$INSTALL_DIR/.git" ]; then
  say "$(t 'Folder sudah ada — update dari GitHub (config & data tidak disentuh).' 'Folder exists — updating from GitHub (config & data untouched).')"
  git -C "$INSTALL_DIR" pull --ff-only || say "$(t 'Pull gagal, lanjut dengan kode yang ada.' 'Pull failed, continuing with existing code.')"
elif [ -e "$INSTALL_DIR" ] && [ -n "$(ls -A "$INSTALL_DIR" 2>/dev/null)" ]; then
  die "$(t "$INSTALL_DIR sudah ada dan bukan repo git. Pilih folder lain." "$INSTALL_DIR exists and is not a git repo. Choose another folder.")"
else
  say "$(t 'Mengunduh source dari GitHub...' 'Downloading source from GitHub...')"
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# --- venv + dependensi ----------------------------------------------------------
if [ "$USE_VENV" = 1 ]; then
  [ -d venv ] || python3 -m venv venv
  ./venv/bin/pip install -q --upgrade pip
  ./venv/bin/pip install -q -r requirements-server.txt
  PYBIN="$INSTALL_DIR/venv/bin/python"
else
  PYBIN="$(command -v python3)"
fi

# --- config ---------------------------------------------------------------------
# config.py dari repo berisi setting server Kaleido; installer menulis ulang
# kunci yang relevan saja. Jalan ulang tidak menimpa config yang sudah ada
# (kecuali --force-config), supaya setting operator tidak hilang.
MARKER=".kaleido-installed"
if [ -f "$MARKER" ] && [ "$FORCE_CONFIG" != 1 ]; then
  say "$(t 'Config yang ada dipertahankan (pakai --force-config untuk menulis ulang).' 'Existing config kept (use --force-config to rewrite).')"
else
  cp config.py "config.py.bak-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
  SERVER_NAME="$SERVER_NAME" PUBLIC_HOST="$PUBLIC_HOST" GAME_PORT="$GAME_PORT" \
  API_PORT="$API_PORT" LINK="$LINK" RESOURCE_URL="$RESOURCE_URL" \
  python3 - <<'PY'
import os, re
src = open("config.py", encoding="utf-8").read()
def set_key(text, key, value_repr):
    pat = re.compile(r"^(\s*)" + key + r"\s*=.*$", re.M)
    if pat.search(text):
        return pat.sub(lambda m: f"{m.group(1)}{key} = {value_repr}", text, count=1)
    return text
link = os.environ["LINK"] == "yes"
src = set_key(src, "HTTP_PORT", os.environ["API_PORT"])
src = set_key(src, "GAME_SERVER_PORT", os.environ["GAME_PORT"])
src = set_key(src, "GAME_SERVER_GADGET_PORT", os.environ["GAME_PORT"])
src = set_key(src, "GAME_SERVER_GADGET_IP", repr(os.environ["PUBLIC_HOST"]))
src = set_key(src, "SERVER_NAME", repr(os.environ["SERVER_NAME"]))
src = set_key(src, "LINK_OTHER_SERVER", "True" if link else "False")
# Resource in-game: redirect ke resource server (default Kaleido), bukan unduh assets.
src = set_key(src, "RES_URL", repr(os.environ["RESOURCE_URL"]))
open("config.py", "w", encoding="utf-8").write(src)
print("config.py updated")
PY
  touch "$MARKER"
fi

# --- admin awal -------------------------------------------------------------------
# Panel admin (http_server/admin_web.py) membaca ~/.config/kaleido-admin.json:
# PBKDF2-HMAC-SHA256 240000 iterasi, salt 16 byte hex, field initial_password.
# Installer menulis file yang sama persis supaya password di ringkasan benar-
# benar bisa login. Bila file sudah ada, jangan ditimpa.
ADMIN_CFG="$HOME/.config/kaleido-admin.json"
ADMIN_PASS="$(ADMIN_CFG="$ADMIN_CFG" python3 - <<'PY'
import hashlib, json, os, secrets, time
path = os.environ["ADMIN_CFG"]
try:
    cfg = json.load(open(path, encoding="utf-8"))
    if cfg.get("password_hash") and cfg.get("salt"):
        print(cfg.get("initial_password") or "")
        raise SystemExit
except SystemExit:
    raise
except Exception:
    pass
password = secrets.token_urlsafe(18)
salt = secrets.token_bytes(16)
cfg = {
    "password_hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 240_000).hex(),
    "salt": salt.hex(),
    "iterations": 240_000,
    "initial_password": password,
    "created_at": int(time.time()),
}
os.makedirs(os.path.dirname(path), exist_ok=True)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, (json.dumps(cfg, indent=2) + "\n").encode())
finally:
    os.close(fd)
os.chmod(path, 0o600)
print(password)
PY
)"
if [ -n "$ADMIN_PASS" ]; then
  ADMIN_NOTE="$(t 'password admin awal - simpan sekarang, ganti setelah login pertama' 'initial admin password - save it now, change after first login')"
else
  ADMIN_PASS="$(t '(sudah diganti; pakai password admin kamu yang sekarang)' '(already changed; use your current admin password)')"
  ADMIN_NOTE="~/.config/kaleido-admin.json"
fi

# --- systemd ----------------------------------------------------------------------
SERVICE_NAME="kaleido-server"
if [ "$USE_SYSTEMD" = 1 ]; then
  UNIT_DIR="$HOME/.config/systemd/user"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/$SERVICE_NAME.service" <<EOF
[Unit]
Description=Kaleido Open Private Server ($SERVER_NAME)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
Environment=OF_ADMIN_PORT=$ADMIN_PORT
ExecStart=$PYBIN $INSTALL_DIR/main.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
  systemctl --user daemon-reload
  systemctl --user enable "$SERVICE_NAME" >/dev/null 2>&1 || true
  if systemctl --user restart "$SERVICE_NAME" 2>/dev/null; then
    say "$(t "Service $SERVICE_NAME jalan (systemd user)." "Service $SERVICE_NAME is running (systemd user).")"
  else
    say "$(t "Service terpasang tapi belum jalan. Cek: systemctl --user status $SERVICE_NAME" "Service installed but not running yet. Check: systemctl --user status $SERVICE_NAME")"
  fi
  say "$(t 'Agar tetap jalan setelah logout: loginctl enable-linger $USER' 'To keep it running after logout: loginctl enable-linger $USER')"
else
  say "$(t "Tanpa systemd. Jalankan manual: cd $INSTALL_DIR && OF_ADMIN_PORT=$ADMIN_PORT $PYBIN main.py" "No systemd. Run manually: cd $INSTALL_DIR && OF_ADMIN_PORT=$ADMIN_PORT $PYBIN main.py")"
fi

# --- ringkasan ----------------------------------------------------------------------
say ""
say "== $(t 'Selesai' 'Done') =="
say "  Dispatch (launcher): http://$PUBLIC_HOST:$API_PORT"
say "  Game gate          : $PUBLIC_HOST:$GAME_PORT"
say "  Admin panel        : http://127.0.0.1:$ADMIN_PORT  $(t '(lokal saja, tidak terbuka ke publik)' '(local only, not exposed publicly)')"
say "    $(t 'Dari komputermu, buat tunnel SSH dulu:' 'From your computer, open an SSH tunnel first:')"
say "      ssh -L $ADMIN_PORT:127.0.0.1:$ADMIN_PORT $(t 'user@server-kamu' 'user@your-server')"
say "    $(t "lalu buka http://127.0.0.1:$ADMIN_PORT di browser." "then open http://127.0.0.1:$ADMIN_PORT in your browser.")"
say "  Admin password     : $ADMIN_PASS  ($ADMIN_NOTE)"
say "  Resource           : $RESOURCE_URL"
say "    $(t 'Resource update in-game diarahkan ke resource server di atas sampai' 'In-game resource updates are redirected to the resource server above')"
say "    $(t 'client bisa dimainkan; assets besar tidak diunduh ke mesin ini.' 'until the client is playable; large assets are not downloaded here.')"
say "    $(t 'Ganti RES_URL di config.py bila hosting resource sendiri.' 'Change RES_URL in config.py if you host resources yourself.')"
say "    $(t 'Patch update server berbeda: itu update tambahan sisi server dan' 'Server patch updates are different: those are extra server-side updates')"
say "    $(t 'tanggung jawab operator server ini sendiri, bukan Kaleido.' 'and are this server operator'\''s own responsibility, not Kaleido'\''s.')"
say "  $(t 'Langkah berikutnya: arahkan launcher ke dispatch di atas, login admin, ganti password.' 'Next: point the launcher at the dispatch above, log in to admin, change the password.')"
