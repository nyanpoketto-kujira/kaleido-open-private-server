# PLAN — of-ps

> Dokumen rencana. **Belum ada perubahan source** saat file ini dibuat.
> Source terakhir: commit `747e757`, working tree bersih.

## Status saat ini

- Hard cap `160`, `MAX_ONLINE_PLAYERS = 150`.
- Fase 5 (bundle login/maindata), 6B (batch tracker), 7 (resource cache) selesai & terverifikasi.
- Fase 6A (login semaphore) dicoba lalu **dibuang** karena tidak menaikkan success rate dan menambah timeout ping.
- Gentle 150: ~144–146/150 sukses, setara baseline; maindata jauh lebih cepat.
- Burst 100: ~51/100 sukses; bottleneck pindah ke `PlayerLoginRsp` / session-thread, bukan lagi maindata.

## Fokus saat ini: **server-only**; launcher dipakai di perangkat user

Repo ini hanya berperan sebagai server. Test real client **tidak dijalankan di environment ini** — game client ada di perangkat user.

### Status launcher (siap dipakai di perangkat user)

- Launcher sudah ter-build ulang: `launcher/target/release/ofps-launcher` (ELF, 26 Nov 20:40 UTC+7), `cargo` tersedia.
- Checkpoint sebelum perubahan: `/home/nyanpo/.opencode/backups/of-ps-pre-directlistener-20261126-203115`.
- Default target: `OF-PS Global` → `173.212.202.60:30035`; opsi Manual/Remote tersedia tanpa rebuild.
- Windows: Native + CA di user `ROOT` store. Linux: Proton/Wine + CA di prefix + `user.reg` proxy.
- Proxy otomatis `127.0.0.1:8080` (fallback dinamis), MITM `*.inutan.com`, CDN diteruskan.
- Executable game di-spawn dengan `--proxy-server=http://127.0.0.1:<port>` (lapisan 1).
- **Baru (lapisan 2, anti-bypass WebView/CEF):** listener langsung di `127.0.0.1:443` (TLS, sertifikat multi-SAN `*.inutan.com` dari CA lokal) dan `127.0.0.1:80` (HTTP). Semua request diteruskan ke server privat dengan `Host` asli.
- **Baru:** launcher menulis snippet DNS redirect ke `~/.local/share/ofps-launcher/hosts.ofps`; user yang memasangnya ke `/etc/hosts` (butuh root).
- **Belum terverifikasi end-to-end** dengan `OverField.exe` asli di environment ini (game binary tidak ada di sini).

### Yang harus disiapkan di perangkat user

- Perangkat: **Arch Linux** → copy `launcher/target/release/ofps-launcher` (ELF, rebuild 26 Nov 20:40 dengan listener DNS-redirect 443/80). **Tidak perlu rebuild Windows.**
- Setelah copy binary: `sudo setcap cap_net_bind_service=+ep ./ofps-launcher` (supaya bind port 80/443 tanpa root).
- Tambahkan isi `~/.local/share/ofps-launcher/hosts.ofps` ke `/etc/hosts`, lalu restart game (DNS cache WebView bisa stale).
- Launcher otomatis deteksi Steam/Proton di `~/.local/share/Steam` / `~/.steam/steam`; mode default `Proton`.
- Path config: `~/.config/ofps-launcher/config.toml`; CA/data: `~/.local/share/ofps-launcher`.
- **NAT VPS**: HTTP publik `173.212.202.60:30035` → internal `21000`. URL OAuth yang benar dari perangkat user:
  ```text
  http://173.212.202.60:30035/open/oauth
  ```
  (bukan `:21000`; port itu hanya listen di mesin).
- Game TCP internal `11033`; port publiknya perlu dipastikan sudah di-forward ke `11033` (config client memakai `GAME_SERVER_GADGET_PORT = 11033`).
- Kalau IP server bukan `173.212.202.60`, ubah `Config.RES_URL`, `GAME_SERVER_GADGET_IP`, dan/atau tambah server Manual di launcher.
- Versi game harus cocok dengan `RES_VERSION` di `config.py`.

### Catatan alur player baru (di perangkat user)

- Launcher → PLAY → pilih server → CA + proxy → spawn game.
- Halaman OAuth: isi username/password baru → Log in.
- Akun & player dibuat otomatis oleh server; tidak ada tombol Register terpisah.
- Login TCP: `VerifyLoginTokenReq` → `PlayerLoginReq` → `PlayerMainDataReq`.

### Yang tetap dicatat di repo (bukan dieksekusi di sini)

- Skenario real client dipindah ke perangkat user, bukan dijalankan dari repo ini.
- Backlog UX registrasi/login dan 6C tetap defer (lihat bawah).
- Kriteria akhir tetap: register+login player baru berhasil, proxy/CA restore bersih, `player.db` asli utuh.

## Backlog: UX registrasi/login (deferred)

Tidak dikerjakan sekarang. Dicatat untuk nanti:

- [ ] Tombol **Register** terpisah + validasi username/password di `oauth.html`
- [ ] Password di-hash (bukan plain text di `users.password`) + rencana migrasi
- [ ] Nyalakan `VERIFY_TOKEN = True` agar token benar-benar divalidasi
- [ ] Rate limit / captcha untuk anti-spam akun
- [ ] Pesan ramah saat server penuh (`MAX_ONLINE_PLAYERS`) atau saat antrean
- [ ] Penanganan konflik `username` vs `player_name` yang lebih jelas
- [ ] Launcher: stepper status `CA → proxy → server → login`, bukan status generik
- [ ] Client: progress `verify → login → maindata` + retry/backoff (hanya jika source client tersedia)

## Backlog: performa lanjutan (deferred)

- [ ] **6C**: WAL + thread-local read connection. Target: turunkan p95 login dan selesaikan burst 100.
- [ ] Jangan mengulang 6A (semaphore) tanpa data A/B baru; sudah terbukti tidak membantu.

## Rollback

Sebelum Fase 6:

```text
/home/nyanpo/.opencode/backups/of-ps-pre-phase6-20261126-174719
```

Sesudah Fase 6 (state sebelum commit `747e757`):

```text
/home/nyanpo/.opencode/backups/of-ps-post-phase6-20261126-181802
```

Keduanya terverifikasi: `manifest_exit=0`, `patch_reverse_exit=0`, `target_entries=0`, `cache_entries=0`.
