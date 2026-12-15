# Kaleido Open Private Server (KOPS)

[Bahasa Indonesia](README.md) · **English**

The OverField private server run by the Kaleido community
([Kaleido server status](https://admin.nyanpo.my.id/status)).

This project is a fork of [byzp/of-ps](https://github.com/byzp/of-ps) — thanks
to upstream. The original upstream README is kept in the
[main README](README.md) below the Kaleido section, and the project license
follows the [LICENSE](LICENSE) file (GNU AGPL v3).

Note: game data (`resources/assets/`, `resources/data/`), the player database,
and local config files (e.g. `resources/android_uid_map.json`) are not included
in this repo.

## Why KOPS?

KOPS starts from the upstream of-ps foundation, then develops it into a server
we actually operate for the Kaleido community. Its differentiators focus on
three things: **measured performance, operational stability, and features born
from real player needs** — not just "it runs", but pleasant to maintain and
pleasant to play on. The project is still **alpha**, so some features keep
being refined together with tester feedback.

### Performance & stability

- **Staging load test (28 Nov 2026, separate generator):** 300 concurrent
  players logged in with 100% success and a player-step p95 of 280 ms; at 500
  concurrent players the server held 500/500 connections with no failures or
  disconnects, although latency starts hitting a wall at that point.

  | Concurrent players | CPU | RSS |
  | --- | --- | --- |
  | 150 | 12.6% | 338 MB |
  | 300 | 18.1% | 376 MB |
  | 500 | 28.6% | 441 MB |

  These are staging load-test results, not a production capacity promise —
  but they show the server is light with wide headroom.
- **Responsive networking:** blocking TCP sockets with a 320-worker
  ThreadPoolExecutor and a 32-wide packet executor pool, `TCP_NODELAY` on,
  heartbeats answered instantly, and BBR + fq congestion control enabled on
  the Kaleido production server.
- **Monitored operations:** per-minute uptime monitoring for 5 services, a
  public status page with a 48-slot/24-hour history, incident cards and
  history, system usage, and a player activity dashboard (online now,
  daily/weekly peaks, hourly and daily charts, 60-second sampling).
- **Safe restarts:** backup + `save` procedure before restarting, session
  takeover on duplicate login, and a gacha lock against race conditions.

### Features we added

- **Full web admin panel** in pastel neubrutalism style, phone-friendly
  (tabs + bottom nav) and bilingual Indonesian/English: dashboard, player
  management (kick/ban/mute), item give and mail with thumbnail item search
  (9,822 items mapped), a gacha banner editor for 51 banners, announcements,
  a whitelisted safe console, password change, with PBKDF2 login + lockout +
  CSRF + audit log.
- **Two-way chat bridge** between in-game World Chat ↔ Discord, multi-room:
  in-game messages appear in Discord as a webhook named after the player's
  character complete with their chosen head portrait, Discord messages appear
  in-game, deleted webhooks are recreated automatically, with anti-loop and
  rate limiting. Everything is configurable from the Bot tab in the admin
  panel — bot, token, channels, presence, uptime poster.
- **Self-service PC ↔ phone account linking** via the `/link` page: players
  link their phone account to their own PC character, no admin help needed.
- **Android CN client support:** per-program/resource dispatch VersionMap,
  `_mobile` bundles for avatars, and a proxy path together with the companion
  Kaleido Open VPN app so the original APK can log in to the private server.
  Plus meme stickers and 319 chat emotes.
- **Gameplay fixes from tester feedback**, e.g.: commission accept, stamina,
  Newcomer notice, Garden retrieve/apply scheme, 1x dye, dungeon final box,
  Daily Desert claimed-tier, World Challenge chest, two-way friends,
  replay late-join, and a life-skill cap of 2 concurrent skills.

### Comparison with upstream (measured data)

So the differentiators are not just claims, we measured KOPS against a fresh
clone of upstream stock v2 using the same load-test script, methodology, and
VPS machine. KOPS numbers are from staging on 28 Nov 2026, stock v2 numbers
from a fresh clone on 9 Dec 2026; the production server was not load-tested.

| Login metric | 150 concurrent — KOPS | 150 — stock v2 | 300 concurrent — KOPS | 300 — stock v2 |
| --- | --- | --- | --- | --- |
| Login p95 | 1.77 s | 12.28 s (6.9x slower) | 2.82 s | 13.11 s (4.6x slower) |
| Failed logins | 0 | 3 | 0 | 104/300 (35%) |
| Average CPU | 12.6% | 65.8% (5.2x) | 18.1% | 74.8% (4.1x) |
| Max RSS | 338 MB | 390 MB | 376 MB | 608 MB |

At 500 concurrent, KOPS still logged in at p95 4.55 s with 0 failures; stock
v2 was not tested at 500 because it already collapsed at 300. Stock threads
ballooned to 179 at 150 players and 310 at 300, and did not shrink after the
load disappeared (RSS stayed ~607 MB), while the KOPS executors stay bounded
(session pool 320, packet pool 32).

Behind those numbers is an architecture difference: KOPS uses blocking
sockets + ThreadPoolExecutor + `TCP_NODELAY` + buffer tuning + resource
cache, while stock v2 uses asyncio/uvloop + an AutoScalingExecutor with one
thread per task, no shrink, and no `TCP_NODELAY`. To be fair, stock's idle
ping is very fast (p50 0.2 ms), but its tail explodes under load
(p99 ~2.5 s, ~9% ping timeouts).

| Feature | KOPS | Upstream |
| --- | --- | --- |
| Web admin panel | Yes | Not in upstream |
| Status page + uptime monitor | Yes | Not in upstream |
| Discord chat bridge | Yes | Not in upstream |
| PC ↔ phone account linking | Yes | Not in upstream |
| Android CN support | Yes | Not in upstream |
| Gacha banner editor | Yes | Not in upstream |
| Player activity dashboard | Yes | Not in upstream |
| Bilingual ID/EN UI | Yes | Not in upstream |
| Interconnection / KCP between servers | Yes (currently inactive on Kaleido production) | Yes |

Methodology caveat: both sides were measured with the same script and ramp
parameters on the same machine, but on different dates and not on the
production server; these numbers compare login load, not a capacity promise
for other deployments.

### The Kaleido ecosystem

KOPS is the server part of the Kaleido Open ecosystem:

- [Kaleido Open Launcher (KOL)](https://github.com/nyanpoketto-kujira/kaleido-open-launcher)
  — the PC launcher to enter the server.
- [Kaleido Open VPN (KOV)](https://github.com/nyanpoketto-kujira/kaleido-open-vpn)
  — the Android companion app so the CN client can connect.

## Deploying KOPS

This section is what applies to running KOPS today. The upstream README below
it in the [main README](README.md) is kept only as a foundation reference.

### Prerequisites

- Python 3.11+ (Kaleido production uses 3.13).
- `protoc` (Protocol Buffers) to compile `proto/net.proto`.
- Game data `resources/data/` from an upstream
  [byzp/of-ps](https://github.com/byzp/of-ps) release (`data.zip`) — this data
  is **not included** in the KOPS repo. `resources/assets/` is optional, only
  needed if you want to serve hot-updates yourself.

### Steps

```bash
git clone https://github.com/nyanpoketto-kujira/kaleido-open-private-server.git
cd kaleido-open-private-server
python3 -m venv venv
./venv/bin/pip install -r requirements-server.txt
# optional, for client/tools needs: ./venv/bin/pip install -r requirements-client.txt
protoc --proto_path=proto --python_out=proto proto/net.proto
# extract data.zip from an upstream release so resources/data/ exists
```

Adjust `config.py` to your needs — KOPS defaults to game port `11033` and
HTTP API/dispatch port `21000`. Then run from the repo folder:

```bash
./venv/bin/python main.py
```

### After it is up

On the same HTTP port you get:

- Admin panel: `/admin`
- Public status: `/status`
- PC ↔ phone account linking: `/link`

The initial admin password is generated automatically in
`~/.config/kaleido-admin.json` (mode 600). Change it via the panel right away,
and if the panel is publicly reachable, put it behind an HTTPS reverse proxy.

### Important operations notes

- **No periodic autosave** (`IN_MEMORY`): save data via the console `save`
  command, and stop gracefully with Ctrl-C twice within 10 seconds.
- Back up `player.db` before restarting or updating.
- On Linux, BBR congestion control + fq qdisc are optional for better latency.
- PC clients enter via
  [Kaleido Open Launcher (KOL)](https://github.com/nyanpoketto-kujira/kaleido-open-launcher);
  Android CN clients via
  [Kaleido Open VPN (KOV)](https://github.com/nyanpoketto-kujira/kaleido-open-vpn)
  together with the proxy.

## Links

- Kaleido site (download launcher & VPN, how to play): https://kaleido.nyanpo.my.id
- Kaleido server: [public status](https://admin.nyanpo.my.id/status)
- Kaleido community Discord: https://discord.gg/wHn74QRYVC
- Upstream: [byzp/of-ps](https://github.com/byzp/of-ps)
- Upstream/Yuu community Discord: https://discord.gg/FvsjdMMCY6
