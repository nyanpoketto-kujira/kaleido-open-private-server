<p align="center"><img src=".github/assets/banner.svg" alt="Kaleido Open Private Server" width="100%"></p>

# Kaleido Open Private Server (KOPS)

Server privat OverField yang dipakai komunitas Kaleido
([status server Kaleido](https://admin.nyanpo.my.id/status)).

Proyek ini adalah turunan (fork) dari
[byzp/of-ps](https://github.com/byzp/of-ps) — terima kasih untuk upstream-nya.
README asli upstream dipertahankan di bawah ini, dan lisensi proyek mengikuti
file [LICENSE](LICENSE) (GNU AGPL v3).

Catatan: data game (`resources/assets/`, `resources/data/`), database pemain,
dan file konfigurasi lokal (mis. `resources/android_uid_map.json`) tidak
disertakan di repo ini.

**Mau langsung pasang?** Satu perintah, dwibahasa Indonesia/English —
panduan lengkapnya di [INSTALL.md](INSTALL.md):

Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.ps1 | iex
```

## Kenapa KOPS?

KOPS berangkat dari fondasi upstream of-ps, lalu kami kembangkan jadi server
yang benar-benar kami operasikan untuk komunitas Kaleido. Fokus pembedanya
ada di tiga hal: **performa yang terukur, kestabilan operasional, dan fitur
yang lahir dari kebutuhan pemain sungguhan** — bukan sekadar bisa jalan,
tapi enak dirawat dan enak dimainkan. Proyek ini masih berstatus **alpha**,
jadi sebagian fitur masih terus disempurnakan bersama feedback tester.

### Performa & kestabilan

- **Load test staging (28 Nov 2026, generator terpisah):** 300 pemain
  konkuren login 100% berhasil dengan langkah player p95 280 ms; pada 500
  pemain konkuren server tetap menahan 500/500 koneksi tanpa failure maupun
  disconnect, walau latensi mulai jadi dinding di titik itu.

  | Pemain konkuren | CPU | RSS |
  | --- | --- | --- |
  | 150 | 12,6% | 338 MB |
  | 300 | 18,1% | 376 MB |
  | 500 | 28,6% | 441 MB |

  Angka di atas hasil load test di staging, bukan janji kapasitas produksi —
  tapi menunjukkan servernya ringan dan headroom-nya masih lebar.
- **Jaringan responsif:** TCP blocking sockets dengan ThreadPoolExecutor
  320 worker dan packet executor pool 32, `TCP_NODELAY` aktif, heartbeat
  dijawab instan, dan di server produksi Kaleido congestion control
  BBR + fq menyala.
- **Operasional yang terpantau:** monitor uptime per menit untuk 5 layanan,
  halaman status publik dengan riwayat 48 slot/24 jam, kartu insiden dan
  riwayat insiden, system usage, serta dashboard aktivitas pemain (online
  sekarang, peak harian/mingguan, chart per jam dan per hari, sampling
  60 detik).
- **Restart yang aman:** prosedur backup + `save` sebelum restart,
  session takeover saat login ganda, dan gacha lock anti race condition.

### Fitur yang kami tambahkan

- **Panel admin web lengkap** bergaya pastel neubrutalism, ramah HP
  (tab + bottom nav) dan dwibahasa Indonesia/Inggris: dashboard, kelola
  pemain (kick/ban/mute), give item dan mail dengan pencarian item
  bergambar thumbnail (9.822 item terpetakan), editor banner gacha
  51 banner, pengumuman, console aman whitelist, ganti password, dengan
  login PBKDF2 + lockout + CSRF + audit log.
- **Jembatan chat dua arah** World Chat in-game ↔ Discord, multi-room:
  pesan in-game tampil di Discord sebagai webhook bernama karakter pemain
  lengkap dengan PP potret head pilihannya, pesan Discord tampil in-game,
  webhook yang terhapus dibuat ulang otomatis, dilengkapi anti-loop dan
  rate limit. Semuanya bisa diatur dari tab Bot di panel admin — bot,
  token, channel, presence, sampai poster uptime.
- **Account linking PC ↔ HP mandiri** lewat halaman `/link`: pemain
  menghubungkan akun HP ke karakter PC-nya sendiri, tanpa perlu bantuan
  admin.
- **Dukungan klien Android CN:** dispatch VersionMap per program/resource,
  bundle `_mobile` untuk avatar, dan jalur proxy bersama aplikasi
  pendamping Kaleido Open VPN supaya APK asli bisa login ke server privat.
  Ditambah stiker meme dan 319 emote chat.
- **Perbaikan gameplay dari feedback tester**, contohnya: commission
  accept, stamina, Newcomer notice, Garden retrieve/apply scheme, dye 1x,
  dungeon final box, Daily Desert claimed-tier, World Challenge chest,
  friend dua arah, replay late-join, dan life-skill cap 2 skill bersamaan.

### Pembanding dengan upstream (data ukur)

Supaya pembedanya tidak sekadar klaim, kami mengukur KOPS melawan fresh
clone upstream stock v2 memakai skrip load test, metodologi, dan mesin
VPS yang sama. Angka KOPS dari staging 28 Nov 2026, angka stock v2 dari
fresh clone 9 Des 2026; server produksi tidak di-load-test.

| Metrik login | 150 konkuren — KOPS | 150 — stock v2 | 300 konkuren — KOPS | 300 — stock v2 |
| --- | --- | --- | --- | --- |
| Login p95 | 1,77 dtk | 12,28 dtk (6,9x lebih lambat) | 2,82 dtk | 13,11 dtk (4,6x lebih lambat) |
| Login gagal | 0 | 3 | 0 | 104/300 (35%) |
| CPU rata-rata | 12,6% | 65,8% (5,2x) | 18,1% | 74,8% (4,1x) |
| RSS maks | 338 MB | 390 MB | 376 MB | 608 MB |

Pada 500 konkuren KOPS masih login p95 4,55 dtk dengan 0 gagal; stock v2
tidak dites di 500 karena di 300 sudah runtuh. Thread stock membengkak
menjadi 179 thread pada 150 pemain dan 310 pada 300, dan tidak menyusut
setelah beban hilang (RSS tetap ~607 MB), sedangkan executor KOPS tetap
terbatas (session pool 320, packet pool 32).

Di balik angka itu ada perbedaan arsitektur: KOPS memakai blocking socket
+ ThreadPoolExecutor + `TCP_NODELAY` + buffer tuning + resource cache,
sementara stock v2 memakai asyncio/uvloop + AutoScalingExecutor satu
thread per task tanpa shrink dan tanpa `TCP_NODELAY`. Catatan adilnya,
ping idle stock sangat cepat (p50 0,2 ms), tetapi tail-nya meledak di
bawah beban (p99 ~2,5 dtk, ~9% ping timeout).

| Fitur | KOPS | Upstream |
| --- | --- | --- |
| Panel admin web | Ada | Tidak ada di upstream |
| Status page + monitor uptime | Ada | Tidak ada di upstream |
| Jembatan chat Discord | Ada | Tidak ada di upstream |
| Account linking PC ↔ HP | Ada | Tidak ada di upstream |
| Dukungan Android CN | Ada | Tidak ada di upstream |
| Editor banner gacha | Ada | Tidak ada di upstream |
| Dashboard aktivitas pemain | Ada | Tidak ada di upstream |
| UI dwibahasa ID/EN | Ada | Tidak ada di upstream |
| Interconnection / KCP antar-server | Ada (nonaktif di produksi Kaleido saat ini) | Ada |

Caveat metodologi: kedua sisi diukur dengan skrip dan parameter ramp
yang sama di mesin yang sama, tetapi pada tanggal berbeda dan bukan di
server produksi; angka ini perbandingan beban login, bukan janji
kapasitas untuk deployment lain.

### Ekosistem Kaleido

KOPS adalah bagian server dari ekosistem Kaleido Open:

- [Kaleido Open Launcher (KOL)](https://github.com/nyanpoketto-kujira/kaleido-open-launcher)
  — launcher PC untuk masuk ke server.
- [Kaleido Open VPN (KOV)](https://github.com/nyanpoketto-kujira/kaleido-open-vpn)
  — aplikasi pendamping Android agar klien CN bisa terhubung.

## Deployment KOPS / Setup

Bagian ini yang berlaku untuk menjalankan KOPS sekarang. README upstream
di bawahnya dipertahankan sebagai referensi fondasi saja.

### Cara utama: installer satu perintah / One-command installer

Syarat / Requirements: Linux atau Windows, Python 3.11+, git
(di Windows installer mencoba memasangnya lewat winget bila belum ada).

Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.ps1 | iex
```

Installer dwibahasa (Indonesia/English) dan interaktif. Yang ditanyakan:
bahasa, nama server, domain/IP publik, port game/API/admin, dan soal
**Interconnection** — mau dibuka atau tidak (pemain dari server berbeda
bisa bertemu di scene yang sama), mode aktif atau pasif, URL node
(default node Kaleido `nyanpo.my.id:11000`), dan port UDP-nya. Mode
**aktif** mengumumkan alamat servermu ke jaringan (port UDP harus
terbuka/ter-forward); mode **pasif** (disarankan untuk VPS
NAT/shared-IP) menghubungi node keluar tanpa mengumumkan alamat.

Installer mengambil source dari GitHub, membuatkan config dan password
admin awal, mengompilasi `proto/net_pb2.py` otomatis, mengunduh data
game dari rilis upstream, mencoba membangun modul KCP, dan memasang
service systemd user. Di Windows setaranya: `start-kaleido.ps1` /
`stop-kaleido.ps1` di folder instalasi plus Scheduled Task saat login
(bukan systemd); modul KCP perlu Visual Studio Build Tools (workload
"Desktop development with C++") dan hasilnya dilaporkan installer.
Aman dijalankan ulang: config dan data pemain
yang sudah ada tidak ditimpa. Tanpa tanya (otomasi):
`KALEIDO_LANG=id KALEIDO_SERVER_NAME=... bash install.sh --yes`.
Panduan lengkap, termasuk catatan mesin bersih: [INSTALL.md](INSTALL.md).

The installer is bilingual (Indonesia/English) and interactive. It asks
for language, server name, public domain/IP, game/API/admin ports, and
about **Interconnection** — whether to open it (players from different
servers can meet in the same scene), active or passive mode, the node
URL (default Kaleido node `nyanpo.my.id:11000`), and the UDP port.
**Active** mode announces your server address (the UDP port must be
open/forwarded); **passive** mode (recommended for NAT/shared-IP VPS)
connects out without announcing your address. It fetches the source,
generates config and an initial admin password, compiles
`proto/net_pb2.py`, downloads the game data, tries to build the KCP
module, and installs a systemd user service. Safe to re-run. Full guide:
[INSTALL.md](INSTALL.md).

Port bawaan / Default ports: game `11033`, HTTP API/dispatch `21000`,
panel admin token lokal `21110` (hanya 127.0.0.1, akses lewat tunnel
`ssh -L 21110:127.0.0.1:21110 user@server-kamu`).

Dua hal yang berbeda, jangan tertukar:

- **Resource update in-game** diarahkan (redirect) ke resource server
  Kaleido sampai client yang baru install bisa dimainkan. Assets besar
  tidak perlu kamu unduh/hosting. Ganti `RES_URL` di `config.py` bila
  kamu hosting resource sendiri.
- **Patch update server** adalah update tambahan di sisi server, dan itu
  tanggung jawab masing-masing operator server sendiri — bukan Kaleido.

### Menjalankan server / Running the server

Linux (service systemd user `kaleido-server`):

```bash
systemctl --user start kaleido-server     # nyalakan / start
systemctl --user restart kaleido-server   # restart
systemctl --user stop kaleido-server      # matikan / stop
systemctl --user status kaleido-server    # cek status / status
journalctl --user -u kaleido-server -f    # log
```

Windows (di folder instalasi / in the install folder):

```powershell
.\start-kaleido.ps1   # nyalakan / start
.\stop-kaleido.ps1    # matikan / stop
```

Restart Windows = stop lalu start lagi; autostart lewat Scheduled
Task saat login. / Windows restart = stop, then start again; autostart
via a Scheduled Task at logon.

**Matikan selalu dengan bersih, jangan kill paksa** (Task Manager /
`kill -9`): data pemain disimpan saat server mati bersih, kill paksa
bisa menghilangkan progres sejak penyimpanan terakhir. Autosave 60
detik saat ini baru ada di staging Kaleido. Backup `player.db`
sebelum restart untuk update. / **Always shut down cleanly, never
force-kill**: player data is saved on clean shutdown. The 60-second
autosave currently exists only on Kaleido staging. Back up
`player.db` before restarting for an update.

Panduan lengkap / Full guide: [INSTALL.md](INSTALL.md) dan
[Wiki Kaleido](https://wiki.nyanpo.my.id).

### Sesudah jalan / After it runs

Di port HTTP API tersedia:

- Panel admin web: `/admin` (password awal dari installer)
- Status publik: `/status`
- Account linking PC ↔ HP: `/link`

Panel admin **token** lokal terpisah di `http://127.0.0.1:<port admin>`
memakai Bearer token — password web tidak berlaku di sana, dan
sebaliknya. Segera ganti password admin lewat panel, dan bila panel
diakses dari publik taruh di belakang reverse proxy HTTPS.

### Operasional penting

- Autosave DB berkala tiap 60 detik; tetap backup `player.db` sebelum
  restart atau update, dan berhenti secara graceful (Ctrl-C dua kali
  dalam 10 detik, atau SIGTERM).
- Di Linux, congestion control BBR + qdisc fq opsional untuk latensi yang
  lebih baik.
- Klien PC masuk lewat
  [Kaleido Open Launcher (KOL)](https://github.com/nyanpoketto-kujira/kaleido-open-launcher);
  klien Android CN lewat
  [Kaleido Open VPN (KOV)](https://github.com/nyanpoketto-kujira/kaleido-open-vpn)
  bersama proxy.

### Cara manual (cadangan) / Manual setup (fallback)

Bila tidak mau memakai installer:

- Python 3.11+ (produksi Kaleido memakai 3.13).
- `protoc` (Protocol Buffers) untuk mengompilasi `proto/net.proto`.
- Data game `resources/data/` dari rilis upstream
  [byzp/of-ps](https://github.com/byzp/of-ps) (`data.zip`) — data ini
  **tidak disertakan** di repo KOPS. `resources/assets/` opsional, hanya
  perlu bila ingin menyajikan hot-update sendiri.

```bash
git clone https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git
cd kaleido-open-private-server
python3 -m venv venv
./venv/bin/pip install -r requirements-server.txt
# opsional, untuk kebutuhan klien/tools: ./venv/bin/pip install -r requirements-client.txt
protoc --proto_path=proto --python_out=proto proto/net.proto
# ekstrak data.zip dari rilis upstream sehingga ada folder resources/data/
# sesuaikan config.py (port game 11033, HTTP API/dispatch 21000), lalu:
./venv/bin/python main.py
```

## Tautan

- Server Kaleido: [status publik](https://admin.nyanpo.my.id/status)
- Upstream: [byzp/of-ps](https://github.com/byzp/of-ps)
- Discord komunitas upstream/Yuu: https://discord.gg/FvsjdMMCY6

---

README asli upstream di bawah ini dipertahankan sebagai referensi fondasi;
untuk deployment KOPS ikuti bagian **Deployment KOPS** di atas.

# of-ps

[中文介绍](https://github.com/byzp/of-ps/blob/main/README_zh.md)

## Deployment

### 1. Install Protocol Buffers

This project uses Protocol Buffers to define network communication formats. You need to install the `protoc` compiler and compile the protocol file (`proto/net.proto`) to Python code.

1. Download [protoc](https://github.com/protocolbuffers/protobuf/releases)
2. Extract and add the `bin` directory to your `PATH` environment variable
3. Verify installation:
   ```bash
   protoc --version
   libprotoc 33.2
   ```
4. Navigate to the `proto` folder and compile `net.proto` (only `net.proto` is required; `cfg.proto` is used for asset conversion):
   ```bash
   cd proto
   protoc net.proto --python_out .
   ```

### 2. Download Resources

Download the latest `data.zip` from the [releases page](https://github.com/byzp/of-ps/releases) and extract it into the `resources` folder. **Do not use resources from other sources**, as field differences may cause runtime errors.

Expected directory structure:
```
of-ps
├─ .gitignore
├─ LICENSE
├─ README.md
├─ Redirect.py
├─ build.bat
├─ config.py
├─ handlers
├─ http_server
├─ main.py
├─ network
├─ proto
│    ├─ __init__.py
│    ├─ cfg.proto
│    ├─ net.proto
│    └─ net_pb2.py
├─ requirements-client.txt
├─ requirements-server.txt
├─ resources
│    ├─ data
│    └─ webstatic
├─ server
├─ tools
└─ utils
```

### 3. Create Virtual Environment & Install Dependencies

**Using venv:**
```bash
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements-server.txt
pip install -r requirements-client.txt
```

**Using conda:**
```bash
conda create -n overfield python=3.10
conda activate overfield
pip install -r requirements-server.txt
pip install -r requirements-client.txt
```

### 4. Start the Server

Open a terminal and run (keep this window open):
```bash
python main.py
```

### 5. Start the Proxy (mitmproxy)

Open another terminal and run (keep this window open):
```bash
mitmdump --mode local -s .\Redirect.py
```

- Visit `mitm.it` in your browser
- Click "Get mitmproxy-ca-cert.p12"
- Install the certificate

### 6. Launch the Game Client

Find `launcher.exe` in the game folder (e.g. from TapTap):
```
E:\TapTap\PC Games\176228\launcher.exe
```

## Available Console Commands

All commands are defined in [`utils/cmd.py`](./utils/cmd.py) and [`utils/cmd_exec.py`](./utils/cmd_exec.py).

> **Conventions:**
> - `player_id/all` — target a specific player by ID, or `all` for every connected player
> - `[param]` — optional parameter

- **Give items** — find `item_id` by searching item names in `resources/data/String_Simplified.json` (`give all all` grants every item)
   ```
   give player_id/all item_id/all [num]
   # give 1000001 102 100        # give item 102 to player 1000001 (100 copies)
   # give all 108                # give item 108 to all players
   # give all all                # give all items to all players
   ```
- **Launch fireworks** — find `id` in `resources/data/FireworksParty.json`
   ```
   firework id [dur_time] [start_time]
   ```
- **Set scene time** — `num` ranges from 1 to 86400 (seconds)
   ```
   time num
   ```
- **Teleport (normal scenes)** — find `scene_id` in `resources/data/Scene.json`
   ```
   tp player_id/all scene_id [channel_id]
   ```
- **Teleport (instances/dungeons)** — find `dungeon_id` in `resources/data/Dungeon.json`
   ```
   tpd player_id/all dungeon_id
   ```
- **Kick a player**
   ```
   kick player_id/all
   ```
- **List connected players**
   ```
   players
   ```
- **List linked (interconnected) servers**
   ```
   link
   ```
- **Force-save data to database**
   ```
   save
   ```
- **Stop the server**
   ```
   stop
   ```
- **Show this help message**
   ```
   help
   ```

## Optional

### Interconnection / KCP Module

The interconnection module allows servers to discover each other and link, enabling players from different servers to interact in the same scene. You need to compile the KCP extension:

```bash
python utils/kcp/setup.py build_ext --inplace
```

If you experience frequent disconnections, increase `KCP_MINRTO` at line 69 in `utils/kcp/_kcp.c`, then recompile.

## 

[![Discord](https://img.shields.io/badge/Discord-%235865F2.svg?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/FvsjdMMCY6)