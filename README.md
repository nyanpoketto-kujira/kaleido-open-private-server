# Kaleido Open Private Server (KOPS)

Server privat OverField yang dipakai komunitas Kaleido
([nyanpo.my.id](https://nyanpo.my.id)).

Proyek ini adalah turunan (fork) dari
[byzp/of-ps](https://github.com/byzp/of-ps) — terima kasih untuk upstream-nya.
README asli upstream dipertahankan di bawah ini, dan lisensi proyek mengikuti
file [LICENSE](LICENSE) (GNU AGPL v3).

Catatan: data game (`resources/assets/`, `resources/data/`), database pemain,
dan file konfigurasi lokal (mis. `resources/android_uid_map.json`) tidak
disertakan di repo ini.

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

### Ekosistem Kaleido

KOPS adalah bagian server dari ekosistem Kaleido Open:

- [Kaleido Open Launcher (KOL)](https://github.com/nyanpoketto-kujira/kaleido-open-launcher)
  — launcher PC untuk masuk ke server.
- [Kaleido Open VPN (KOV)](https://github.com/nyanpoketto-kujira/kaleido-open-vpn)
  — aplikasi pendamping Android agar klien CN bisa terhubung.

---

README asli upstream di bawah ini dipertahankan sebagai referensi deployment
fondasinya.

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