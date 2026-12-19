#!/usr/bin/env bash
# Kaleido Open Private Server (KOPS) — installer satu perintah.
#   curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
# Interaktif 2 bahasa (Indonesia / English). Aman dijalankan ulang (idempotent):
# config dan player.db yang sudah ada tidak ditimpa.
#
# Mode non-interaktif (untuk tes/otomasi), semua lewat env atau flag:
#   KALEIDO_LANG=id|en KALEIDO_SERVER_NAME=... KALEIDO_PUBLIC_HOST=...
#   KALEIDO_GAME_PORT=11033 KALEIDO_API_PORT=21000 KALEIDO_ADMIN_PORT=21110
#   KALEIDO_LINK=yes|no KALEIDO_LINK_MODE=active|passive
#   KALEIDO_LINK_NODE=nyanpo.my.id:11000 KALEIDO_LINK_PORT=11000
#   KALEIDO_INSTALL_DIR=~/kaleido-server
#   KALEIDO_RESOURCE_URL=http://nyanpo.my.id:30035/Resources
#   KALEIDO_DATA_URL=<url resources.zip> KALEIDO_SKIP_DATA=1 (jangan unduh data game)
#   KALEIDO_REPO_URL=https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git
# Flag: --help --dry-run --yes --no-systemd --no-venv --force-config
set -euo pipefail

REPO_URL="${KALEIDO_REPO_URL:-https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git}"
DEFAULT_RESOURCE_URL="http://nyanpo.my.id:30035/Resources"
DEFAULT_LINK_NODE="nyanpo.my.id:11000"
# Data game server (resources/data + swirlnoisetexture) tidak ada di repo
# (di-gitignore). Sumber resmi upstream: resources.zip di rilis byzp/of-ps.
DEFAULT_DATA_URL="https://github.com/byzp/of-ps/releases/download/v4.0/resources.zip"
DATA_URL="${KALEIDO_DATA_URL:-$DEFAULT_DATA_URL}"
SKIP_DATA="${KALEIDO_SKIP_DATA:-0}"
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
       KALEIDO_LINK=yes|no KALEIDO_LINK_MODE=active|passive
       KALEIDO_LINK_NODE=host:port KALEIDO_LINK_PORT=11000
       KALEIDO_INSTALL_DIR KALEIDO_RESOURCE_URL KALEIDO_REPO_URL
       KALEIDO_DATA_URL KALEIDO_SKIP_DATA=1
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

# ask_force: seperti ask, tapi tetap bertanya walau variabel sudah terisi
# default (untuk pertanyaan lanjutan yang harus bisa diubah operator).
ask_force() {
  local var="$1" pid="$2" pen="$3" def="$4" ans=""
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
LINK_MODE="${KALEIDO_LINK_MODE:-}"
LINK_NODE="${KALEIDO_LINK_NODE:-}"
LINK_PORT="${KALEIDO_LINK_PORT:-}"
INSTALL_DIR="${KALEIDO_INSTALL_DIR:-}"
RESOURCE_URL="${KALEIDO_RESOURCE_URL:-}"

ask SERVER_NAME "Nama server" "Server name" "Kaleido"
# Prefill domain/IP publik: coba IP publik keluar, lalu IP lokal utama.
# Dulu default-nya 127.0.0.1 diam-diam -> launcher di perangkat lain
# menerima gate 127.0.0.1 dan tidak bisa connect sama sekali.
detect_public_host() {
  local ip=""
  if [ "$DRY_RUN" != 1 ] && command -v curl >/dev/null; then
    ip="$(curl -fsS --max-time 3 https://api.ipify.org 2>/dev/null || true)"
  fi
  case "$ip" in ''|*[!0-9.]*) ip="" ;; esac
  if [ -z "$ip" ]; then
    ip="$(python3 - <<'PY' 2>/dev/null || true
import socket
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.connect(("1.1.1.1", 80)); print(s.getsockname()[0])
except OSError:
    pass
finally:
    s.close()
PY
)"
  fi
  case "$ip" in ''|127.*) ip="127.0.0.1" ;; esac
  printf '%s' "$ip"
}
PUBLIC_HOST_DEFAULT="127.0.0.1"
[ -z "$PUBLIC_HOST" ] && PUBLIC_HOST_DEFAULT="$(detect_public_host)"
ask PUBLIC_HOST "Domain/IP publik server ini (yang dilihat launcher pemain)" "Public domain/IP of this server (what players' launchers see)" "$PUBLIC_HOST_DEFAULT"
case "$PUBLIC_HOST" in
  127.*|localhost|::1|10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*)
    say "$(t "PERINGATAN: $PUBLIC_HOST adalah alamat lokal/private. Launcher di HP/PC lain TIDAK akan bisa connect; isi domain/IP publik bila pemain dari luar LAN." "WARNING: $PUBLIC_HOST is a local/private address. Launchers on other phones/PCs will NOT be able to connect; use a public domain/IP for players outside your LAN.")"
    ;;
esac
ask GAME_PORT "Port game (TCP)" "Game port (TCP)" "11033"
ask API_PORT "Port API/dispatch (HTTP)" "API/dispatch port (HTTP)" "21000"
ask ADMIN_PORT "Port admin panel" "Admin panel port" "21110"
say ""
say "$(t 'Interconnection menghubungkan server ini dengan server lain:' 'Interconnection connects this server with other servers:')"
say "$(t 'pemain dari server berbeda bisa bertemu di scene yang sama.' 'players from different servers can meet in the same scene.')"
ask LINK "Buka Interconnection? yes/no" "Open Interconnection? yes/no" "yes"
case "$LINK" in y|yes|ya|true|1) LINK=yes ;; *) LINK=no ;; esac
if [ "$LINK" = yes ]; then
  say ""
  say "$(t 'Mode Interconnection:' 'Interconnection mode:')"
  say "$(t '  aktif  - alamat server ini diumumkan ke jaringan, server lain' '  active  - this server address is announced to the network, other')"
  say "$(t '           bisa menghubungi langsung. Perlu port UDP Interconnection' '           servers can connect directly. Needs the Interconnection')"
  say "$(t '           terbuka/ter-forward ke mesin ini.' '           UDP port open/forwarded to this machine.')"
  say "$(t '  pasif  - server ini yang menghubungi node, alamatnya tidak' '  passive - this server connects out to the node and its address is')"
  say "$(t '           diumumkan. Cocok untuk VPS NAT/shared-IP atau bila port' '           not announced. Best for NAT/shared-IP VPS or when the UDP')"
  say "$(t '           UDP tidak bisa dibuka; tetap bisa ketemu pemain lain' '           port cannot be opened; you still meet other players')"
  say "$(t '           lewat node yang terhubung. (disarankan)' '           through the connected node. (recommended)')"
  while :; do
    if [ -n "$LINK_MODE" ]; then _m="$LINK_MODE"; LINK_MODE=""
    else ask_force _m "Mode aktif atau pasif? active/passive" "Active or passive mode? active/passive" "passive"; fi
    case "$_m" in
      aktif|active|a) LINK_MODE=active; break ;;
      pasif|passive|p) LINK_MODE=passive; break ;;
      *) if [ "$ASSUME_YES" = 1 ] || [ -z "$TTY_IN" ]; then die "$(t "KALEIDO_LINK_MODE harus active atau passive: $_m" "KALEIDO_LINK_MODE must be active or passive: $_m")"; fi
         say "$(t 'Jawab active atau passive ya.' 'Please answer active or passive.')" ;;
    esac
  done
  while :; do
    if [ -n "$LINK_NODE" ]; then _n="$LINK_NODE"; LINK_NODE=""
    else ask_force _n "URL node Interconnection (host:port)" "Interconnection node URL (host:port)" "$DEFAULT_LINK_NODE"; fi
    _n="${_n#udp://}"; _n="${_n%/}"
    case "$_n" in
      *:*)
        _nh="${_n%:*}"; _np="${_n##*:}"
        case "$_np" in ''|*[!0-9]*) _np="" ;; esac
        case "$_nh" in ''|*[!A-Za-z0-9._-]*) _nh="" ;; esac
        if [ -n "$_nh" ] && [ -n "$_np" ] && [ "$_np" -ge 1 ] && [ "$_np" -le 65535 ]; then
          LINK_NODE="$_nh:$_np"; LINK_NODE_HOST="$_nh"; LINK_NODE_PORT="$_np"; break
        fi ;;
    esac
    if [ "$ASSUME_YES" = 1 ] || [ -z "$TTY_IN" ]; then
      die "$(t "URL node tidak valid (harus host:port): $_n" "Invalid node URL (must be host:port): $_n")"
    fi
    say "$(t 'URL node harus host:port, contoh nyanpo.my.id:11000.' 'Node URL must be host:port, e.g. nyanpo.my.id:11000.')"
  done
  ask LINK_PORT "Port UDP Interconnection di mesin ini" "Interconnection UDP port on this machine" "11000"
else
  LINK_MODE=""; LINK_NODE=""; LINK_NODE_HOST=""; LINK_NODE_PORT=""; LINK_PORT="${LINK_PORT:-11000}"
fi
ask INSTALL_DIR "Folder instalasi" "Install folder" "$HOME/kaleido-server"
ask RESOURCE_URL "URL resource in-game (redirect, kosongkan = server Kaleido)" "In-game resource URL (redirect, empty = Kaleido server)" "$DEFAULT_RESOURCE_URL"
[ -z "$RESOURCE_URL" ] && RESOURCE_URL="$DEFAULT_RESOURCE_URL"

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
# SO_REUSEADDR: soket TIME_WAIT bekas server yang baru berhenti bukan
# berarti port dipakai; bind tetap gagal bila ada proses yang listen.
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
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
if [ "$LINK" = yes ]; then
  case "$LINK_PORT" in ''|*[!0-9]*) die "$(t "Port UDP Interconnection tidak valid: $LINK_PORT" "Invalid Interconnection UDP port: $LINK_PORT")" ;; esac
  if [ "$LINK_PORT" -lt 1024 ] || [ "$LINK_PORT" -gt 65535 ]; then
    die "$(t "Port UDP Interconnection harus 1024-65535: $LINK_PORT" "Interconnection UDP port must be 1024-65535: $LINK_PORT")"
  fi
  if [ "$DRY_RUN" != 1 ]; then
    python3 - "$LINK_PORT" <<'PYEOF' || die "$(t "Port UDP Interconnection ($LINK_PORT) sudah dipakai proses lain. Pilih port lain." "Interconnection UDP port ($LINK_PORT) is already in use. Pick another port.")"
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
PYEOF
  fi
fi

say ""
say "$(t 'Rencana:' 'Plan:')"
say "  $(t 'Server' 'Server')        : $SERVER_NAME @ $PUBLIC_HOST"
say "  $(t 'Port' 'Ports')          : game=$GAME_PORT api=$API_PORT admin=$ADMIN_PORT"
if [ "$LINK" = yes ]; then
  say "  Interconnection: yes ($LINK_MODE, node $LINK_NODE, UDP $LINK_PORT)"
else
  say "  Interconnection: no"
fi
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
  # setuptools: build KCP; httpx: tools/login_patch_test.py (TestClient).
  # Dulu keduanya tidak ada -> build KCP & tooling dev gagal ModuleNotFound.
  ./venv/bin/pip install -q setuptools wheel httpx
  PYBIN="$INSTALL_DIR/venv/bin/python"
else
  PYBIN="$(command -v python3)"
fi

# --- proto: net_pb2.py tidak ada di repo (di-gitignore) -----------------------
# Dulu installer bilang "Selesai" lalu main.py mati ImportError net_pb2.
# Sekarang: pakai protoc sistem bila ada, kalau tidak pasang grpcio-tools
# (membawa protoc sendiri) ke venv. Gagal = berhenti dengan pesan jelas.
if [ ! -f proto/net_pb2.py ]; then
  say "$(t 'Mengompilasi proto/net.proto -> proto/net_pb2.py ...' 'Compiling proto/net.proto -> proto/net_pb2.py ...')"
  if command -v protoc >/dev/null; then
    protoc --proto_path=proto --python_out=proto proto/net.proto \
      || die "$(t 'protoc gagal mengompilasi proto/net.proto. Periksa versi protoc (perlu yang mendukung proto3) lalu jalankan installer lagi.' 'protoc failed to compile proto/net.proto. Check your protoc version (proto3 support needed) and re-run the installer.')"
  elif [ "$USE_VENV" = 1 ]; then
    ./venv/bin/pip install -q grpcio-tools \
      || die "$(t 'Tidak ada protoc dan grpcio-tools gagal dipasang. Pasang protoc (paket protobuf-compiler) lalu jalankan installer lagi.' 'No protoc and grpcio-tools failed to install. Install protoc (protobuf-compiler package) and re-run the installer.')"
    "$PYBIN" -m grpc_tools.protoc --proto_path=proto --python_out=proto proto/net.proto \
      || die "$(t 'Kompilasi net.proto via grpcio-tools gagal. Pasang protoc sistem lalu jalankan installer lagi.' 'Compiling net.proto via grpcio-tools failed. Install system protoc and re-run the installer.')"
  else
    die "$(t 'proto/net_pb2.py belum ada dan protoc tidak ditemukan. Pasang protoc (protobuf-compiler) atau jalankan tanpa --no-venv, lalu ulangi installer.' 'proto/net_pb2.py is missing and protoc was not found. Install protoc (protobuf-compiler) or run without --no-venv, then re-run the installer.')"
  fi
fi
"$PYBIN" -c 'from proto import net_pb2' \
  || die "$(t 'proto/net_pb2.py ada tapi tidak bisa diimpor (versi protobuf tidak cocok?). Hapus proto/net_pb2.py lalu jalankan installer lagi.' 'proto/net_pb2.py exists but cannot be imported (protobuf version mismatch?). Delete proto/net_pb2.py and re-run the installer.')"
say "$(t 'Proto OK: proto/net_pb2.py bisa diimpor.' 'Proto OK: proto/net_pb2.py imports.')"

# --- data game: resources/data + swirlnoisetexture ----------------------------
# Keduanya di-gitignore, tidak ikut clone. Dulu server crash
# FileNotFoundError resources/swirlnoisetexture setelah "Selesai".
# Sekarang diunduh dari rilis upstream (bisa diganti KALEIDO_DATA_URL,
# atau KALEIDO_SKIP_DATA=1 bila mau pasang manual). Data yang sudah ada
# tidak ditimpa. Bila tetap kosong: installer TIDAK bilang selesai dan
# service tidak dijalankan.
data_ready() {
  [ -d resources/data ] && [ -n "$(ls resources/data/*.json 2>/dev/null | head -1)" ] \
    && [ -d resources/swirlnoisetexture ] && [ -n "$(ls resources/swirlnoisetexture 2>/dev/null | head -1)" ]
}
DATA_READY=0
if data_ready; then
  DATA_READY=1
  say "$(t 'Data game OK: resources/data + swirlnoisetexture sudah ada.' 'Game data OK: resources/data + swirlnoisetexture present.')"
elif [ "$SKIP_DATA" = 1 ]; then
  say "$(t 'KALEIDO_SKIP_DATA=1: data game tidak diunduh.' 'KALEIDO_SKIP_DATA=1: game data not downloaded.')"
else
  say "$(t "Mengunduh data game dari $DATA_URL ..." "Downloading game data from $DATA_URL ...")"
  if DATA_URL="$DATA_URL" "$PYBIN" - <<'PY'
import io, os, pathlib, urllib.request, zipfile
url = os.environ["DATA_URL"]
req = urllib.request.Request(url, headers={"User-Agent": "kaleido-installer"})
data = urllib.request.urlopen(req, timeout=120).read()
zf = zipfile.ZipFile(io.BytesIO(data))
root = pathlib.Path("resources").resolve()
for name in zf.namelist():
    if name.endswith("/"):
        continue
    # client_versions.json versi repo jangan ditimpa versi upstream lama
    if name == "client_versions.json" and (root / name).exists():
        continue
    dest = (root / name).resolve()
    if root not in dest.parents:
        raise SystemExit(f"unsafe path in zip: {name}")
    if dest.exists():
        continue  # data operator yang sudah ada tidak ditimpa
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(zf.read(name))
print("game data extracted")
PY
  then
    data_ready && DATA_READY=1
  else
    say "$(t 'Unduhan data game gagal.' 'Game data download failed.')"
  fi
fi
if [ "$DATA_READY" != 1 ]; then
  say ""
  say "$(t 'DATA GAME BELUM ADA: resources/data/*.json dan/atau resources/swirlnoisetexture kosong.' 'GAME DATA MISSING: resources/data/*.json and/or resources/swirlnoisetexture is empty.')"
  say "$(t "Server TIDAK akan bisa jalan tanpa data ini (crash FileNotFoundError)." "The server will NOT run without this data (FileNotFoundError crash).")"
  say "$(t "Unduh resources.zip dari $DEFAULT_DATA_URL" "Download resources.zip from $DEFAULT_DATA_URL")"
  say "$(t "lalu ekstrak ke $INSTALL_DIR/resources/ sehingga ada resources/data/ dan resources/swirlnoisetexture/," "and extract it into $INSTALL_DIR/resources/ so resources/data/ and resources/swirlnoisetexture/ exist,")"
  say "$(t 'kemudian jalankan installer ini lagi (aman diulang).' 'then re-run this installer (safe to repeat).')"
fi

# --- KCP (Interconnection) ------------------------------------------------------
# Dulu: tidak dibangun, Interconnection mati diam-diam (satu baris WARNING).
# Sekarang dicoba dibangun dan hasilnya dilaporkan terang-terangan.
KCP_STATUS="$(t 'tidak dicek (Interconnection mati)' 'not checked (Interconnection off)')"
if [ "$LINK" = yes ]; then
  if "$PYBIN" -c 'from utils.kcp import _kcp' 2>/dev/null; then
    KCP_STATUS="$(t 'OK (sudah terbangun)' 'OK (already built)')"
  elif command -v cc >/dev/null && { command -v c++ >/dev/null || command -v g++ >/dev/null; }; then
    say "$(t 'Membangun modul KCP untuk Interconnection ...' 'Building the KCP module for Interconnection ...')"
    if "$PYBIN" utils/kcp/setup.py build_ext --inplace > /tmp/kaleido-kcp-build.log 2>&1 \
       && "$PYBIN" -c 'from utils.kcp import _kcp' 2>/dev/null; then
      KCP_STATUS="$(t 'OK (baru dibangun)' 'OK (just built)')"
    else
      KCP_STATUS="$(t 'GAGAL dibangun - Interconnection TIDAK akan jalan (lihat /tmp/kaleido-kcp-build.log)' 'BUILD FAILED - Interconnection will NOT work (see /tmp/kaleido-kcp-build.log)')"
      tail -n 15 /tmp/kaleido-kcp-build.log >&2 || true
    fi
  else
    KCP_STATUS="$(t 'GAGAL: compiler C/C++ tidak ada - Interconnection TIDAK akan jalan. Pasang gcc g++ python3-dev lalu jalankan installer lagi.' 'FAILED: no C/C++ compiler - Interconnection will NOT work. Install gcc g++ python3-dev and re-run the installer.')"
  fi
  say "KCP: $KCP_STATUS"
fi

# --- config ---------------------------------------------------------------------
# config.py dari repo berisi setting server Kaleido; installer menulis ulang
# kunci yang relevan saja. Jalan ulang tidak menimpa config yang sudah ada
# (kecuali --force-config), supaya setting operator tidak hilang.
MARKER=".kaleido-installed"
CONFIG_KEPT=0
if [ -f "$MARKER" ] && [ "$FORCE_CONFIG" != 1 ]; then
  CONFIG_KEPT=1
  say "$(t 'Config yang ada dipertahankan (pakai --force-config untuk menulis ulang).' 'Existing config kept (use --force-config to rewrite).')"
else
  cp config.py "config.py.bak-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
  SERVER_NAME="$SERVER_NAME" PUBLIC_HOST="$PUBLIC_HOST" GAME_PORT="$GAME_PORT" \
  API_PORT="$API_PORT" LINK="$LINK" LINK_MODE="$LINK_MODE" \
  LINK_NODE_HOST="$LINK_NODE_HOST" LINK_NODE_PORT="$LINK_NODE_PORT" \
  LINK_PORT="$LINK_PORT" RESOURCE_URL="$RESOURCE_URL" \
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
# Interconnection: server selalu listen UDP dan menghubungi LINK_POOL.
# Mode aktif = alamat publik diumumkan (SELF_ADDR_IS_PUBLIC) sehingga server
# lain bisa menghubungi langsung; mode pasif = tidak diumumkan, kita yang
# menghubungi node keluar (aman di NAT/shared-IP).
link_port = int(os.environ["LINK_PORT"])
active = link and os.environ.get("LINK_MODE") == "active"
src = set_key(src, "LINK_LISTEN", repr(("0.0.0.0", link_port)))
src = set_key(src, "SELF_ADDR", repr((os.environ["PUBLIC_HOST"] if active else "0.0.0.0", link_port)))
src = set_key(src, "SELF_ADDR_IS_PUBLIC", "True" if active else "False")
if link:
    pool = "[(%r, %d)]" % (os.environ["LINK_NODE_HOST"], int(os.environ["LINK_NODE_PORT"]))
    pat = re.compile(r"^(\s*)LINK_POOL\s*=\s*\[.*?\]", re.M | re.S)
    if pat.search(src):
        src = pat.sub(lambda m: f"{m.group(1)}LINK_POOL = {pool}", src, count=1)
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
  ADMIN_NOTE="$(t 'password awal panel admin WEB (/admin) - simpan sekarang, ganti setelah login pertama' 'initial WEB admin panel (/admin) password - save it now, change after first login')"
else
  ADMIN_PASS="$(t '(sudah diganti; pakai password admin web kamu yang sekarang)' '(already changed; use your current web admin password)')"
  ADMIN_NOTE="~/.config/kaleido-admin.json"
fi
# Admin KEDUA yang berbeda: panel token lokal (admin_panel.py) memakai
# Bearer token di ~/.config/ofps-admin/token, BUKAN password di atas.
# Dulu installer hanya mencetak password web tapi menunjuk ke port token
# -> operator selalu 401. Sekarang token dibuatkan sekalian (0600, format
# sama dengan yang dibuat server) dan keduanya dilabeli jelas.
ADMIN_TOKEN_FILE="$HOME/.config/ofps-admin/token"
ADMIN_TOKEN_NEW=0
if [ ! -s "$ADMIN_TOKEN_FILE" ]; then
  mkdir -p "$(dirname "$ADMIN_TOKEN_FILE")"
  chmod 700 "$(dirname "$ADMIN_TOKEN_FILE")" 2>/dev/null || true
  ( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$ADMIN_TOKEN_FILE" )
  chmod 600 "$ADMIN_TOKEN_FILE"
  ADMIN_TOKEN_NEW=1
fi

# --- systemd ----------------------------------------------------------------------
SERVICE_NAME="kaleido-server"
if [ "$DATA_READY" != 1 ]; then
  say "$(t 'Service TIDAK dipasang/dijalankan karena data game belum ada (lihat di atas).' 'Service NOT installed/started because game data is missing (see above).')"
elif [ "$USE_SYSTEMD" = 1 ]; then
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
if [ "$DATA_READY" = 1 ]; then say "== $(t 'Selesai' 'Done') =="; else say "== $(t 'BELUM SIAP - data game belum ada, server belum bisa jalan' 'NOT READY - game data missing, server cannot run yet') =="; fi
if [ "$CONFIG_KEPT" = 1 ]; then
  say "  $(t 'Catatan: config lama dipertahankan, jawaban barusan tidak ditulis' 'Note: existing config was kept, the answers just given were not')"
  say "  $(t 'ke config.py (pakai --force-config untuk menulis ulang).' 'written to config.py (use --force-config to rewrite).')"
fi
say "  Dispatch (launcher): http://$PUBLIC_HOST:$API_PORT"
say "  Game gate          : $PUBLIC_HOST:$GAME_PORT"
say "  $(t 'Admin ada DUA, jangan tertukar:' 'There are TWO different admins, do not mix them up:')"
say "  1) $(t 'Panel admin WEB' 'WEB admin panel')  : http://$PUBLIC_HOST:$API_PORT/admin"
say "     $(t 'Password' 'Password')          : $ADMIN_PASS  ($ADMIN_NOTE)"
say "  2) $(t 'Panel admin TOKEN (lokal saja)' 'TOKEN admin panel (local only)') : http://127.0.0.1:$ADMIN_PORT/admin/"
say "     $(t 'Dari komputermu, buat tunnel SSH dulu:' 'From your computer, open an SSH tunnel first:')"
say "       ssh -L $ADMIN_PORT:127.0.0.1:$ADMIN_PORT $(t 'user@server-kamu' 'user@your-server')"
say "     $(t "lalu buka http://127.0.0.1:$ADMIN_PORT/admin/ di browser." "then open http://127.0.0.1:$ADMIN_PORT/admin/ in your browser.")"
if [ "$ADMIN_TOKEN_NEW" = 1 ]; then
  say "     Token             : $(cat "$ADMIN_TOKEN_FILE")  ($(t 'baru dibuat, simpan sekarang; file' 'newly created, save it now; file') ~/.config/ofps-admin/token)"
else
  say "     Token             : $(t 'sudah ada, baca dari file' 'already exists, read it from') ~/.config/ofps-admin/token"
fi
say "     $(t 'Password web di atas TIDAK berlaku di panel token ini, dan sebaliknya.' 'The web password above does NOT work on this token panel, and vice versa.')"
if [ "$LINK" = yes ]; then say "  KCP                : $KCP_STATUS"; fi
if [ "$LINK" = yes ]; then
  say "  Interconnection    : $LINK_MODE, node $LINK_NODE, UDP $LINK_PORT"
  if [ "$LINK_MODE" = active ]; then
    say "    $(t "Mode aktif: pastikan UDP $LINK_PORT terbuka/ter-forward ke mesin ini," "Active mode: make sure UDP $LINK_PORT is open/forwarded to this machine,")"
    say "    $(t 'supaya server lain bisa menghubungi langsung.' 'so other servers can connect directly.')"
  else
    say "    $(t 'Mode pasif: tidak perlu membuka port UDP masuk; server ini' 'Passive mode: no inbound UDP port needed; this server connects')"
    say "    $(t 'menghubungi node keluar. Pastikan UDP keluar tidak diblokir.' 'out to the node. Make sure outbound UDP is not blocked.')"
  fi
fi
say "  Resource           : $RESOURCE_URL"
say "    $(t 'Resource update in-game diarahkan ke resource server di atas sampai' 'In-game resource updates are redirected to the resource server above')"
say "    $(t 'client bisa dimainkan; assets besar tidak diunduh ke mesin ini.' 'until the client is playable; large assets are not downloaded here.')"
say "    $(t 'Ganti RES_URL di config.py bila hosting resource sendiri.' 'Change RES_URL in config.py if you host resources yourself.')"
say "    $(t 'Patch update server berbeda: itu update tambahan sisi server dan' 'Server patch updates are different: those are extra server-side updates')"
say "    $(t 'tanggung jawab operator server ini sendiri, bukan Kaleido.' 'and are this server operator'\''s own responsibility, not Kaleido'\''s.')"
if [ "$DATA_READY" = 1 ]; then
  say "  $(t 'Langkah berikutnya: arahkan launcher ke dispatch di atas, login admin web, ganti password.' 'Next: point the launcher at the dispatch above, log in to the web admin, change the password.')"
else
  say "  $(t 'Langkah berikutnya: lengkapi data game (lihat arahan di atas) lalu jalankan installer lagi.' 'Next: add the game data (see instructions above) and re-run the installer.')"
  exit 1
fi
