# Instalasi Kaleido Private Server / Installing Kaleido Private Server

## Bahasa Indonesia

Satu perintah:

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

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

## English

One command:

```bash
curl -fsSL https://raw.githubusercontent.com/nyanpoketto-kujira/kaleido-open-private-server/main/install.sh | bash
```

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
