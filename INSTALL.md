# Instalasi Kaleido Private Server / Installing Kaleido Private Server

## Bahasa Indonesia

Satu perintah (Linux):

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

Satu perintah (Windows, di PowerShell):

```powershell
irm https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.ps1 | iex
```

Installer Windows setara versi Linux: pertanyaan yang sama dwibahasa,
Python/git dicoba dipasang lewat winget bila belum ada, `net_pb2`
dikompilasi otomatis, data game diunduh, modul KCP dicoba dibangun
(perlu Visual Studio Build Tools workload "Desktop development with
C++"; hasilnya dilaporkan terang-terangan). Bedanya: tidak ada
systemd — start/stop lewat `start-kaleido.ps1` / `stop-kaleido.ps1`
di folder instalasi, autostart lewat Scheduled Task saat login, dan
aturan firewall dibuka otomatis hanya bila PowerShell jalan sebagai
admin (kalau tidak, perintahnya dicetak untuk dijalankan sendiri).

Installer akan bertanya bahasa (Indonesia/English), lalu nama server,
domain/IP publik, port game/API/admin, dan soal Interconnection:
mau dibuka atau tidak (pemain dari server berbeda bisa bertemu di scene
yang sama), mode aktif atau pasif, URL node-nya, dan port UDP-nya.
Mode **aktif**: alamat servermu diumumkan ke jaringan dan server lain
bisa menghubungi langsung — perlu port UDP Interconnection
terbuka/ter-forward ke mesinmu. Mode **pasif** (disarankan untuk VPS
NAT/shared-IP): servermu yang menghubungi node keluar dan alamatnya
tidak diumumkan, jadi tidak perlu membuka port UDP masuk. URL node
default-nya node Kaleido `nyanpo.my.id:11000`, boleh diganti node lain.
Source diambil dari GitHub, config dan password admin awal dibuatkan,
service systemd user dipasang.
Panel admin hanya lokal (127.0.0.1): dari komputermu buat tunnel
`ssh -L 21110:127.0.0.1:21110 user@server-kamu`, lalu buka
http://127.0.0.1:21110 — password awalnya dicetak installer dan sama
dengan yang diterima panel.

Dua hal yang berbeda, jangan tertukar:

- **Resource update in-game** diarahkan (redirect) ke resource server
  Kaleido sampai client yang baru install bisa dimainkan. Assets besar
  tidak perlu kamu unduh/hosting. Ganti `RES_URL` di `config.py` bila
  kamu hosting resource sendiri.
- **Patch update server** adalah update tambahan di sisi server, dan itu
  tanggung jawab masing-masing operator server sendiri — bukan Kaleido.

Syarat: Linux, Python 3.11+, git. Aman dijalankan ulang: config dan data
pemain yang sudah ada tidak ditimpa.

Tanpa tanya (otomasi): `KALEIDO_LANG=id KALEIDO_SERVER_NAME=... bash install.sh --yes`
Lihat `bash install.sh --help`.

## Menjalankan server

### Linux

Installer memasang service systemd user bernama `kaleido-server`:

```bash
systemctl --user start kaleido-server     # nyalakan
systemctl --user restart kaleido-server   # restart
systemctl --user stop kaleido-server      # matikan
systemctl --user status kaleido-server    # cek status
journalctl --user -u kaleido-server -f    # lihat log
```

### Windows

Di folder instalasi ada dua script:

```powershell
.\start-kaleido.ps1   # nyalakan
.\stop-kaleido.ps1    # matikan
```

Restart = jalankan stop lalu start lagi. Autostart lewat Scheduled
Task saat login, jadi sesudah PC menyala dan kamu login, server jalan
sendiri.

### Penting: matikan dengan bersih

Selalu matikan server lewat perintah stop di atas, **jangan kill
paksa** (Task Manager / `kill -9`). Data pemain disimpan saat server
mati bersih; kill paksa bisa menghilangkan progres sejak penyimpanan
terakhir. Autosave berkala 60 detik saat ini baru ada di staging
Kaleido dan belum tentu ada di server hasil installer — anggap stop
bersih sebagai cara simpan yang pasti. Backup `player.db` sebelum
restart untuk update.

## English

One command (Linux):

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

One command (Windows, in PowerShell):

```powershell
irm https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.ps1 | iex
```

The Windows installer mirrors the Linux one: same bilingual
questions, Python/git installed via winget when missing, `net_pb2`
compiled automatically, game data downloaded, KCP module build
attempted (needs Visual Studio Build Tools, "Desktop development
with C++" workload; the result is reported plainly). Differences:
no systemd — start/stop via `start-kaleido.ps1` / `stop-kaleido.ps1`
in the install folder, autostart via a Scheduled Task at logon, and
firewall rules are opened automatically only from an admin
PowerShell (otherwise the commands are printed for you to run).

The installer asks for a language (Indonesia/English), then server name,
public domain/IP, game/API/admin ports, and about Interconnection:
whether to open it (players from different servers can meet in the same
scene), active or passive mode, the node URL, and the UDP port.
**Active** mode announces your server address to the network so other
servers can connect directly — the Interconnection UDP port must be
open/forwarded to your machine. **Passive** mode (recommended for
NAT/shared-IP VPS) connects out to the node without announcing your
address, so no inbound UDP port is needed. The default node URL is the
Kaleido node `nyanpo.my.id:11000`; you can point it at another node.
Source comes from GitHub, config and an initial admin password are
generated, and a systemd user service is installed.
The admin panel is local-only (127.0.0.1): from your computer open
`ssh -L 21110:127.0.0.1:21110 user@your-server`, then visit
http://127.0.0.1:21110 — the initial password printed by the installer
is the one the panel accepts.

Two different things, do not mix them up:

- **In-game resource updates** are redirected to the Kaleido resource
  server until a freshly installed client is playable. You do not need
  to download/host the large assets. Change `RES_URL` in `config.py`
  if you host resources yourself.
- **Server patch updates** are extra server-side updates, and those are
  each server operator's own responsibility — not Kaleido's.

Requirements: Linux, Python 3.11+, git. Safe to re-run: existing config
and player data are kept.

Non-interactive: `KALEIDO_LANG=en KALEIDO_SERVER_NAME=... bash install.sh --yes`
See `bash install.sh --help`.

## Running the server

### Linux

The installer sets up a systemd user service named `kaleido-server`:

```bash
systemctl --user start kaleido-server     # start
systemctl --user restart kaleido-server   # restart
systemctl --user stop kaleido-server      # stop
systemctl --user status kaleido-server    # status
journalctl --user -u kaleido-server -f    # logs
```

### Windows

The install folder contains two scripts:

```powershell
.\start-kaleido.ps1   # start
.\stop-kaleido.ps1    # stop
```

Restart = run stop, then start again. Autostart uses a Scheduled Task
at logon, so after the PC boots and you log in, the server starts by
itself.

### Important: shut down cleanly

Always stop the server with the commands above — **do not force-kill**
it (Task Manager / `kill -9`). Player data is saved on clean shutdown;
a force-kill can lose progress since the last save. The 60-second
periodic autosave currently exists only on Kaleido staging and may not
be in an installer-built server yet — treat a clean stop as the
reliable save. Back up `player.db` before restarting for an update.

## Catatan mesin bersih (18 Des 2026)

Installer sekarang menuntun sampai server benar-benar bisa jalan, bukan
cuma bilang "Selesai":

- `proto/net_pb2.py` dikompilasi otomatis (protoc sistem, atau
  `grpcio-tools` di venv bila protoc tidak ada) dan diverifikasi bisa
  diimpor. Gagal = installer berhenti dengan pesan jelas.
- Data game `resources/data/` + `resources/swirlnoisetexture/` tidak ada
  di repo (di-gitignore). Installer mengunduh `resources.zip` dari rilis
  upstream byzp/of-ps (ganti dengan `KALEIDO_DATA_URL=...`, atau
  `KALEIDO_SKIP_DATA=1` untuk pasang manual). Bila data tetap kosong,
  installer mencetak **BELUM SIAP**, tidak memasang/menjalankan service,
  dan keluar dengan kode 1 — lengkapi data lalu jalankan installer lagi.
- Modul KCP untuk Interconnection dicoba dibangun (perlu compiler
  C/C++, mis. `gcc g++ python3-dev`; `setuptools` dipasang ke venv).
  Hasilnya dilaporkan di ringkasan; bila gagal, Interconnection tidak
  akan jalan sampai compiler dipasang dan installer dijalankan lagi.
- **Admin ada dua, jangan tertukar:** (1) panel admin **web** di
  `http://<host>:<port API>/admin` memakai password awal dari installer
  (`~/.config/kaleido-admin.json`); (2) panel admin **token** lokal di
  `http://127.0.0.1:<port admin>` memakai Bearer token di
  `~/.config/ofps-admin/token` (dibuatkan installer, dicetak sekali).
  Password web tidak berlaku di panel token, dan sebaliknya.
- Domain/IP publik di-prefill IP publik mesin. Bila diisi
  `127.0.0.1`/alamat private, installer memperingatkan: launcher di
  HP/PC lain tidak akan bisa connect.
- Server aman dijalankan tanpa terminal (systemd/nohup/docker):
  stdin bukan TTY = prompt konsol dimatikan dengan log jelas, server
  tetap jalan (berhenti lewat SIGTERM).
- Fitur samakan akun HP (`/api/link-phone`) membaca file akun HP dari
  env `OF_MOCK_QG_ACCOUNTS` atau `Config.MOCK_QG_ACCOUNTS_PATH`
  (default `~/mock-qg/data/accounts.json`). Bila file tidak ada,
  endpoint membalas pesan jelas, bukan 500.

## Clean-machine notes (18 Dec 2026)

The installer now guides you until the server can actually run, instead
of just saying "Done": it compiles `proto/net_pb2.py` automatically
(system protoc, or `grpcio-tools` in the venv), downloads the game data
(`resources/data/` + `resources/swirlnoisetexture/`, not in the repo)
from the upstream byzp/of-ps release (`KALEIDO_DATA_URL` to override,
`KALEIDO_SKIP_DATA=1` for manual setup; if data is still missing it
prints **NOT READY**, does not install/start the service, and exits 1),
tries to build the KCP module for Interconnection and reports the
result, labels the **two different admins** (web panel password at
`/admin` on the API port vs. local token panel at
`127.0.0.1:<admin port>`, token in `~/.config/ofps-admin/token`),
prefills the public IP and warns on loopback/private addresses, and the
server runs safely without a TTY (console prompt disabled with a clear
log line; stop via SIGTERM).
