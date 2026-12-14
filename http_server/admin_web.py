"""Panel admin web Kaleido (publik, password + session) — 2026-12-12.

Rute /admin di app utama http_server.server:app (port lokal 21000,
publik :30035). Panel token localhost 127.0.0.1:21110 (admin_panel.py)
tetap ada apa adanya; modul ini MEMAKAI ULANG helper-nya (_online_players,
_kick_player, _announce, _send_mail, moderation store, audit, lockout).

Keamanan:
- Login password admin; hash PBKDF2-HMAC-SHA256 di ~/.config/kaleido-admin.json
  (mode 600, di luar repo). Password awal acak kuat dibuat sekali saat file
  belum ada dan disimpan di file yang sama agar operator bisa membacanya di
  VPS; tidak pernah dicetak ke log/laporan.
- Session cookie HttpOnly + SameSite=Lax, 8 jam; atribut Secure ditambah
  bila request datang lewat TLS (X-Forwarded-Proto: https dari reverse
  proxy panel VPS / certbot). Semua POST wajib header X-CSRF-Token.
- Lockout login per IP memakai pola admin_panel (5 gagal -> 429 10 menit).
- Tanpa session valid tidak ada data apa pun yang dikembalikan.
- Audit tiap aksi via admin_panel._audit.
- Console dibatasi whitelist aman: players, save.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

import utils.cmd_exec as cmd_exec
import utils.db as db
from http_server import admin_panel as ap

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = Path.home() / ".config" / "kaleido-admin.json"
UID_MAP_FILE = REPO_ROOT / "resources" / "android_uid_map.json"
GACHA_FILE = REPO_ROOT / "resources" / "data" / "Gacha.json"
ITEM_FILE = REPO_ROOT / "resources" / "data" / "Item.json"
ICON_DIR = Path.home() / "item-icons"  # thumbnail item di luar repo (dari Excel katalog)
CLIENT_VERSIONS_FILE = REPO_ROOT / "resources" / "client_versions.json"
BACKUP_DIR = REPO_ROOT / "resources" / "backups"
BOT_CONFIG_FILE = Path.home() / ".config" / "kaleido-chatbridge.json"
BOT_TOKEN_FILE = Path.home() / ".config" / "discord-bot-token"

SESSION_TTL_SEC = 8 * 3600
COOKIE_NAME = "kaleido_admin"
_PBKDF2_ITER = 240_000
_BOOT_TS = time.time()

_sessions: dict = {}  # token -> {"exp": float, "csrf": str}
_sessions_lock = threading.Lock()
_item_ids_cache = {"mtime": None, "ids": set()}

# ---------------------------------------------------------------------------
# Riwayat pemain aktif: sampling online tiap 60 dtk, retensi 14 hari.
# File di luar repo; satu titik per menit [timestamp, online].
# ---------------------------------------------------------------------------

PLAYER_HISTORY_PATH = (Path.home() / ".local" / "share" / "kaleido-status"
                       / "player-history.json")
_PH_RETENTION_SEC = 14 * 86400
_WIB = timezone(timedelta(hours=7))
_ph_lock = threading.Lock()
_ph_rows = []  # [[ts, online], ...]
_ph_started = False


def _ph_load() -> None:
    global _ph_rows
    try:
        data = json.loads(PLAYER_HISTORY_PATH.read_text(encoding="utf-8"))
        _ph_rows = [[int(r[0]), int(r[1])] for r in data
                    if isinstance(r, (list, tuple)) and len(r) >= 2]
    except Exception:
        _ph_rows = []


def _ph_save_locked() -> None:
    PLAYER_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PLAYER_HISTORY_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(_ph_rows), encoding="utf-8")
    os.replace(tmp, PLAYER_HISTORY_PATH)


def _ph_sample() -> None:
    now = int(time.time())
    online = len(ap._online_players())
    with _ph_lock:
        _ph_rows.append([now, online])
        cutoff = now - _PH_RETENTION_SEC
        del _ph_rows[:next((i for i, r in enumerate(_ph_rows)
                            if r[0] >= cutoff), len(_ph_rows))]
        _ph_save_locked()


def _ph_loop() -> None:
    while True:
        try:
            _ph_sample()
        except Exception:
            logger.exception("admin web: sampling pemain gagal")
        time.sleep(60)


def _ph_start() -> None:
    global _ph_started
    if _ph_started:
        return
    _ph_started = True
    _ph_load()
    threading.Thread(target=_ph_loop, daemon=True,
                     name="player-history").start()


def _ph_bucket(rows, start_ts, end_ts):
    vals = [r[1] for r in rows if start_ts <= r[0] < end_ts]
    if not vals:
        return None, None, 0
    return max(vals), round(sum(vals) / len(vals), 1), len(vals)


def _player_history_view() -> dict:
    now = int(time.time())
    with _ph_lock:
        rows = list(_ph_rows)
    try:
        online_now = len(ap._online_players())
    except Exception:
        online_now = rows[-1][1] if rows else 0
    dt_now = datetime.fromtimestamp(now, _WIB)
    hour0 = dt_now.replace(minute=0, second=0, microsecond=0)
    hourly = []
    for i in range(23, -1, -1):
        start = hour0 - timedelta(hours=i)
        sts = int(start.timestamp())
        peak, avg, n = _ph_bucket(rows, sts, sts + 3600)
        hourly.append({"ts": sts, "label": start.strftime("%H") + ".00",
                       "peak": peak, "avg": avg, "samples": n})
    day_names = ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu",
                 "Minggu"]
    today0 = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily = []
    for i in range(6, -1, -1):
        start = today0 - timedelta(days=i)
        sts = int(start.timestamp())
        peak, avg, n = _ph_bucket(rows, sts, sts + 86400)
        daily.append({"ts": sts,
                      "label": day_names[start.weekday()] + " "
                               + str(start.day) + "/" + str(start.month),
                      "peak": peak, "avg": avg, "samples": n})
    last24 = [r[1] for r in rows if r[0] >= now - 86400]
    peaks7 = [d["peak"] for d in daily if d["peak"] is not None]
    return {
        "ok": True,
        "online_now": online_now,
        "peak_today": daily[-1]["peak"],
        "peak_7d": max(peaks7) if peaks7 else None,
        "avg_24h": round(sum(last24) / len(last24), 1) if last24 else None,
        "since_ts": rows[0][0] if rows else None,
        "samples_total": len(rows),
        "hourly": hourly,
        "daily": daily,
    }



# ---------------------------------------------------------------------------
# Password admin (PBKDF2, file 600 di luar repo)
# ---------------------------------------------------------------------------

def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITER
    ).hex()


def _load_or_create_config() -> dict:
    try:
        if CONFIG_FILE.is_file():
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if cfg.get("password_hash") and cfg.get("salt"):
                return cfg
    except Exception:
        logger.exception("admin web: config tidak terbaca, membuat baru")
    password = secrets.token_urlsafe(18)
    salt = secrets.token_bytes(16)
    cfg = {
        "password_hash": _hash_password(password, salt),
        "salt": salt.hex(),
        "iterations": _PBKDF2_ITER,
        # Disimpan agar operator bisa membaca password awalnya di VPS.
        # File mode 600 di luar repo; hapus field ini setelah dicatat
        # bila mau, login tetap jalan dari hash.
        "initial_password": password,
        "created_at": int(time.time()),
    }
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(CONFIG_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (json.dumps(cfg, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(CONFIG_FILE, 0o600)
    logger.info("admin web: password awal dibuat, tersimpan di %s (mode 600)", CONFIG_FILE)
    return cfg


_CONFIG = _load_or_create_config()


def _check_password(password: str) -> bool:
    try:
        salt = bytes.fromhex(_CONFIG["salt"])
        expected = _CONFIG["password_hash"]
    except Exception:
        return False
    return hmac.compare_digest(_hash_password(password or "", salt), expected)


# ---------------------------------------------------------------------------
# Session + CSRF
# ---------------------------------------------------------------------------

def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _session_of(request: Request):
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        return None
    with _sessions_lock:
        sess = _sessions.get(token)
        if not sess:
            return None
        if sess["exp"] <= time.time():
            _sessions.pop(token, None)
            return None
        return sess


def _require_session(request: Request) -> dict:
    sess = _session_of(request)
    if sess is None:
        raise HTTPException(status_code=401, detail="Belum login")
    return sess


def _require_csrf(request: Request) -> dict:
    sess = _require_session(request)
    presented = request.headers.get("x-csrf-token", "")
    if not presented or not hmac.compare_digest(presented, sess["csrf"]):
        raise HTTPException(status_code=403, detail="CSRF token tidak valid")
    return sess


# ---------------------------------------------------------------------------
# Helper data
# ---------------------------------------------------------------------------

def _item_ids() -> set:
    try:
        mtime = ITEM_FILE.stat().st_mtime
    except OSError:
        return set()
    if _item_ids_cache["mtime"] != mtime:
        try:
            data = json.loads(ITEM_FILE.read_text(encoding="utf-8"))
            _item_ids_cache["ids"] = {
                int(e["i_d"]) for e in data["item"]["datas"] if isinstance(e, dict)
            }
            _item_ids_cache["mtime"] = mtime
        except Exception:
            logger.exception("admin web: Item.json tidak terbaca")
            return set()
    return _item_ids_cache["ids"]


_item_names_cache = {"mtime": None, "names": {}}


def _item_names() -> dict:
    """id -> nama item dari String_Simplified (string_item_text)."""
    path = REPO_ROOT / "resources" / "data" / "String_Simplified.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _item_names_cache["mtime"] != mtime:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            _item_names_cache["names"] = {
                int(e["i_d"]): str((e.get("text") or [""])[0])
                for e in data["string_item_text"]["datas"]
                if isinstance(e, dict) and e.get("text")
            }
            _item_names_cache["mtime"] = mtime
        except Exception:
            logger.exception("admin web: String_Simplified tidak terbaca")
            return {}
    return _item_names_cache["names"]


def _player_exists(player_id: int) -> bool:
    try:
        return bool(db.get_players_info(int(player_id), "player_id"))
    except Exception:
        logger.exception("admin web: lookup pemain gagal")
        return False


def _player_detail(player_id: int) -> dict:
    detail = {"player_id": int(player_id), "exists": _player_exists(player_id)}
    if not detail["exists"]:
        return detail
    for field in ("player_name", "level", "world_level"):
        try:
            row = db.get_players_info(int(player_id), field)
            detail[field] = row[0] if row else None
        except Exception:
            detail[field] = None
    online = [p for p in ap._online_players() if p["player_id"] == int(player_id)]
    detail["online"] = bool(online)
    if online:
        detail["scene_id"] = online[0].get("scene_id")
        detail["channel_id"] = online[0].get("channel_id")
    detail["banned"] = ap.is_banned(int(player_id))
    detail["muted"] = ap.is_muted(int(player_id))
    return detail


def _load_uid_map() -> dict:
    try:
        data = json.loads(UID_MAP_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_uid_map(mapping: dict) -> None:
    tmp = UID_MAP_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(mapping), encoding="utf-8")
    os.replace(tmp, UID_MAP_FILE)


def _load_gacha() -> dict:
    return json.loads(GACHA_FILE.read_text(encoding="utf-8"))


def _validate_gacha(data) -> None:
    if not isinstance(data, dict):
        raise ValueError("Gacha.json harus objek JSON")
    for section in ("info", "pool", "reward_pool"):
        sec = data.get(section)
        if not isinstance(sec, dict) or not isinstance(sec.get("datas"), list):
            raise ValueError(f"section '{section}.datas' harus list")
        seen = set()
        for row in sec["datas"]:
            if not isinstance(row, dict) or not isinstance(row.get("i_d"), int):
                raise ValueError(f"baris {section} tanpa i_d integer")
            if row["i_d"] in seen:
                raise ValueError(f"i_d duplikat di {section}: {row['i_d']}")
            seen.add(row["i_d"])


def _save_gacha(data: dict) -> str:
    """Backup dulu, lalu tulis atomik. Mengembalikan nama file backup."""
    _validate_gacha(data)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = BACKUP_DIR / f"Gacha.json.bak-{stamp}-admin"
    backup.write_bytes(GACHA_FILE.read_bytes())
    tmp = GACHA_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, GACHA_FILE)
    return backup.name


# ---------------------------------------------------------------------------
# Manajemen bot Discord + jembatan chat (config bersama ~/.config/
# kaleido-chatbridge.json; token/webhook TIDAK pernah dikembalikan ke panel)
# ---------------------------------------------------------------------------

_BOT_DEFAULTS = {
    "enabled": True,
    "game_to_discord": True,
    "discord_to_game": True,
    "room_id": 1,
    "discord_channel_id": "1575096114552766484",
    "discord_guild_id": "1575091451837157446",
    "uptime_channel_id": "1581346059395792956",
    "discord_name_format": "[Discord] {nama}",
    "rate_per_person_sec": 2.0,
    "rate_global_per_minute": 30,
    "max_game_text": 500,
    "max_discord_text": 200,
    "ignore_commands": True,
    "presence_activity": "Kaleido \u2022 nyanpo.my.id",
    "presence_status": "online",
    "uptime_enabled": True,
    "uptime_edit_interval_min": 5,
}
_BOT_SERVICES = {
    "fih-mod-presence": ("Presence bot",
                         "Menjaga bot fih mod tampil online di Discord."),
    "fih-mod-uptime": ("Poster uptime",
                       "Mengedit embed status server di channel uptime."),
    "fih-mod-chatbridge": ("Jembatan chat",
                           "World Chat Room N <-> channel Discord pasangannya."),
}


def _normalize_bot_mappings(cfg: dict) -> list:
    """Pemetaan room<->channel dari config (tanpa webhook_url).

    Config lama tanpa "mappings": room_id + discord_channel_id jadi
    pemetaan pertama. Room/channel ganda: entri pertama yang menang.
    """
    out, seen_rooms, seen_channels = [], set(), set()
    raw = cfg.get("mappings")
    if isinstance(raw, list) and raw:
        items = raw
    else:
        items = [{"room": cfg.get("room_id", 1),
                  "channel_id": cfg.get("discord_channel_id", ""),
                  "enabled": True}]
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            room = int(item.get("room"))
        except (TypeError, ValueError):
            continue
        channel = str(item.get("channel_id") or "").strip()
        if room < 1 or not channel.isdigit():
            continue
        if room in seen_rooms or channel in seen_channels:
            continue
        seen_rooms.add(room)
        seen_channels.add(channel)
        out.append({"room": room, "channel_id": channel,
                    "enabled": bool(item.get("enabled", True))})
    return out


def _bot_raw_config() -> dict:
    try:
        data = json.loads(BOT_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _bot_config_view() -> dict:
    cfg = dict(_BOT_DEFAULTS)
    data = _bot_raw_config()
    for key in _BOT_DEFAULTS:
        if key in data:
            cfg[key] = data[key]
    merged = dict(cfg)
    merged["mappings"] = data.get("mappings")
    cfg["mappings"] = _normalize_bot_mappings(merged)
    return cfg


def _save_bot_config(updates: dict) -> dict:
    data = {}
    try:
        loaded = json.loads(BOT_CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        pass
    data.update(updates)  # kunci lain (termasuk webhook) dipertahankan
    BOT_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = BOT_CONFIG_FILE.with_suffix(".json.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, BOT_CONFIG_FILE)
    os.chmod(BOT_CONFIG_FILE, 0o600)
    return _bot_config_view()


def _bot_services() -> list:
    out = []
    for unit, (label, desc) in _BOT_SERVICES.items():
        info = {"unit": unit, "label": label, "desc": desc,
                "active": False, "state": "tidak diketahui", "since": ""}
        try:
            r = subprocess.run(
                ["systemctl", "--user", "show", unit,
                 "-p", "ActiveState", "-p", "SubState",
                 "-p", "ActiveEnterTimestamp"],
                capture_output=True, text=True, timeout=10)
            props = dict(line.split("=", 1) for line in
                         r.stdout.splitlines() if "=" in line)
            info["active"] = props.get("ActiveState") == "active"
            info["state"] = props.get("SubState") or props.get(
                "ActiveState", "tidak diketahui")
            info["since"] = props.get("ActiveEnterTimestamp", "")
        except Exception:
            logger.exception("admin web: status layanan %s gagal", unit)
        out.append(info)
    return out


_bot_info_cache: dict = {"at": 0.0, "bot": None, "channels": []}


def _discord_api(token: str, path: str):
    """GET Discord API; return (status, json|None). Token tidak dilog."""
    req = urllib.request.Request(
        f"https://discord.com/api/v10{path}", method="GET",
        headers={"Authorization": f"Bot {token}",
                 "User-Agent": "KaleidoAdmin/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        exc.read()
        return exc.code, None
    except Exception:
        return 0, None


def _read_bot_token() -> str:
    try:
        token = BOT_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return token[4:].strip() if token.startswith("Bot ") else token


def _bot_identity_and_channels(force: bool = False) -> dict:
    """Bot aktif (nama+id) + channel teks guild; cache 60 dtk."""
    now = time.time()
    if not force and now - _bot_info_cache["at"] < 60:
        return {"bot": _bot_info_cache["bot"],
                "channels": _bot_info_cache["channels"]}
    bot, channels = None, []
    token = _read_bot_token()
    if token:
        status, me = _discord_api(token, "/users/@me")
        if status == 200 and isinstance(me, dict):
            bot = {"id": str(me.get("id", "")),
                   "username": str(me.get("username", "")),
                   "name": str(me.get("global_name")
                               or me.get("username", ""))}
        guild_id = str(_bot_config_view().get("discord_guild_id", ""))
        if guild_id.isdigit():
            status, chans = _discord_api(
                token, f"/guilds/{guild_id}/channels")
            if status == 200 and isinstance(chans, list):
                text = [c for c in chans if isinstance(c, dict)
                        and c.get("type") in (0, 5)]
                text.sort(key=lambda c: (c.get("position", 0),
                                         str(c.get("name", ""))))
                channels = [{"id": str(c.get("id", "")),
                             "name": str(c.get("name", ""))}
                            for c in text if str(c.get("id", "")).isdigit()]
    _bot_info_cache.update(at=now, bot=bot, channels=channels)
    return {"bot": bot, "channels": channels}


# ---------------------------------------------------------------------------
# Model request
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=200)


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=1, max_length=200)
    new_password2: str = Field(..., min_length=1, max_length=200)


class PlayerRef(BaseModel):
    player_id: int = Field(..., gt=0)


class ModerateRequest(BaseModel):
    player_id: int = Field(..., gt=0)
    reason: str = Field(default="", max_length=200)
    duration_minutes: int | None = Field(default=None, gt=0, le=60 * 24 * 365)


class GiveRequest(BaseModel):
    player_id: int = Field(..., gt=0)
    item_id: int = Field(..., gt=0)
    num: int = Field(default=1, gt=0, le=9999)


class MailItem(BaseModel):
    item_id: int = Field(..., gt=0)
    num: int = Field(default=1, gt=0, le=9999)


class MailRequest(BaseModel):
    player_id: int = Field(..., gt=0)
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=1000)
    items: list[MailItem] = Field(..., min_length=1, max_length=8)


class MappingRequest(BaseModel):
    sdk_uid: str = Field(..., min_length=1, max_length=32)
    player_id: int = Field(..., gt=0)


class MappingDeleteRequest(BaseModel):
    sdk_uid: str = Field(..., min_length=1, max_length=32)


class AnnounceRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)


class ConsoleRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=200)


class GachaBannerRequest(BaseModel):
    banner_id: int
    fields: dict


class GachaRewardPoolRequest(BaseModel):
    pool_id: int
    item_ids: list[int] = Field(..., max_length=500)


class BotMappingRequest(BaseModel):
    room: int = Field(..., ge=1, le=9999)
    channel_id: str = Field(..., pattern=r"^\d{5,25}$")
    enabled: bool = True


class BotSettingsRequest(BaseModel):
    enabled: bool
    game_to_discord: bool
    discord_to_game: bool
    discord_name_format: str = Field(..., min_length=3, max_length=60)
    rate_per_person_sec: float = Field(..., ge=0, le=60)
    rate_global_per_minute: int = Field(..., ge=1, le=600)
    max_game_text: int = Field(..., ge=10, le=1900)
    max_discord_text: int = Field(..., ge=10, le=500)
    ignore_commands: bool
    presence_activity: str = Field(..., min_length=1, max_length=128)
    presence_status: str = Field(..., pattern="^(online|idle|dnd)$")
    uptime_enabled: bool
    uptime_edit_interval_min: int = Field(..., ge=1, le=120)
    discord_channel_id: str = Field(default="", pattern=r"^(\d{5,25})?$")
    mappings: list[BotMappingRequest] = Field(default_factory=list,
                                               max_length=20)
    discord_guild_id: str = Field(..., pattern=r"^\d{5,25}$")
    uptime_channel_id: str = Field(..., pattern=r"^\d{5,25}$")


class BotServiceRequest(BaseModel):
    unit: str = Field(..., min_length=1, max_length=64)


class BotTokenRequest(BaseModel):
    token: str = Field(default="", max_length=300)


class GachaJsonRequest(BaseModel):
    content: str = Field(..., min_length=2, max_length=2_000_000)


# Field banner yang aman diedit per-field (whitelist).
_BANNER_EDITABLE = {
    "index": int,
    "opening_time": (str, type(None)),
    "closing_time": (str, type(None)),
    "consume_item1_num": int,
    "consume_item2_num": int,
    "big_guarantee_pool_i_d": int,
    "character_i_d1": (int, type(None)),
    "new_show_type": int,
    "max_times": int,
}

_CONSOLE_WHITELIST = ("players", "save")


# ---------------------------------------------------------------------------
# Registrasi rute ke app utama
# ---------------------------------------------------------------------------

def register(app: FastAPI) -> None:
    _ph_start()
    @app.get("/admin", response_class=HTMLResponse)
    @app.get("/admin/", response_class=HTMLResponse)
    async def admin_page(request: Request):
        return HTMLResponse(_ADMIN_HTML)

    @app.post("/admin/api/login")
    async def admin_login(req: LoginRequest, request: Request):
        ip = ap._client_ip(request)
        if ap._is_locked_out(ip):
            raise HTTPException(status_code=429, detail="Terlalu banyak percobaan. Coba lagi nanti.")
        if not _check_password(req.password):
            ap._record_failed(ip)
            ap._audit(request, "web_login", {}, ok=False)
            raise HTTPException(status_code=401, detail="Password salah")
        ap._record_success(ip)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        with _sessions_lock:
            _sessions[token] = {"exp": time.time() + SESSION_TTL_SEC, "csrf": csrf}
        ap._audit(request, "web_login", {})
        resp = JSONResponse({"ok": True, "csrf": csrf})
        resp.set_cookie(
            COOKIE_NAME, token, max_age=SESSION_TTL_SEC, httponly=True,
            samesite="lax", secure=_is_https(request), path="/admin",
        )
        return resp

    @app.post("/admin/api/logout")
    async def admin_logout(request: Request):
        _require_csrf(request)
        token = request.cookies.get(COOKIE_NAME, "")
        with _sessions_lock:
            _sessions.pop(token, None)
        ap._audit(request, "web_logout", {})
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/admin")
        return resp

    @app.post("/admin/api/change-password")
    async def admin_change_password(req: ChangePasswordRequest, request: Request):
        _require_csrf(request)
        if not _check_password(req.old_password):
            ap._audit(request, "web_change_password", {}, ok=False)
            raise HTTPException(status_code=400, detail="Password lama salah. Coba ingat lagi ya.")
        if len(req.new_password) < 8:
            raise HTTPException(status_code=400, detail="Password baru minimal 8 karakter.")
        if req.new_password != req.new_password2:
            raise HTTPException(status_code=400, detail="Password baru dan ulangannya tidak sama.")
        if req.new_password == req.old_password:
            raise HTTPException(status_code=400, detail="Password baru sama dengan yang lama. Pilih yang lain ya.")
        salt = secrets.token_bytes(16)
        cfg = dict(_CONFIG)
        cfg["password_hash"] = _hash_password(req.new_password, salt)
        cfg["salt"] = salt.hex()
        cfg["iterations"] = _PBKDF2_ITER
        cfg.pop("initial_password", None)
        cfg["changed_at"] = int(time.time())
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (json.dumps(cfg, indent=2) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, CONFIG_FILE)
        os.chmod(CONFIG_FILE, 0o600)
        _CONFIG.clear()
        _CONFIG.update(cfg)
        current = request.cookies.get(COOKIE_NAME, "")
        with _sessions_lock:
            for tok in [t for t in _sessions if t != current]:
                _sessions.pop(tok, None)
        ap._audit(request, "web_change_password", {})
        return {"ok": True, "msg": "Password admin berhasil diganti. Sesi lain sudah dikeluarkan, kamu tetap masuk di sini."}

    @app.get("/admin/api/me")
    async def admin_me(request: Request):
        sess = _require_session(request)
        return {"ok": True, "csrf": sess["csrf"]}

    @app.get("/admin/api/status")
    async def admin_status(request: Request):
        _require_session(request)
        versions = {}
        try:
            versions = json.loads(CLIENT_VERSIONS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
        moderation = ap._load_moderation()
        try:
            gacha = _load_gacha()
            banner_count = len(gacha["info"]["datas"])
        except Exception:
            banner_count = None
        return {
            "ok": True,
            "pid": os.getpid(),
            "uptime_sec": int(time.time() - _BOOT_TS),
            "online": len(ap._online_players()),
            "client_versions": versions,
            "bans": len(moderation.get("bans", {})),
            "mutes": len(moderation.get("mutes", {})),
            "uid_mappings": len(_load_uid_map()),
            "gacha_banners": banner_count,
        }

    @app.get("/admin/api/player-history")
    async def admin_player_history(request: Request):
        _require_session(request)
        return _player_history_view()

    @app.get("/admin/api/players")
    async def admin_players(request: Request, q: str = ""):
        _require_session(request)
        players = ap._online_players()
        for p in players:
            p["banned"] = ap.is_banned(p["player_id"])
            p["muted"] = ap.is_muted(p["player_id"])
        result = {"ok": True, "players": players}
        q = (q or "").strip()
        if q:
            found = None
            if q.isdigit():
                found = _player_detail(int(q))
            else:
                for p in players:
                    if q.lower() in str(p.get("player_name") or "").lower():
                        found = _player_detail(p["player_id"])
                        break
                if found is None:
                    found = {"exists": False, "note": "Nama hanya dicari di pemain online; pakai player_id untuk pemain offline."}
            result["search"] = found
        return result

    @app.post("/admin/api/kick")
    async def admin_kick(req: PlayerRef, request: Request):
        _require_csrf(request)
        ap._kick_player(req.player_id)
        ap._audit(request, "web_kick", {"player_id": req.player_id})
        return {"ok": True, "player_id": req.player_id}

    def _moderate(section: str, req: ModerateRequest, request: Request):
        now_ms = int(time.time() * 1000)
        until_ms = None if req.duration_minutes is None else now_ms + req.duration_minutes * 60000
        data = ap._load_moderation()
        data[section][str(req.player_id)] = {
            "player_id": req.player_id, "reason": req.reason,
            "until_ms": until_ms, "at": now_ms,
        }
        ap._save_moderation(data)
        if section == "bans":
            ap._kick_player(req.player_id)
        ap._audit(request, f"web_{section[:-1]}",
                  {"player_id": req.player_id, "reason": req.reason, "until_ms": until_ms})
        return {"ok": True, "player_id": req.player_id, "until_ms": until_ms}

    def _unmoderate(section: str, req: PlayerRef, request: Request):
        data = ap._load_moderation()
        removed = data[section].pop(str(req.player_id), None) is not None
        ap._save_moderation(data)
        ap._audit(request, f"web_un{section[:-1]}",
                  {"player_id": req.player_id, "removed": removed})
        return {"ok": True, "player_id": req.player_id, "removed": removed}

    @app.post("/admin/api/ban")
    async def admin_ban(req: ModerateRequest, request: Request):
        _require_csrf(request)
        return _moderate("bans", req, request)

    @app.post("/admin/api/unban")
    async def admin_unban(req: PlayerRef, request: Request):
        _require_csrf(request)
        return _unmoderate("bans", req, request)

    @app.post("/admin/api/mute")
    async def admin_mute(req: ModerateRequest, request: Request):
        _require_csrf(request)
        return _moderate("mutes", req, request)

    @app.post("/admin/api/unmute")
    async def admin_unmute(req: PlayerRef, request: Request):
        _require_csrf(request)
        return _unmoderate("mutes", req, request)

    @app.get("/admin/api/moderation")
    async def admin_moderation(request: Request):
        _require_session(request)
        data = ap._load_moderation()
        if ap._prune_expired(data):
            try:
                ap._save_moderation(data)
            except Exception:
                logger.exception("admin web: prune moderation gagal")
        return {
            "ok": True,
            "bans": sorted(data["bans"].values(), key=lambda e: e["player_id"]),
            "mutes": sorted(data["mutes"].values(), key=lambda e: e["player_id"]),
        }

    @app.post("/admin/api/give")
    async def admin_give(req: GiveRequest, request: Request):
        _require_csrf(request)
        if req.item_id not in _item_ids():
            raise HTTPException(status_code=400, detail=f"item_id {req.item_id} tidak ada di Item.json")
        if not _player_exists(req.player_id):
            raise HTTPException(status_code=404, detail="Pemain tidak ditemukan")
        online = any(p["player_id"] == req.player_id for p in ap._online_players())
        if not online:
            raise HTTPException(status_code=409, detail="Pemain offline; give butuh online. Pakai Mail untuk offline.")
        cmd_exec.cmd_exec(f"give {req.player_id} {req.item_id} {req.num}")
        ap._audit(request, "web_give",
                  {"player_id": req.player_id, "item_id": req.item_id, "num": req.num})
        return {"ok": True}

    @app.post("/admin/api/mail")
    async def admin_mail(req: MailRequest, request: Request):
        _require_csrf(request)
        if "|" in req.title or "|" in req.content:
            raise HTTPException(status_code=400, detail="Judul/isi tidak boleh mengandung '|'")
        ids = _item_ids()
        for it in req.items:
            if it.item_id not in ids:
                raise HTTPException(status_code=400, detail=f"item_id {it.item_id} tidak ada di Item.json")
        if not _player_exists(req.player_id):
            raise HTTPException(status_code=404, detail="Pemain tidak ditemukan")
        items = [{"item_id": it.item_id, "num": it.num} for it in req.items]
        ap._send_mail(req.player_id, req.title.strip(), req.content.strip(), items)
        ap._audit(request, "web_mail",
                  {"player_id": req.player_id, "title": req.title, "items": items})
        return {"ok": True}

    @app.get("/admin/api/mapping")
    async def admin_mapping_list(request: Request):
        _require_session(request)
        return {"ok": True, "mapping": _load_uid_map()}

    @app.post("/admin/api/mapping")
    async def admin_mapping_add(req: MappingRequest, request: Request):
        _require_csrf(request)
        uid = req.sdk_uid.strip()
        if not uid.isdigit():
            raise HTTPException(status_code=400, detail="sdk_uid harus angka")
        if not _player_exists(req.player_id):
            raise HTTPException(status_code=404, detail="player_id tidak ditemukan")
        mapping = _load_uid_map()
        mapping[uid] = req.player_id
        _save_uid_map(mapping)
        ap._audit(request, "web_mapping_add", {"sdk_uid": uid, "player_id": req.player_id})
        return {"ok": True, "mapping": mapping}

    @app.post("/admin/api/mapping/delete")
    async def admin_mapping_delete(req: MappingDeleteRequest, request: Request):
        _require_csrf(request)
        mapping = _load_uid_map()
        removed = mapping.pop(req.sdk_uid.strip(), None) is not None
        _save_uid_map(mapping)
        ap._audit(request, "web_mapping_delete", {"sdk_uid": req.sdk_uid, "removed": removed})
        return {"ok": True, "removed": removed, "mapping": mapping}

    @app.get("/admin/api/items")
    async def admin_items(request: Request, q: str = ""):
        _require_session(request)
        q = (q or "").strip().lower()
        if len(q) < 1:
            return {"ok": True, "items": []}
        aliases = {"gold": 101, "emas": 101, "starstone": 102,
                   "rhombite": 108, "vitality": 10, "stamina": 10}
        names = _item_names()
        out = []
        for item_id, name in names.items():
            alias_hit = any(a in q or q in a for a, i in aliases.items() if i == item_id)
            if q in name.lower() or q == str(item_id) or alias_hit:
                label = name
                for a, i in aliases.items():
                    if i == item_id and a in ("gold", "starstone", "rhombite"):
                        label = f"{name} ({a})"
                icon = f"/admin/icons/{item_id}.webp" if (ICON_DIR / f"{item_id}.webp").is_file() else None
                out.append({"item_id": item_id, "name": label, "icon": icon})
            if len(out) >= 20:
                break
        out.sort(key=lambda e: e["item_id"])
        return {"ok": True, "items": out}

    @app.get("/admin/icons/{item_id:int}.webp")
    async def admin_item_icon(item_id: int, request: Request):
        _require_session(request)
        path = ICON_DIR / f"{item_id}.webp"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Ikon tidak ada")
        return FileResponse(path, media_type="image/webp",
                            headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/admin/api/gacha")
    async def admin_gacha(request: Request):
        _require_session(request)
        try:
            data = _load_gacha()
        except Exception:
            raise HTTPException(status_code=500, detail="Gacha.json tidak terbaca")
        return {
            "ok": True,
            "banners": data["info"]["datas"],
            "pools": data["pool"]["datas"],
            "reward_pools": [
                {"i_d": r["i_d"], "item_ids": [i.get("item_i_d") for i in r.get("items", [])]}
                for r in data["reward_pool"]["datas"]
            ],
            "editable_fields": sorted(_BANNER_EDITABLE.keys()),
            "note": "Perubahan Gacha.json live setelah restart server (resource di-cache saat boot).",
        }

    @app.post("/admin/api/gacha/banner")
    async def admin_gacha_banner(req: GachaBannerRequest, request: Request):
        _require_csrf(request)
        for key, value in req.fields.items():
            if key not in _BANNER_EDITABLE:
                raise HTTPException(status_code=400, detail=f"Field '{key}' tidak boleh diedit")
            if value is not None and not isinstance(value, _BANNER_EDITABLE[key]) or isinstance(value, bool):
                raise HTTPException(status_code=400, detail=f"Field '{key}' tipe salah")
        data = _load_gacha()
        row = next((r for r in data["info"]["datas"] if r["i_d"] == req.banner_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Banner tidak ditemukan")
        before = {k: row.get(k) for k in req.fields}
        for key, value in req.fields.items():
            if value is None:
                row.pop(key, None)
            else:
                row[key] = value
        backup = _save_gacha(data)
        ap._audit(request, "web_gacha_banner",
                  {"banner_id": req.banner_id, "before": before, "after": req.fields, "backup": backup})
        return {"ok": True, "backup": backup,
                "note": "Tersimpan. Live setelah restart server."}

    @app.post("/admin/api/gacha/reward-pool")
    async def admin_gacha_reward_pool(req: GachaRewardPoolRequest, request: Request):
        _require_csrf(request)
        ids = _item_ids()
        bad = [i for i in req.item_ids if i not in ids]
        if bad:
            raise HTTPException(status_code=400, detail=f"item_id tidak ada di Item.json: {bad[:10]}")
        data = _load_gacha()
        row = next((r for r in data["reward_pool"]["datas"] if r["i_d"] == req.pool_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Reward pool tidak ditemukan")
        before_count = len(row.get("items", []))
        row["items"] = [{"item_i_d": i} for i in req.item_ids]
        backup = _save_gacha(data)
        ap._audit(request, "web_gacha_reward_pool",
                  {"pool_id": req.pool_id, "before_count": before_count,
                   "after_count": len(req.item_ids), "backup": backup})
        return {"ok": True, "backup": backup,
                "note": "Tersimpan. Live setelah restart server."}

    @app.post("/admin/api/gacha/json")
    async def admin_gacha_json(req: GachaJsonRequest, request: Request):
        _require_csrf(request)
        try:
            data = json.loads(req.content)
            _validate_gacha(data)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"JSON tidak valid: {e}")
        old = _load_gacha()
        diff = {
            sec: {"before": len(old[sec]["datas"]), "after": len(data[sec]["datas"])}
            for sec in ("info", "pool", "reward_pool")
        }
        backup = _save_gacha(data)
        ap._audit(request, "web_gacha_json", {"diff": diff, "backup": backup})
        return {"ok": True, "backup": backup, "diff": diff,
                "note": "Tersimpan. Live setelah restart server."}

    @app.post("/admin/api/announce")
    async def admin_announce(req: AnnounceRequest, request: Request):
        _require_csrf(request)
        sent = ap._announce(req.text.strip())
        ap._audit(request, "web_announce", {"text": req.text.strip(), "sent_to": sent})
        return {"ok": True, "sent_to": sent}

    @app.post("/admin/api/console")
    async def admin_console(req: ConsoleRequest, request: Request):
        _require_csrf(request)
        verb = req.command.strip().split()[0] if req.command.strip() else ""
        if verb not in _CONSOLE_WHITELIST or req.command.strip() != verb:
            ap._audit(request, "web_console", {"command": req.command}, ok=False)
            raise HTTPException(
                status_code=400,
                detail=f"Perintah tidak diizinkan. Whitelist: {', '.join(_CONSOLE_WHITELIST)}")
        cmd_exec.cmd_exec(verb)
        ap._audit(request, "web_console", {"command": verb})
        result = {"ok": True, "command": verb}
        if verb == "players":
            result["players"] = ap._online_players()
        return result

    @app.get("/admin/api/bot")
    async def admin_bot(request: Request):
        _require_session(request)
        info = _bot_identity_and_channels()
        return {"ok": True, "settings": _bot_config_view(),
                "services": _bot_services(), "bot": info["bot"],
                "channels": info["channels"]}

    @app.post("/admin/api/bot/settings")
    async def admin_bot_settings(req: BotSettingsRequest, request: Request):
        _require_csrf(request)
        if "{nama}" not in req.discord_name_format:
            raise HTTPException(
                status_code=400,
                detail="Format nama harus mengandung {nama}, "
                       "contoh: [Discord] {nama}")
        # Validasi pemetaan: room unik, channel unik, room >= 1
        # (room >= 1 juga dijaga model).
        rooms = [m.room for m in req.mappings]
        channels = [m.channel_id for m in req.mappings]
        if len(set(rooms)) != len(rooms):
            raise HTTPException(
                status_code=400,
                detail="Nomor room ganda di daftar pemetaan. "
                       "Tiap room hanya boleh satu channel.")
        if len(set(channels)) != len(channels):
            raise HTTPException(
                status_code=400,
                detail="Channel Discord ganda di daftar pemetaan. "
                       "Tiap channel hanya boleh satu room.")
        updates = req.model_dump()
        updates["discord_name_format"] = req.discord_name_format.strip()
        updates["presence_activity"] = req.presence_activity.strip()
        before = _bot_config_view()
        # Pertahankan webhook per channel yang sudah ada; channel baru
        # webhook-nya dibuat bot otomatis pada pesan pertama.
        raw_before = _bot_raw_config()
        merged_before = dict(before)
        merged_before["mappings"] = raw_before.get("mappings")
        webhook_by_channel = {}
        raw_maps = raw_before.get("mappings")
        if isinstance(raw_maps, list):
            for item in raw_maps:
                if isinstance(item, dict) and item.get("webhook_url"):
                    webhook_by_channel[str(item.get("channel_id"))] = \
                        str(item["webhook_url"])
        if not webhook_by_channel and raw_before.get("webhook_url"):
            legacy_channel = str(raw_before.get("webhook_channel_id")
                                 or before.get("discord_channel_id") or "")
            webhook_by_channel[legacy_channel] = \
                str(raw_before["webhook_url"])
        mappings = [{
            "room": m.room,
            "channel_id": m.channel_id,
            "enabled": m.enabled,
            "webhook_url": webhook_by_channel.get(m.channel_id, ""),
        } for m in req.mappings]
        updates["mappings"] = mappings
        # Sinkronkan kunci legacy ke pemetaan pertama (kompatibilitas).
        if mappings:
            updates["room_id"] = mappings[0]["room"]
            updates["discord_channel_id"] = mappings[0]["channel_id"]
            updates["webhook_url"] = mappings[0]["webhook_url"]
            updates["webhook_channel_id"] = (
                mappings[0]["channel_id"] if mappings[0]["webhook_url"]
                else "")
        else:
            updates["discord_channel_id"] = \
                str(before.get("discord_channel_id") or "")
        settings = _save_bot_config(updates)
        if str(before.get("discord_guild_id")) != req.discord_guild_id:
            _bot_info_cache["at"] = 0.0
        ap._audit(request, "web_bot_settings", {"settings": settings})
        return {"ok": True, "settings": settings,
                "msg": "Pengaturan bot tersimpan. Jembatan chat berlaku "
                       "langsung; presence & poster uptime berlaku setelah "
                       "layanannya direstart dari kartu Status Layanan."}

    @app.post("/admin/api/bot/service/restart")
    async def admin_bot_service_restart(req: BotServiceRequest,
                                        request: Request):
        _require_csrf(request)
        if req.unit not in _BOT_SERVICES:
            ap._audit(request, "web_bot_service_restart",
                      {"unit": req.unit}, ok=False)
            raise HTTPException(status_code=400,
                                detail="Layanan tidak dikenal.")
        try:
            r = subprocess.run(
                ["systemctl", "--user", "restart", req.unit],
                capture_output=True, text=True, timeout=60)
            ok = r.returncode == 0
        except Exception:
            logger.exception("admin web: restart %s gagal", req.unit)
            ok = False
        ap._audit(request, "web_bot_service_restart",
                  {"unit": req.unit}, ok=ok)
        label = _BOT_SERVICES[req.unit][0]
        if not ok:
            raise HTTPException(
                status_code=500,
                detail=f"Layanan {label} gagal direstart. "
                       "Coba lagi sebentar lagi ya.")
        return {"ok": True, "services": _bot_services(),
                "msg": f"Layanan {label} berhasil direstart."}

    @app.post("/admin/api/bot/token")
    async def admin_bot_token(req: BotTokenRequest, request: Request):
        _require_csrf(request)
        new_token = req.token.strip()
        if new_token.startswith("Bot "):
            new_token = new_token[4:].strip()
        if not new_token:
            return {"ok": True,
                    "msg": "Token kosong, bot tidak berubah."}
        status, me = _discord_api(new_token, "/users/@me")
        if status != 200 or not isinstance(me, dict) or not me.get("bot"):
            ap._audit(request, "web_bot_token", {"valid": False}, ok=False)
            raise HTTPException(
                status_code=400,
                detail="Token tidak valid atau bukan token bot. "
                       "Bot lama tetap dipakai, tidak ada yang berubah.")
        bot = {"id": str(me.get("id", "")),
               "username": str(me.get("username", "")),
               "name": str(me.get("global_name")
                           or me.get("username", ""))}
        BOT_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = BOT_TOKEN_FILE.with_suffix(".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (new_token + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, BOT_TOKEN_FILE)
        os.chmod(BOT_TOKEN_FILE, 0o600)
        # Webhook dibuat bot lama; kosongkan semua agar dibuat ulang
        # bot baru per channel.
        raw_cfg = _bot_raw_config()
        cleared = []
        if isinstance(raw_cfg.get("mappings"), list):
            for item in raw_cfg["mappings"]:
                if isinstance(item, dict):
                    item = dict(item)
                    item["webhook_url"] = ""
                    cleared.append(item)
        _save_bot_config({"webhook_url": "", "webhook_channel_id": "",
                          "mappings": cleared})
        restarted, failed = [], []
        for unit in _BOT_SERVICES:
            try:
                r = subprocess.run(
                    ["systemctl", "--user", "restart", unit],
                    capture_output=True, text=True, timeout=60)
                (restarted if r.returncode == 0 else failed).append(unit)
            except Exception:
                logger.exception("admin web: restart %s gagal", unit)
                failed.append(unit)
        _bot_info_cache["at"] = 0.0
        ap._audit(request, "web_bot_token",
                  {"bot_id": bot["id"], "bot_name": bot["name"],
                   "restarted": restarted, "failed": failed},
                  ok=not failed)
        msg = (f"Bot diganti ke {bot['name']} ({bot['id']}) dan "
               "layanan bot direstart.")
        if failed:
            msg += (" Sebagian layanan gagal direstart: "
                    + ", ".join(failed) + ".")
        info = _bot_identity_and_channels(force=True)
        return {"ok": True, "bot": info["bot"],
                "channels": info["channels"],
                "services": _bot_services(), "msg": msg}


_ADMIN_HTML = r"""<!doctype html>
<html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kaleido Admin</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&display=swap');
:root{
 --page:#f6f4ee;--panel:#ffffff;--ink:#0b0b0f;--on:#0b0b0f;--muted:#4a4a52;
 --lilac:#c4b5fd;--mint:#86efac;--coral:#fda4af;--butter:#fde68a;--sky:#93c5fd;
 --edge:#000000;--sh:#000000;--bw:3px;--r:14px;
}
@supports (color: oklch(0.7 0.1 300)){
 :root{
  --page:oklch(0.965 0.012 90);--panel:oklch(1 0 0);--ink:oklch(0.16 0.01 285);
  --lilac:oklch(0.82 0.11 296);--mint:oklch(0.89 0.13 155);--coral:oklch(0.83 0.10 15);
  --butter:oklch(0.92 0.11 95);--sky:oklch(0.83 0.09 250);
 }
}
*{box-sizing:border-box}
/* Scrollbar kustom gaya panel (bukan bawaan browser) */
html{scrollbar-width:thin;scrollbar-color:#93c5fd #f6f4ee;scrollbar-gutter:stable;overflow-y:scroll}
*{scrollbar-width:thin;scrollbar-color:#93c5fd #f6f4ee}
::-webkit-scrollbar{width:12px;height:12px}
::-webkit-scrollbar-track{background:#f6f4ee;border-left:2px solid #000}
::-webkit-scrollbar-thumb{background:#93c5fd;border:2px solid #000;border-radius:999px}
::-webkit-scrollbar-thumb:hover{background:#fde68a}
::-webkit-scrollbar-thumb:active{background:#c4b5fd}
::-webkit-scrollbar-corner{background:#f6f4ee}
@media (max-width:720px){::-webkit-scrollbar{width:8px;height:8px}}
body{margin:0;background:var(--page);color:var(--ink);
 font-family:'Space Grotesk','Sora',ui-sans-serif,system-ui,sans-serif}
header{position:sticky;top:0;z-index:5;background:var(--sky);color:var(--on);
 border-bottom:var(--bw) solid var(--edge);padding:1rem 1.15rem;
 display:flex;justify-content:space-between;align-items:center;gap:.75rem 1rem;flex-wrap:wrap}
.hdr-left{display:flex;align-items:center;gap:.75rem;flex-wrap:wrap}
h1{margin:0;font-size:clamp(1.35rem,3vw,1.9rem);font-weight:700;letter-spacing:-.02em}
h2{margin:0 0 .35rem;font-size:1.05rem;font-weight:700;letter-spacing:-.01em}
.hdr-chip{background:var(--panel);color:var(--ink);border:var(--bw) solid var(--edge);
 border-radius:999px;box-shadow:3px 3px 0 var(--sh);padding:.3rem .85rem;
 font-size:.85rem;font-weight:700;font-variant-numeric:tabular-nums}
header button{margin:0}
/* Bento grid: 12 kolom desktop (dipertahankan) */
main{max-width:84rem;margin:0 auto;padding:clamp(1rem,2.6vw,2rem);
 display:grid;grid-template-columns:repeat(12,1fr);
 gap:clamp(.9rem,1.6vw,1.25rem);align-items:start}
/* Kartu PUTIH, aksen pastel sebagai strip atas (pola callout referensi) */
.card{--accent:var(--butter);background:linear-gradient(var(--accent) 0 12px,var(--panel) 12px);
 color:var(--ink);border:var(--bw) solid var(--edge);border-radius:var(--r);
 box-shadow:5px 5px 0 var(--sh);padding:1.6rem 1.15rem 1.25rem;min-width:0}
.card.pink{--accent:var(--coral)}.card.mint{--accent:var(--mint)}
.card.blue{--accent:var(--sky)}.card.cream{--accent:var(--butter)}
.card.lav{--accent:var(--lilac)}.card.peach{--accent:var(--coral)}
.b-guide{grid-column:span 12}.b-dash{grid-column:span 12}.b-ph{grid-column:span 12}.b-players{grid-column:span 12}
.b-give{grid-column:span 6}.b-mail{grid-column:span 6}.b-map{grid-column:span 12}
.b-gacha{grid-column:span 12}.b-ann{grid-column:span 7}.b-console{grid-column:span 5}
.b-pass{grid-column:span 5}.b-result{grid-column:span 7}
.b-bot-svc{grid-column:span 12}.b-bot-account{grid-column:span 5}
.b-bot-bridge{grid-column:span 7}
.b-bot-presence{grid-column:span 5}.b-bot-uptime{grid-column:span 7}
.desc{font-size:.9rem;font-weight:500;line-height:1.55;margin:0 0 .5rem;color:var(--muted)}
.desc b{color:var(--ink)}
.help{font-size:.8rem;font-weight:500;color:var(--muted);margin:.25rem 0 0;line-height:1.5}
label{display:block;font-size:.85rem;font-weight:700;margin:.75rem 0 .25rem}
.req{color:#b91c1c}
input,textarea,select{width:100%;padding:.6rem .7rem;border:var(--bw) solid var(--edge);
 border-radius:10px;font:inherit;font-weight:500;background:var(--panel);color:var(--ink)}
input::placeholder,textarea::placeholder{color:var(--muted);opacity:.75}
input:focus-visible,textarea:focus-visible,select:focus-visible{
 outline:3px solid var(--edge);outline-offset:2px}
/* Tombol fisik: hover/active translate + shadow menyusut (referensi) */
button{margin:.75rem .4rem 0 0;padding:.6rem 1rem;border:var(--bw) solid var(--edge);
 border-radius:10px;box-shadow:4px 4px 0 var(--sh);font:inherit;font-weight:700;
 cursor:pointer;background:var(--butter);color:var(--on);
 transition:translate .14s ease,box-shadow .14s ease,background .14s ease}
button:hover{translate:1px 1px;box-shadow:3px 3px 0 var(--sh)}
button:active{translate:2px 2px;box-shadow:2px 2px 0 var(--sh)}
button:focus-visible{outline:3px solid var(--edge);outline-offset:2px}
button:disabled{opacity:.55;cursor:wait;translate:none;box-shadow:4px 4px 0 var(--sh)}
button.pink{background:var(--coral)}button.mint{background:var(--mint)}
button.blue{background:var(--sky)}button.red{background:var(--coral)}
pre{background:var(--ink);color:var(--mint);border:var(--bw) solid var(--edge);
 border-radius:10px;padding:.75rem;overflow:auto;max-height:320px;
 font-size:.8rem;white-space:pre-wrap}
/* Statistik dashboard: tile pastel penuh seperti stat referensi */
#stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(105px,1fr));gap:.75rem;margin:.75rem 0}
.stat{border:var(--bw) solid var(--edge);border-radius:var(--r);
 box-shadow:5px 5px 0 var(--sh);padding:.8rem .6rem;font-weight:700;
 text-align:center;font-size:.95rem;color:var(--on);font-variant-numeric:tabular-nums;
 background:var(--panel)}
.stat:nth-child(1){background:var(--butter)}
.stat:nth-child(2){background:var(--mint)}
.stat:nth-child(3){background:var(--coral)}
.stat:nth-child(4){background:var(--panel);color:var(--ink)}
.stat:nth-child(5){background:var(--lilac)}
table{width:100%;border-collapse:collapse;font-size:.92rem;background:var(--panel)}
td,th{text-align:start;padding:.7rem .6rem;border-bottom:2px solid var(--edge)}
th{font-size:.74rem;font-weight:700;letter-spacing:.12em;text-transform:uppercase;
 border-bottom:var(--bw) solid var(--edge);background:var(--panel)}
td{font-weight:500}
tr.clickable{cursor:pointer}
tr.clickable:hover td{background:var(--butter);color:var(--on)}
.chip{display:inline-block;border:2px solid var(--edge);border-radius:999px;
 padding:.15rem .65rem;margin:2px;font-size:.8rem;font-weight:700;
 background:var(--panel);color:var(--ink);cursor:pointer}
.dot{display:inline-block;width:12px;height:12px;border:2px solid var(--edge);
 border-radius:50%;vertical-align:-1px;margin-right:4px}
#login{max-width:420px;margin:60px auto;padding:0 16px}.hidden{display:none}
#msg{font-weight:700;margin-top:.6rem;white-space:pre-wrap}
.results{margin-top:.4rem}
.results button{display:flex;align-items:center;gap:.6rem}
.itemthumb{width:40px;height:40px;flex:none;object-fit:contain;background:var(--page);border:2px solid var(--edge);border-radius:8px}
.itemthumb-ph{width:40px;height:40px;flex:none;background:var(--lilac);border:2px solid var(--edge);border-radius:8px}
.picked{display:flex;align-items:center;gap:.6rem}
.results button{display:block;width:100%;text-align:left;background:var(--panel);
 color:var(--ink);margin:.4rem 0 0;box-shadow:3px 3px 0 var(--sh)}
.results button:hover{background:var(--butter);color:var(--on)}
.picked{font-size:.85rem;font-weight:700;margin-top:.4rem}
details{margin-top:.75rem}summary{cursor:pointer;font-size:.85rem;font-weight:700}
/* Langkah panduan: tile putih, nomor aksen pastel bergilir */
.steps{list-style:none;display:grid;grid-template-columns:repeat(3,1fr);
 gap:clamp(.9rem,1.6vw,1.25rem);margin:.75rem 0;padding:0;counter-reset:step}
.steps li{background:var(--panel);border:var(--bw) solid var(--edge);
 border-radius:var(--r);box-shadow:5px 5px 0 var(--sh);padding:1rem 1.1rem;
 font-size:.9rem;font-weight:500;line-height:1.55}
.steps li::before{counter-increment:step;content:counter(step);
 display:inline-flex;align-items:center;justify-content:center;
 width:1.6rem;height:1.6rem;border:var(--bw) solid var(--edge);border-radius:8px;
 background:var(--lilac);color:var(--on);font-weight:700;margin-right:.45rem}
.steps li:nth-child(2)::before{background:var(--mint)}
.steps li:nth-child(3)::before{background:var(--coral)}
@media(max-width:900px){
 .b-ann,.b-console,.b-pass,.b-result,.b-bot-account,.b-bot-bridge,.b-bot-presence,.b-bot-uptime{grid-column:span 6}
 .steps{grid-template-columns:1fr}
}
/* Navigasi tab: desktop tab bar atas, HP bottom navigation */
.tabnav{max-width:84rem;margin:0 auto;padding:.9rem clamp(1rem,2.6vw,2rem) 0;
 display:flex;gap:.6rem;flex-wrap:wrap}
.tabnav button{margin:0;min-height:44px;padding:.55rem 1.1rem;background:var(--panel)}
.tabnav button.active[data-t="dashboard"]{background:var(--butter)}
.tabnav button.active[data-t="pemain"]{background:var(--mint)}
.tabnav button.active[data-t="item"]{background:var(--sky)}
.tabnav button.active[data-t="banner"]{background:var(--coral)}
.tabnav button.active[data-t="lainnya"]{background:var(--lilac)}
.tabnav button.active[data-t="bot"]{background:var(--mint)}
section[data-tab]{display:none}
section[data-tab].tab-on{display:block}
#toast{position:fixed;left:50%;transform:translateX(-50%);bottom:1rem;z-index:20;
 max-width:min(92vw,34rem);background:var(--panel);color:var(--ink);
 border:var(--bw) solid var(--edge);border-radius:var(--r);
 box-shadow:5px 5px 0 var(--sh);padding:.8rem 1rem;font-weight:700;
 font-size:.95rem;cursor:pointer}
#toast::before{content:'';display:block;height:8px;border-radius:4px;
 background:var(--mint);margin:-.2rem 0 .5rem}
#toast.err::before{background:var(--coral)}
button{min-height:44px}
.icn{width:22px;height:22px;flex:none;vertical-align:-5px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
/* Ikon Lucide dibungkus chip neo-brutalism pastel */
.icn{width:18px;height:18px;padding:5px;box-sizing:content-box;background:var(--butter);
 border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 var(--sh);
 stroke-width:2.5;vertical-align:-9px}
h1 .icn{width:20px;height:20px;background:var(--lilac)}
.tabnav button[data-t="dashboard"] .icn{background:var(--butter)}
.tabnav button[data-t="pemain"] .icn{background:var(--mint)}
.tabnav button[data-t="item"] .icn{background:var(--coral)}
.tabnav button[data-t="banner"] .icn{background:var(--lilac)}
.tabnav button[data-t="lainnya"] .icn{background:var(--sky)}
.tabnav button[data-t="bot"] .icn{background:var(--mint)}
.card.peach h2 .icn,.card.pink h2 .icn{background:var(--coral)}
.card.mint h2 .icn{background:var(--mint)}
.card.blue h2 .icn{background:var(--sky)}
.card.lav h2 .icn{background:var(--lilac)}
.card.cream h2 .icn{background:var(--butter)}
.ph-title .icn{width:16px;height:16px;padding:4px;background:var(--sky)}
#toast .icn{background:var(--mint)}
#toast.err .icn{background:var(--coral)}
button .icn,label .icn{width:16px;height:16px;padding:4px;background:var(--butter);vertical-align:-8px}
label .icn{background:var(--sky)}
.card.pink label .icn{background:var(--coral)}
.pw-eye .icn{width:22px;height:22px;padding:0;background:transparent;border:0;box-shadow:none;vertical-align:0}
@media(max-width:720px){.tabnav button .icn{width:19px;height:19px;padding:4px}}
/* Tombol mata lihat/sembunyikan password */
.pw-wrap{position:relative}
.pw-wrap input{padding-right:3.6rem}
.pw-eye{position:absolute;right:6px;top:50%;translate:0 -50%;margin:0;
 min-width:44px;min-height:44px;padding:0;display:inline-flex;align-items:center;
 justify-content:center;background:var(--butter);border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 var(--sh)}
.pw-eye:hover{translate:1px calc(-50% + 1px);box-shadow:1px 1px 0 var(--sh)}
.pw-eye:active{translate:2px calc(-50% + 2px);box-shadow:1px 1px 0 var(--sh)}
.pw-eye .icn{vertical-align:0}
h1 .icn{width:26px;height:26px;vertical-align:-4px}
h2{display:flex;align-items:center;gap:.5rem}
.tabnav button .ic{display:inline-flex;align-items:center;justify-content:center}
.hdr-dot{display:inline-block;width:11px;height:11px;border:2px solid var(--edge);border-radius:50%;background:var(--mint);vertical-align:-1px;margin-right:.4rem}
#toast{display:flex;flex-wrap:wrap;align-items:flex-start;gap:.55rem}
#toast.hidden{display:none}
#toast::before{flex:1 1 100%}
#toast .icn{margin-top:1px}
input,textarea,select{font-size:16px;min-height:44px}
summary{min-height:44px;display:flex;align-items:center}
#players,#mapping{overflow-x:auto}
body{overflow-x:hidden}
@media(max-width:720px){
 /* HP: satu kolom full-width, tidak ada sisa span bento desktop */
 main{grid-template-columns:1fr;padding:14px 14px 6.5rem;gap:16px}
 .b-guide,.b-dash,.b-ph,.b-players,.b-give,.b-mail,.b-map,.b-gacha,.b-ann,.b-console,.b-pass,.b-result,.b-bot-svc,.b-bot-account,.b-bot-bridge,.b-bot-presence,.b-bot-uptime{grid-column:1/-1;width:100%}
 .card{padding:1.45rem 1rem 1.1rem}
 #stats{grid-template-columns:repeat(2,1fr);gap:.65rem}
 #stats .stat:last-child:nth-child(odd){grid-column:1/-1}
 .stat{padding:.75rem .4rem;font-size:.92rem;overflow-wrap:anywhere}
 .steps{grid-template-columns:1fr;gap:.75rem}
 .chip{white-space:normal;overflow-wrap:anywhere}
 header{padding:.7rem .9rem;gap:.55rem .7rem}
 .hdr-left{flex:1 1 100%;gap:.55rem}
 h1{font-size:1.3rem}
 .hdr-chip{font-size:.8rem;white-space:nowrap}
 input,textarea,select{width:100%}
 .card button{max-width:100%;white-space:normal}
 #players,#mapping{overflow-x:auto}
 .tabnav{position:fixed;left:0;right:0;bottom:0;z-index:15;margin:0;
  padding:.45rem .5rem calc(.45rem + env(safe-area-inset-bottom));
  background:var(--panel);border-top:var(--bw) solid var(--edge);
  flex-wrap:nowrap;gap:.35rem}
 .tabnav button{flex:1;margin:0;padding:.4rem .1rem;font-size:.72rem;
  line-height:1.25;box-shadow:3px 3px 0 var(--sh);border-radius:10px}
 .tabnav button .ic{display:flex;margin:0 auto 2px}
 .tabnav button .icn{width:24px;height:24px}
 #toast{bottom:5.6rem}
}

/* Riwayat pemain aktif: tile + chart bar pastel */
.ph-tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:.75rem;margin:.75rem 0}
.ph-tiles .stat{font-size:1.35rem;line-height:1.25}
.ph-tiles .stat small{display:block;font-size:.78rem;font-weight:700;color:var(--muted)}
.ph-title{font-weight:700;margin:1rem 0 .45rem;display:flex;align-items:center;gap:.45rem}
.ph-chart{display:flex;align-items:flex-end;gap:4px;height:158px;
 border:var(--bw) solid var(--edge);border-radius:var(--r);background:var(--panel);
 box-shadow:5px 5px 0 var(--sh);padding:10px 10px 8px}
.ph-col{flex:1;display:flex;flex-direction:column;align-items:center;
 justify-content:flex-end;height:100%;min-width:0}
.ph-val{font-size:.72rem;font-weight:700;font-variant-numeric:tabular-nums}
.ph-bar{width:100%;max-width:36px;border:2px solid var(--edge);
 border-radius:6px 6px 0 0;background:var(--mint)}
.ph-bar.sky{background:var(--sky)}
.ph-bar.peak{background:var(--butter)}
.ph-bar.empty{background:var(--panel);border-style:dashed}
.ph-labels{display:flex;gap:4px;margin-top:.4rem}
.ph-labels span{flex:1;text-align:center;font-size:.68rem;font-weight:700;
 color:var(--muted);min-width:0;overflow:hidden;white-space:nowrap}
@media(max-width:720px){
 .ph-tiles{grid-template-columns:repeat(2,1fr);gap:.65rem}
 .ph-chart{gap:2px;padding:8px 6px 6px}
 .ph-labels{gap:2px}
 .ph-labels span{font-size:.6rem}
}
/* Manajemen bot: saklar + baris layanan */
.switch{display:flex;align-items:center;gap:.65rem;font-weight:700;
 min-height:44px;cursor:pointer;margin:.35rem 0}
.switch input{width:26px;height:26px;flex:none;accent-color:#0b0b0f;cursor:pointer}
.svc{display:flex;flex-wrap:wrap;align-items:center;gap:.6rem;
 border:var(--bw) solid var(--edge);border-radius:var(--r);
 box-shadow:4px 4px 0 var(--sh);padding:.7rem .9rem;margin:.6rem 0;background:var(--panel)}
.svc .svc-main{flex:1 1 14rem;min-width:0}
.svc .svc-name{font-weight:700}
.svc .svc-desc{color:var(--muted);font-size:.88rem}
.svc .svc-state{font-size:.85rem;font-weight:700}
.map-row{border:var(--bw) solid var(--edge);border-radius:var(--r);
 box-shadow:4px 4px 0 var(--sh);padding:.7rem .9rem;margin:.6rem 0;background:var(--panel)}
.map-row .map-grid{display:grid;grid-template-columns:7rem 1fr;gap:.5rem .7rem;align-items:end}
.map-row label{margin:.2rem 0}
.map-row .map-actions{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;margin-top:.4rem}
@media(max-width:720px){.map-row .map-grid{grid-template-columns:1fr}}
@media (prefers-reduced-motion: reduce){
 *{animation:none !important;transition:none !important}
}
</style></head><body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<symbol id="i-paw" viewBox="0 0 24 24"><circle cx="5" cy="10" r="2"/><circle cx="9.5" cy="5.5" r="2.2"/><circle cx="14.5" cy="5.5" r="2.2"/><circle cx="19" cy="10" r="2"/><path d="M12 11c3.2 0 6 2.6 6 5.2 0 1.9-1.5 3.3-3.4 3.3-1 0-1.7-.4-2.6-.4s-1.6.4-2.6.4C7.5 19.5 6 18.1 6 16.2 6 13.6 8.8 11 12 11z"/></symbol>
<symbol id="i-chart" viewBox="0 0 24 24"><path d="M3 3v18h18"/><path d="M8 17v-6"/><path d="M13 17V7"/><path d="M18 17v-3"/></symbol>
<symbol id="i-users" viewBox="0 0 24 24"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></symbol>
<symbol id="i-gift" viewBox="0 0 24 24"><rect x="3" y="8" width="18" height="4"/><path d="M12 8v13"/><path d="M19 12v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7"/><path d="M7.5 8a2.5 2.5 0 0 1 0-5C11 3 12 8 12 8s1-5 4.5-5a2.5 2.5 0 0 1 0 5"/></symbol>
<symbol id="i-ticket" viewBox="0 0 24 24"><path d="M2 9a3 3 0 0 1 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 1 0-6V7a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2Z"/><path d="M13 5v2"/><path d="M13 17v2"/><path d="M13 11v2"/></symbol>
<symbol id="i-grid" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/></symbol>
<symbol id="i-sparkles" viewBox="0 0 24 24"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/></symbol>
<symbol id="i-mail" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/></symbol>
<symbol id="i-phone" viewBox="0 0 24 24"><rect x="7" y="2" width="10" height="20" rx="2"/><path d="M12 18h.01"/></symbol>
<symbol id="i-megaphone" viewBox="0 0 24 24"><path d="m3 11 18-5v12L3 14v-3z"/><path d="M11.6 16.8a3 3 0 1 1-5.8-1.6"/></symbol>
<symbol id="i-terminal" viewBox="0 0 24 24"><path d="m4 17 6-6-6-6"/><path d="M12 19h8"/></symbol>
<symbol id="i-lock" viewBox="0 0 24 24"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></symbol>
<symbol id="i-eye" viewBox="0 0 24 24"><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></symbol>
<symbol id="i-eye-off" viewBox="0 0 24 24"><path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49"/><path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/><path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143"/><path d="m2 2 20 20"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m8.5 12.5 2.5 2.5 5-5.5"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/></symbol>
<symbol id="i-refresh" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></symbol>
<symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></symbol>
<symbol id="i-save" viewBox="0 0 24 24"><path d="M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/><path d="M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7"/><path d="M7 3v4a1 1 0 0 0 1 1h7"/></symbol>
<symbol id="i-bot" viewBox="0 0 24 24"><path d="M12 8V4H8"/><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/></symbol>
<symbol id="i-message" viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></symbol>
<symbol id="i-activity" viewBox="0 0 24 24"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></symbol>
</defs></svg>
<header><div class="hdr-left"><h1><svg class="icn" aria-hidden="true"><use href="#i-paw"/></svg> Kaleido Admin</h1><span id="hdr-status" class="hdr-chip hidden">Memuat status…</span></div><a href="/status" style="font-weight:700;font-size:13px;color:var(--ink)">Status Server</a><button id="logout" class="pink hidden" onclick="logout()">Keluar</button></header>
<nav id="tabnav" class="tabnav hidden" aria-label="Menu panel">
<button data-t="dashboard" onclick="showTab('dashboard')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-chart"/></svg></span> Dashboard</button>
<button data-t="pemain" onclick="showTab('pemain')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-users"/></svg></span> Pemain</button>
<button data-t="item" onclick="showTab('item')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-gift"/></svg></span> Item</button>
<button data-t="banner" onclick="showTab('banner')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-ticket"/></svg></span> Banner</button>
<button data-t="bot" onclick="showTab('bot')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-bot"/></svg></span> Bot</button>
<button data-t="lainnya" onclick="showTab('lainnya')"><span class="ic"><svg class="icn" aria-hidden="true"><use href="#i-grid"/></svg></span> Lainnya</button>
</nav>
<div id="toast" class="hidden" role="status" onclick="hideToast();showTab('lainnya')"></div>

<div id="login"><div class="card pink"><h2>Masuk dulu ya</h2>
<p class="desc">Panel ini untuk mengelola server Kaleido. Masukkan password admin untuk mulai.</p>
<label>Password admin <span class="req">*</span></label><div class="pw-wrap"><input id="pw" type="password" autocomplete="current-password"
 placeholder="Password admin" onkeydown="if(event.key==='Enter')login()"><button type="button" class="pw-eye" aria-label="Lihat password" aria-pressed="false" onclick="togglePw(this)"><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg></button></div>
<button onclick="login()">Masuk</button><div id="msg"></div></div></div>

<main id="panel" class="hidden">
<section class="card b-guide peach" data-tab="dashboard"><h2><svg class="icn" aria-hidden="true"><use href="#i-sparkles"/></svg> Baru pertama kali? Mulai dari sini</h2>
<ol class="steps">
<li><b>Lihat siapa yang online</b> di tab Pemain — klik nama pemain untuk mengisi ID-nya otomatis ke kartu lain.</li>
<li><b>Kirim item</b> pakai tab Item: Give untuk pemain online, Mail untuk pemain offline juga bisa.</li>
<li><b>Aksi berbahaya</b> (Ban, Kick, simpan banner) selalu minta konfirmasi dulu, jadi tidak perlu takut salah klik.</li>
</ol>
<p class="desc"><b>Legenda istilah:</b>
<span class="chip">ID pemain = nomor akun, contoh 1000001</span>
<span class="chip"><span class="dot" style="background:#fde68a"></span>Gold (101) = uang dalam game</span>
<span class="chip"><span class="dot" style="background:#93c5fd"></span>Starstone (102) = mata uang premium</span>
<span class="chip"><span class="dot" style="background:#fda4af"></span>Rhombite (108) = mata uang gacha</span></p></section>

<section class="card cream b-dash" data-tab="dashboard"><h2><svg class="icn" aria-hidden="true"><use href="#i-chart"/></svg> Dashboard</h2>
<p class="desc">Ringkasan kondisi server saat ini. Cek kartu ini dulu kalau ada laporan server bermasalah.</p>
<div id="stats"></div>
<button class="mint" onclick="busy(this,loadDashboard)"><svg class="icn" aria-hidden="true"><use href="#i-refresh"/></svg> Perbarui</button>
<p id="status" style="font-size:14px;line-height:1.6"></p>
<details><summary>Detail teknis</summary><pre id="status-raw"></pre></details></section>
<section class="card blue b-ph" data-tab="dashboard"><h2><svg class="icn" aria-hidden="true"><use href="#i-activity"/></svg> Pemain Aktif</h2>
<p class="desc">Riwayat jumlah pemain online, dicatat tiap menit. Peak = jumlah online terbanyak dalam rentang itu.</p>
<div id="ph-tiles" class="ph-tiles"></div>
<p class="ph-title"><svg class="icn" aria-hidden="true"><use href="#i-chart"/></svg> 24 jam terakhir (per jam)</p>
<div id="ph-chart-24" class="ph-chart" role="img" aria-label="Chart pemain online 24 jam terakhir"></div>
<div id="ph-labels-24" class="ph-labels"></div>
<p class="ph-title"><svg class="icn" aria-hidden="true"><use href="#i-chart"/></svg> 7 hari terakhir (per hari)</p>
<div id="ph-chart-7" class="ph-chart" role="img" aria-label="Chart pemain online 7 hari terakhir"></div>
<div id="ph-labels-7" class="ph-labels"></div>
<p id="ph-note" class="desc"></p></section>


<section class="card mint b-players" data-tab="pemain"><h2><svg class="icn" aria-hidden="true"><use href="#i-users"/></svg> Pemain</h2>
<p class="desc">Lihat pemain yang sedang online dan tindak pemain yang melanggar. Klik baris pemain untuk memilihnya.</p>
<button class="blue" onclick="busy(this,loadPlayers)"><svg class="icn" aria-hidden="true"><use href="#i-refresh"/></svg> Perbarui daftar online</button>
<label>Cari pemain (ID atau nama yang online)</label><input id="q" placeholder="Contoh: 1000001 atau nyankuji">
<button onclick="busy(this,searchPlayer)">Cari</button>
<div id="players" style="margin-top:10px"></div>
<label>ID pemain target <span class="req">*</span></label><input id="pid" type="number" placeholder="Contoh: 1000001">
<p class="help">Terisi otomatis kalau kamu klik pemain di tabel atas.</p>
<label>Alasan ban/mute</label><input id="reason" placeholder="Contoh: spam chat">
<label>Durasi hukuman (menit, kosong = permanen)</label><input id="dur" type="number" placeholder="Contoh: 60 = 1 jam">
<button class="red" onclick="mod('kick')">Keluarkan (Kick)</button><button class="red" onclick="mod('ban')">Ban</button>
<button onclick="mod('unban')">Cabut ban</button><button class="pink" onclick="mod('mute')">Mute</button>
<button onclick="mod('unmute')">Cabut mute</button>
<button class="blue" onclick="busy(this,()=>api('GET','/admin/api/moderation'))">Lihat daftar ban/mute</button></section>

<section class="card blue b-give" data-tab="item"><h2><svg class="icn" aria-hidden="true"><use href="#i-gift"/></svg> Give item</h2>
<p class="desc">Kirim item ke pemain yang <b>sedang online</b>. Kalau pemain offline, pakai kartu Mail di bawah.</p>
<label>ID pemain <span class="req">*</span></label><input id="gpid" type="number" placeholder="Contoh: 1000001">
<label><svg class="icn" aria-hidden="true"><use href="#i-search"/></svg> Item <span class="req">*</span> — ketik nama untuk mencari</label>
<input id="gsearch" placeholder="Contoh: gold, starstone, rhombite" oninput="searchItems(this,'g')">
<div id="gresults" class="results"></div>
<label>Nomor item</label><input id="gitem" type="number" placeholder="Terisi otomatis dari hasil pencarian">
<div id="gpicked" class="picked"></div>
<label>Jumlah <span class="req">*</span></label><input id="gnum" type="number" value="1">
<button onclick="give()">Kirim item</button></section>

<section class="card pink b-mail" data-tab="item"><h2><svg class="icn" aria-hidden="true"><use href="#i-mail"/></svg> Mail</h2>
<p class="desc">Kirim surat + item ke pemain, <b>online maupun offline</b>. Cocok untuk kompensasi atau hadiah event.</p>
<label>ID pemain <span class="req">*</span></label><input id="mpid" type="number" placeholder="Contoh: 1000001">
<label>Judul surat <span class="req">*</span></label><input id="mtitle" placeholder="Contoh: Kompensasi maintenance">
<label>Isi surat <span class="req">*</span></label><textarea id="mcontent" placeholder="Tulis pesan untuk pemain..."></textarea>
<label><svg class="icn" aria-hidden="true"><use href="#i-search"/></svg> Item lampiran — ketik nama untuk mencari</label>
<input id="msearch" placeholder="Contoh: rhombite" oninput="searchItems(this,'m')">
<div id="mresults" class="results"></div>
<label>Daftar lampiran (nomor item:jumlah)</label><input id="mitems" placeholder="Contoh: 108:100 101:5000">
<div id="mpicked" class="picked"></div>
<p class="help">Klik hasil pencarian untuk menambah lampiran. Format: nomor:jumlah, pisahkan dengan spasi.</p>
<button onclick="mail()">Kirim mail</button></section>

<section class="card lav b-map" data-tab="lainnya"><h2><svg class="icn" aria-hidden="true"><use href="#i-phone"/></svg> Mapping akun HP</h2>
<p class="desc">Menghubungkan akun login HP pemain ke karakter PC-nya, supaya satu karakter bisa dimainkan di dua perangkat.</p>
<div id="mapping"></div>
<label>UID akun HP <span class="req">*</span></label><input id="muid" placeholder="Contoh: 2000027">
<p class="help">UID ini muncul saat pemain login di HP; pemain juga bisa menghubungkan sendiri lewat halaman /link.</p>
<label>ID pemain (akun PC) <span class="req">*</span></label><input id="mpid2" type="number" placeholder="Contoh: 1000001">
<button onclick="mapAdd()">Hubungkan</button>
<button class="red" onclick="mapDel()">Putuskan UID di atas</button></section>

<section class="card cream b-gacha" data-tab="banner"><h2><svg class="icn" aria-hidden="true"><use href="#i-ticket"/></svg> Banner gacha</h2>
<p class="desc">Atur banner gacha: jadwal buka/tutup, biaya sekali tarik, dan daftar hadiahnya. Klik banner di tabel untuk mengedit. Perubahan berlaku setelah server restart.</p>
<button class="blue" onclick="busy(this,loadGacha)">Muat daftar banner</button>
<div id="gacha" style="margin-top:10px;overflow:auto"></div>
<label>Banner yang diedit</label><input id="bid" type="number" placeholder="Klik banner di tabel, atau ketik nomornya">
<label>Waktu buka</label><input id="bopen" placeholder="Contoh: 2026-12-13 00:00:00 (kosong = selalu buka)">
<label>Waktu tutup</label><input id="bclose" placeholder="Contoh: 2026-12-27 23:59:59 (kosong = tidak tutup)">
<label>Biaya 1x tarik</label><input id="bcost1" type="number" placeholder="Contoh: 1">
<label>Biaya 10x tarik</label><input id="bcost2" type="number" placeholder="Contoh: 8">
<button onclick="gachaBanner()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan banner</button>
<label>Daftar hadiah (reward pool) nomor</label><input id="rpid" type="number" placeholder="Terisi saat banner diklik">
<p class="help">Reward pool = daftar item yang bisa keluar dari banner ini.</p>
<label>Nomor item hadiah (pisah koma/spasi)</label><textarea id="rpitems" placeholder="Contoh: 102001, 102002"></textarea>
<button class="pink" onclick="gachaPool()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan daftar hadiah</button>
<p class="help">Backup otomatis sebelum simpan. Perubahan live setelah restart server.</p>
<details><summary>Mode ahli (JSON mentah)</summary>
<label>Field banner (JSON)</label><textarea id="bfields">{}</textarea>
<button onclick="gachaBannerJson()">Simpan field JSON</button></details></section>

<section class="card blue b-ann" data-tab="lainnya"><h2><svg class="icn" aria-hidden="true"><use href="#i-megaphone"/></svg> Pengumuman</h2>
<p class="desc">Kirim pesan ke semua pemain yang sedang online, misalnya pemberitahuan maintenance.</p>
<textarea id="ann" placeholder="Contoh: Server restart 5 menit lagi ya!"></textarea>
<button onclick="announce()">Kirim pengumuman</button></section>

<section class="card pink b-console" data-tab="lainnya"><h2><svg class="icn" aria-hidden="true"><use href="#i-terminal"/></svg> Console aman</h2>
<p class="desc">Dua perintah aman saja: lihat pemain online, atau simpan data pemain sekarang.</p>
<button class="mint" onclick="consoleCmd('players')">Lihat pemain online</button>
<button onclick="consoleCmd('save')">Simpan data</button></section>

<section class="card lav b-pass" data-tab="lainnya"><h2><svg class="icn" aria-hidden="true"><use href="#i-lock"/></svg> Ganti Password</h2>
<p class="desc">Ganti password masuk panel ini. Sesudah diganti, perangkat lain yang sedang masuk akan dikeluarkan, kamu di sini tetap masuk.</p>
<label>Password lama <span class="req">*</span></label><div class="pw-wrap"><input id="pwold" type="password" autocomplete="current-password" placeholder="Password yang dipakai masuk sekarang"><button type="button" class="pw-eye" aria-label="Lihat password" aria-pressed="false" onclick="togglePw(this)"><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg></button></div>
<label>Password baru <span class="req">*</span></label><div class="pw-wrap"><input id="pwnew" type="password" autocomplete="new-password" placeholder="Minimal 8 karakter"><button type="button" class="pw-eye" aria-label="Lihat password" aria-pressed="false" onclick="togglePw(this)"><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg></button></div>
<p class="help">Pilih yang gampang kamu ingat tapi susah ditebak orang lain.</p>
<label>Ulangi password baru <span class="req">*</span></label><div class="pw-wrap"><input id="pwnew2" type="password" autocomplete="new-password" placeholder="Ketik lagi password barunya"><button type="button" class="pw-eye" aria-label="Lihat password" aria-pressed="false" onclick="togglePw(this)"><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg></button></div>
<button onclick="changePassword()">Ganti password</button></section>

<section class="card mint b-bot-svc" data-tab="bot"><h2><svg class="icn" aria-hidden="true"><use href="#i-bot"/></svg> Status Layanan Bot</h2>
<p class="desc">Tiga layanan bot fih mod di Discord. Restart hanya bila layanannya macet atau sesudah mengubah presence/poster uptime di bawah.</p>
<div id="bot-services"><p class="desc">Memuat status layanan…</p></div>
<button class="blue" onclick="busy(this,loadBot)"><svg class="icn" aria-hidden="true"><use href="#i-refresh"/></svg> Perbarui status</button></section>

<section class="card lav b-bot-account" data-tab="bot"><h2><svg class="icn" aria-hidden="true"><use href="#i-bot"/></svg> Bot yang Dipakai</h2>
<p class="desc">Bot Discord yang menjalankan presence, poster uptime, dan jembatan chat.</p>
<p class="desc">Bot aktif sekarang: <b id="bot-current">memuat…</b></p>
<label>Token bot baru (kosongkan bila tidak ganti)</label>
<div class="pw-wrap"><input id="bot-token" type="password" autocomplete="off" placeholder="Token bot dari Discord Developer Portal"><button type="button" class="pw-eye" aria-label="Lihat token" aria-pressed="false" onclick="togglePw(this)"><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg></button></div>
<p class="help">Token lama tidak pernah ditampilkan. Token baru dicek dulu ke Discord; bila tidak valid, bot lama tetap dipakai. Bila valid, tiga layanan bot direstart otomatis. Pastikan bot baru sudah masuk server dan punya izin kirim pesan + kelola webhook.</p>
<label>ID server (guild) Discord</label><input id="bot-guild-id" inputmode="numeric" placeholder="1575091451837157446">
<p class="help">Daftar channel di kartu Jembatan Chat &amp; Poster Uptime diambil dari server ini. Simpan lewat tombol Simpan pengaturan bot.</p>
<button onclick="saveBotToken()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan &amp; terapkan bot</button></section>

<section class="card blue b-bot-bridge" data-tab="bot"><h2><svg class="icn" aria-hidden="true"><use href="#i-message"/></svg> Jembatan Chat</h2>
<p class="desc">Menghubungkan <b>World Chat Room</b> in-game dengan channel Discord pasangannya, bisa lebih dari satu: mis. Room 1 ke #general-chat, Room 2 ke channel lain, Room 3 ke channel lain lagi. Perubahan di kartu ini <b>berlaku langsung</b> tanpa restart server; webhook per channel dibuat otomatis.</p>
<label>Pemetaan Room ↔ Channel Discord</label>
<div id="bot-mappings"></div>
<button type="button" class="blue" onclick="addBotMapping()"><svg class="icn" aria-hidden="true"><use href="#i-message"/></svg> Tambah pemetaan</button>
<p class="help">Tiap room hanya boleh satu channel dan tiap channel hanya satu room. Saklar di tiap baris mengaktifkan/menonaktifkan pemetaan itu saja.</p>
<label class="switch"><input id="bot-enabled" type="checkbox"> Jembatan chat aktif</label>
<label class="switch"><input id="bot-g2d" type="checkbox"> Game → Discord (pesan pemain tampil di channel pasangan room-nya)</label>
<label class="switch"><input id="bot-d2g" type="checkbox"> Discord → Game (pesan channel pasangan tampil di room pasangannya)</label>
<label class="switch"><input id="bot-ignore-cmd" type="checkbox"> Abaikan perintah Discord yang diawali ! atau /</label>
<label>Format nama pengirim Discord di dalam game</label><input id="bot-name-format" placeholder="[Discord] {nama}">
<p class="help">{nama} diganti nama pengirim Discord-nya. Contoh hasil: [Discord] nyanpoketto.</p>
<label>Jeda minimum antar pesan per orang (detik, 0 = tanpa jeda)</label><input id="bot-rate-person" type="number" min="0" max="60" step="0.5">
<label>Maksimum pesan jembatan per menit (semua orang)</label><input id="bot-rate-global" type="number" min="1" max="600">
<label>Panjang maksimum pesan Game → Discord (karakter)</label><input id="bot-max-game" type="number" min="10" max="1900">
<label>Panjang maksimum pesan Discord → Game (karakter)</label><input id="bot-max-discord" type="number" min="10" max="500">
<p class="help">Kotak chat in-game sempit, jadi batas Discord → Game biasanya lebih pendek.</p>
<button onclick="saveBotSettings()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan pengaturan bot</button></section>

<section class="card lav b-bot-presence" data-tab="bot"><h2><svg class="icn" aria-hidden="true"><use href="#i-eye"/></svg> Presence Bot</h2>
<p class="desc">Tampilan bot fih mod di daftar member Discord. Berlaku setelah layanan <b>Presence bot</b> direstart dari kartu Status Layanan.</p>
<label>Teks activity (tampil sebagai “Watching …”)</label><input id="bot-presence-activity" placeholder="Kaleido • nyanpo.my.id">
<label>Status bot</label><select id="bot-presence-status">
<option value="online">Online (hijau)</option>
<option value="idle">Idle (kuning)</option>
<option value="dnd">Do Not Disturb (merah)</option></select>
<button onclick="saveBotSettings()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan pengaturan bot</button></section>

<section class="card cream b-bot-uptime" data-tab="bot"><h2><svg class="icn" aria-hidden="true"><use href="#i-activity"/></svg> Poster Uptime</h2>
<p class="desc">Embed status server di channel Discord pilihan. Ganti channel berlaku pada siklus poster berikutnya (pesan embed baru dibuat di channel baru).</p>
<label>Channel Discord poster uptime</label><select id="bot-uptime-channel-select" onchange="$('bot-uptime-channel').value=this.value"></select>
<label>ID channel (manual, bila tidak ada di daftar)</label><input id="bot-uptime-channel" inputmode="numeric" placeholder="1581346059395792956">
<label class="switch"><input id="bot-uptime-enabled" type="checkbox"> Poster uptime aktif</label>
<label>Interval edit berkala (menit)</label><input id="bot-uptime-interval" type="number" min="1" max="120">
<p class="help">Embed tetap langsung diedit bila ada layanan yang berubah status; interval ini untuk penyegaran berkala.</p>
<button onclick="saveBotSettings()"><svg class="icn" aria-hidden="true"><use href="#i-save"/></svg> Simpan pengaturan bot</button></section>

<section class="card b-result" data-tab="lainnya"><h2>Hasil</h2>
<p id="out" style="font-size:15px;font-weight:600">Belum ada aksi.</p>
<details><summary>Detail teknis</summary><pre id="out-raw">-</pre></details></section>
</main>
<script>
let csrf='', banners=[];
const $=id=>document.getElementById(id);
async function busy(btn,fn){if(!btn)return fn();const old=btn.textContent;
  btn.disabled=true;btn.textContent='Memproses...';
  try{return await fn()}finally{btn.disabled=false;btn.textContent=old}}
function human(j){
  if(typeof j==='string')return j;
  if(j.detail){
    let d=String(j.detail);
    if(/offline/i.test(d))return 'Pemain sedang offline. Kirim lewat Mail saja.';
    if(/tidak ditemukan/i.test(d))return 'Tidak ketemu. Periksa lagi ID pemainnya, contoh 1000001.';
    if(/item_id.*tidak ada/i.test(d))return 'Item itu tidak ada. Cari item lewat kolom pencarian nama.';
    return 'Gagal: '+d;}
  if(j.msg)return (j.ok===false?'Gagal: ':'Berhasil: ')+j.msg;
  if(j.command==='players')return 'Berhasil: pemain online '+(j.players?j.players.length:0)+'.';
  if(j.command==='save')return 'Berhasil: data pemain tersimpan.';
  if(Array.isArray(j.players))return 'Berhasil: '+j.players.length+' pemain online.';
  if(j.mapping)return 'Berhasil: '+Object.keys(j.mapping).length+' mapping akun HP.';
  if(Array.isArray(j.banners))return 'Berhasil: '+j.banners.length+' banner gacha dimuat. Klik satu banner untuk mengedit.';
  if(j.online!==undefined)return 'Berhasil: server jalan, '+j.online+' pemain online.';
  if(j.note)return 'Berhasil. '+j.note;
  if(j.ok===false)return 'Gagal. Lihat detail teknis di bawah.';
  return 'Berhasil.';
}
const TABS=['dashboard','pemain','item','banner','bot','lainnya'];
function showTab(name){
  if(!TABS.includes(name))name='dashboard';
  document.querySelectorAll('section[data-tab]').forEach(el=>
    el.classList.toggle('tab-on',el.dataset.tab===name));
  document.querySelectorAll('#tabnav button').forEach(b=>
    b.classList.toggle('active',b.dataset.t===name));
  try{sessionStorage.setItem('kaleido-tab',name)}catch(e){}
  if(location.hash!=='#'+name)history.replaceState(null,'','#'+name);
  window.scrollTo({top:0});
}
function initTab(){
  const h=location.hash.replace('#','');
  let saved='';try{saved=sessionStorage.getItem('kaleido-tab')||''}catch(e){}
  showTab(TABS.includes(h)?h:(TABS.includes(saved)?saved:'dashboard'));
}
window.addEventListener('hashchange',()=>{
  const h=location.hash.replace('#','');
  if(TABS.includes(h))showTab(h);});
let toastTimer=null;
function hideToast(){$('toast').classList.add('hidden');clearTimeout(toastTimer)}
function show(x){const msg=human(x);$('out').textContent=msg;
  $('out-raw').textContent=typeof x==='string'?x:JSON.stringify(x,null,2);
  const t=$('toast');const err=/^Gagal/.test(msg);t.innerHTML='<svg class="icn" aria-hidden="true"><use href="#i-'+(err?'x':'check')+'"/></svg><span></span>';t.querySelector('span').textContent=msg;
  t.classList.toggle('err',err);
  t.classList.remove('hidden');clearTimeout(toastTimer);
  toastTimer=setTimeout(hideToast,6000)}
async function api(method,path,body){
  const btn=document.activeElement&&document.activeElement.tagName==='BUTTON'?document.activeElement:null;
  const old=btn?btn.innerHTML:'';
  if(btn){btn.disabled=true;btn.textContent='Memproses...'}
  try{
  const r=await fetch(path,{method,headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
    body:body?JSON.stringify(body):undefined});
  const j=await r.json().catch(()=>({status:r.status}));
  show({http:r.status,...j});
  if(r.status===401){$('panel').classList.add('hidden');$('login').classList.remove('hidden');$('logout').classList.add('hidden');$('hdr-status').classList.add('hidden');$('tabnav').classList.add('hidden')}
  return j;
  }finally{if(btn){btn.disabled=false;btn.innerHTML=old}}
}
function togglePw(btn){
  const inp=btn.parentElement.querySelector('input');
  const show=inp.type==='password';
  inp.type=show?'text':'password';
  btn.setAttribute('aria-pressed',show?'true':'false');
  btn.setAttribute('aria-label',show?'Sembunyikan password':'Lihat password');
  btn.querySelector('use').setAttribute('href',show?'#i-eye-off':'#i-eye');
  inp.focus();
}
async function login(){
  const r=await fetch('/admin/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({password:$('pw').value})});
  const j=await r.json().catch(()=>({}));
  if(!r.ok){$('msg').textContent=j.detail||'Gagal masuk. Periksa password-nya ya.';return}
  csrf=j.csrf;$('login').classList.add('hidden');$('panel').classList.remove('hidden');
  $('logout').classList.remove('hidden');$('hdr-status').classList.remove('hidden');$('tabnav').classList.remove('hidden');initTab();loadStatus();loadPlayerHistory();loadPlayers();loadMapping();loadBot();
}
async function logout(){await api('POST','/admin/api/logout',{});location.reload()}
async function loadStatus(){const j=await api('GET','/admin/api/status');
  $('status-raw').textContent=JSON.stringify(j,null,2);
  const cv=j.client_versions||{};
  $('status').innerHTML='Resource aktif PC: <b>'+(cv.currentVersion||'-')+'</b><br>'+
   'Resource Android CN: <b>'+((cv.VersionMap||{})['2026-11-25-19-55-01']||'-')+'</b>';
  $('stats').innerHTML='<span class="stat">Online: '+j.online+'</span><span class="stat">Uptime: '+
    Math.floor(j.uptime_sec/3600)+'j '+Math.floor(j.uptime_sec%3600/60)+'m</span><span class="stat">Ban: '+
    j.bans+'</span><span class="stat">Mapping: '+j.uid_mappings+'</span><span class="stat">Banner: '+j.gacha_banners+'</span>';
  $('hdr-status').innerHTML='<span class="hdr-dot"></span>Online: '+j.online+' · Uptime: '+
    Math.floor(j.uptime_sec/3600)+'j '+Math.floor(j.uptime_sec%3600/60)+'m';}

async function loadDashboard(){await loadStatus();await loadPlayerHistory();}
function phNum(v){return (v===null||v===undefined)?'-':String(v).replace('.',',');}
function renderBars(chartId,labelsId,buckets,labelEvery,sky){
  const peaks=buckets.map(b=>b.peak).filter(v=>v!==null&&v!==undefined);
  const max=Math.max(1,...peaks);
  $(chartId).innerHTML=buckets.map((b,i)=>{
    const has=b.peak!==null&&b.peak!==undefined;
    const h=has?Math.max(14,Math.round(b.peak/max*112)):8;
    const cls=!has?'empty':(b.peak===max&&max>0?'peak':(sky?'sky':''));
    const tip=b.label+' - peak '+(has?b.peak:'belum ada data')+
      (has?', rata-rata '+phNum(b.avg):'');
    return '<div class="ph-col" title="'+tip+'"><span class="ph-val">'+
      (has?b.peak:'')+'</span><div class="ph-bar '+cls+'" style="height:'+h+'px"></div></div>';
  }).join('');
  $(labelsId).innerHTML=buckets.map((b,i)=>'<span>'+
    (i%labelEvery===0?b.label:'')+'</span>').join('');
}
async function loadPlayerHistory(){
  let j;try{j=await api('GET','/admin/api/player-history');}catch(e){return;}
  const tile=(bg,val,label)=>'<span class="stat" style="background:'+bg+'">'+
    phNum(val)+'<small>'+label+'</small></span>';
  $('ph-tiles').innerHTML=
    tile('var(--mint)',j.online_now,'Online sekarang')+
    tile('var(--butter)',j.peak_today,'Peak hari ini')+
    tile('var(--lilac)',j.peak_7d,'Peak 7 hari')+
    tile('var(--sky)',j.avg_24h,'Rata-rata 24 jam');
  renderBars('ph-chart-24','ph-labels-24',j.hourly||[],3,false);
  renderBars('ph-chart-7','ph-labels-7',j.daily||[],1,true);
  if(j.since_ts){
    const sejak=new Date(j.since_ts*1000).toLocaleString('id-ID',
      {timeZone:'Asia/Jakarta',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
    $('ph-note').textContent='Data mulai terkumpul sejak '+sejak+' WIB ('+
      j.samples_total+' titik). Bar kosong berarti belum ada data di jam/hari itu.';
  }else{
    $('ph-note').textContent='Belum ada data riwayat; pencatatan baru mulai, tunggu semenit lalu Perbarui.';
  }
}
function pickPlayer(id,name){['pid','gpid','mpid','mpid2'].forEach(f=>$(f).value=id);
  show('Pemain '+id+(name?' ('+name+')':'')+' dipilih. ID-nya sudah terisi di kartu Pemain, Give, Mail, dan Mapping.')}
async function loadPlayers(){const j=await api('GET','/admin/api/players');
  $('players').innerHTML=(j.players&&j.players.length)?
   '<table><tr><th>ID</th><th>Nama</th><th>Scene</th><th>Status</th></tr>'+
   j.players.map(p=>'<tr class="clickable" title="Klik untuk memilih pemain ini" onclick="pickPlayer('+p.player_id+',\''+
   String(p.player_name||'').replace(/'/g,'')+'\')"><td>'+p.player_id+'</td><td>'+(p.player_name||'')+'</td><td>'+p.scene_id+
   '</td><td>'+(p.banned?'BAN ':'')+(p.muted?'MUTE':'')+'</td></tr>').join('')+'</table>'
   :'<p class="desc">Tidak ada pemain online sekarang.</p>';}
async function searchPlayer(){await api('GET','/admin/api/players?q='+encodeURIComponent($('q').value))}
const modName={kick:'Keluarkan',ban:'Ban',unban:'Cabut ban',mute:'Mute',unmute:'Cabut mute'};
async function mod(kind){const id=parseInt($('pid').value,10);
  if(!id){show('Isi dulu ID pemain target, atau klik pemain di tabel atas.');return}
  const body={player_id:id};
  if(kind==='ban'||kind==='mute'){body.reason=$('reason').value;
    const d=parseInt($('dur').value,10);if(!isNaN(d))body.duration_minutes=d}
  if((kind==='ban'||kind==='kick')&&!confirm(modName[kind]+' pemain '+id+'?'+
    (kind==='ban'?' Pemain akan dikeluarkan dan tidak bisa login selama masa ban.':'')))return;
  await api('POST','/admin/api/'+kind,body);loadPlayers();}
let itemTimer=null;
function searchItems(input,prefix){clearTimeout(itemTimer);
  const q=input.value.trim();const box=$(prefix+'results');
  if(q.length<1){box.innerHTML='';return}
  itemTimer=setTimeout(async()=>{
    const r=await fetch('/admin/api/items?q='+encodeURIComponent(q));
    const j=await r.json().catch(()=>({items:[]}));
    box.innerHTML=(j.items||[]).length?(j.items.map(it=>
      '<button type="button" onclick="pickItem(\''+prefix+'\','+it.item_id+',\''+
      String(it.name).replace(/'/g,'')+'\',\''+(it.icon||'')+'\')">'+
      (it.icon?'<img class="itemthumb" loading="lazy" src="'+it.icon+'" alt="">':'<span class="itemthumb-ph"></span>')+
      '<span>'+it.item_id+' — '+it.name+'</span></button>').join(''))
      :'<p class="help">Tidak ada item cocok. Coba kata lain, mis. gold / starstone / rhombite.</p>';
  },250);}
function pickItem(prefix,id,name,icon){
  const img=icon?'<img class="itemthumb" src="'+icon+'" alt="">':'<span class="itemthumb-ph"></span>';
  if(prefix==='g'){$('gitem').value=id;$('gpicked').innerHTML=img+'<span>Item terpilih: '+id+' — '+name+'</span>';}
  else{const cur=$('mitems').value.trim();
    $('mitems').value=(cur?cur+' ':'')+id+':1';
    $('mpicked').innerHTML=img+'<span>Lampiran terakhir: '+id+' — '+name+' x1</span>';
    show('Lampiran ditambah: '+id+' — '+name+' x1. Ubah jumlahnya di kolom daftar lampiran bila perlu.');}
  $(prefix+'results').innerHTML='';}
async function give(){const pid=parseInt($('gpid').value,10),iid=parseInt($('gitem').value,10);
  if(!pid||!iid){show('Isi ID pemain dan pilih item dulu ya.');return}
  await api('POST','/admin/api/give',{player_id:pid,item_id:iid,
  num:parseInt($('gnum').value,10)||1})}
async function mail(){const items=$('mitems').value.trim().split(/\s+/).filter(Boolean).map(s=>{
    const[a,b]=s.split(':');return{item_id:parseInt(a,10),num:parseInt(b||'1',10)}});
  if(!items.length){show('Tambah minimal satu item lampiran dulu ya.');return}
  await api('POST','/admin/api/mail',{player_id:parseInt($('mpid').value,10),
    title:$('mtitle').value,content:$('mcontent').value,items})}
async function loadMapping(){const j=await api('GET','/admin/api/mapping');
  $('mapping').innerHTML='<table><tr><th>UID akun HP</th><th>ID pemain PC</th></tr>'+
   Object.entries(j.mapping||{}).map(([k,v])=>'<tr><td>'+k+'</td><td>'+v+'</td></tr>').join('')+'</table>';}
async function mapAdd(){await api('POST','/admin/api/mapping',{sdk_uid:$('muid').value.trim(),
  player_id:parseInt($('mpid2').value,10)});loadMapping()}
async function mapDel(){if(!confirm('Putuskan mapping UID '+$('muid').value.trim()+'?'))return;
  await api('POST','/admin/api/mapping/delete',{sdk_uid:$('muid').value.trim()});loadMapping()}
function bannerStatus(b){const now=new Date();
  if(b.opening_time&&new Date(b.opening_time.replace(' ','T'))>now)return 'Belum buka';
  if(b.closing_time&&new Date(b.closing_time.replace(' ','T'))<now)return 'Sudah tutup';
  return 'Aktif';}
async function loadGacha(){const j=await api('GET','/admin/api/gacha');banners=j.banners||[];
  window._rewardPools=j.reward_pools||[];
  $('gacha').innerHTML='<table><tr><th>Banner</th><th>Jadwal</th><th>Biaya 1x/10x</th><th>Status</th></tr>'+
   banners.map(b=>'<tr class="clickable" title="Klik untuk mengedit banner ini" onclick="pickBanner('+b.i_d+')"><td>'+
   b.i_d+'</td><td>'+(b.opening_time||'selalu')+' s/d '+(b.closing_time||'—')+'</td><td>'+
   (b.consume_item1_num??'-')+'/'+(b.consume_item2_num??'-')+'</td><td>'+bannerStatus(b)+'</td></tr>').join('')+'</table>'+
   '<p class="help">'+j.note+'</p>';}
function pickBanner(id){const b=banners.find(x=>x.i_d===id);if(!b)return;
  $('bid').value=b.i_d;$('bopen').value=b.opening_time||'';$('bclose').value=b.closing_time||'';
  $('bcost1').value=b.consume_item1_num??'';$('bcost2').value=b.consume_item2_num??'';
  const pool=(window._rewardPools||[]).find(r=>r.i_d===b.big_guarantee_pool_i_d);
  $('rpid').value=b.big_guarantee_pool_i_d??'';
  $('rpitems').value=pool?pool.item_ids.join(', '):'';
  show('Banner '+id+' dipilih ('+bannerStatus(b)+'). Form edit di bawah sudah terisi.');}
async function gachaBanner(){const id=parseInt($('bid').value,10);
  if(!id){show('Klik dulu banner di tabel, atau ketik nomor banner-nya.');return}
  if(!confirm('Simpan perubahan banner '+id+'? Backup otomatis dibuat, berlaku setelah restart server.'))return;
  const fields={};
  if($('bopen').value.trim())fields.opening_time=$('bopen').value.trim();
  if($('bclose').value.trim())fields.closing_time=$('bclose').value.trim();
  const c1=parseInt($('bcost1').value,10),c2=parseInt($('bcost2').value,10);
  if(!isNaN(c1))fields.consume_item1_num=c1;
  if(!isNaN(c2))fields.consume_item2_num=c2;
  await api('POST','/admin/api/gacha/banner',{banner_id:id,fields});loadGacha()}
async function gachaBannerJson(){let fields;try{fields=JSON.parse($('bfields').value)}
  catch(e){show('JSON-nya belum valid. Periksa tanda kurung dan koma ya.');return}
  if(!confirm('Simpan field JSON banner '+$('bid').value+'?'))return;
  await api('POST','/admin/api/gacha/banner',{banner_id:parseInt($('bid').value,10),fields});loadGacha()}
async function gachaPool(){const item_ids=$('rpitems').value.split(/[\s,]+/).filter(Boolean).map(x=>parseInt(x,10));
  if(!confirm('Simpan daftar hadiah pool '+$('rpid').value+' ('+item_ids.length+' item)? Backup otomatis dibuat.'))return;
  await api('POST','/admin/api/gacha/reward-pool',{pool_id:parseInt($('rpid').value,10),item_ids})}
async function announce(){if(!$('ann').value.trim()){show('Tulis dulu pesan pengumumannya.');return}
  await api('POST','/admin/api/announce',{text:$('ann').value})}
async function consoleCmd(c){await api('POST','/admin/api/console',{command:c})}
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function renderBotServices(list){
  $('bot-services').innerHTML=(list||[]).map(sv=>
   '<div class="svc"><div class="svc-main"><div class="svc-name">'+esc(sv.label)+'</div>'+
   '<div class="svc-desc">'+esc(sv.desc)+'</div>'+
   '<div class="svc-state"><span class="dot" style="background:'+(sv.active?'#86efac':'#fda4af')+'"></span>'+
   (sv.active?'Aktif':'Tidak aktif')+' ('+esc(sv.state)+')'+
   (sv.since?' · sejak '+esc(sv.since):'')+'</div></div>'+
   '<button class="pink" onclick="restartBotService(\''+esc(sv.unit)+'\',\''+esc(sv.label)+'\')">'+
   '<svg class="icn" aria-hidden="true"><use href="#i-refresh"/></svg> Restart</button></div>').join('')
   ||'<p class="desc">Status layanan tidak terbaca.</p>';}
async function loadBot(){const j=await api('GET','/admin/api/bot');
  if(!j.settings)return;const st=j.settings;
  $('bot-enabled').checked=!!st.enabled;
  $('bot-g2d').checked=!!st.game_to_discord;
  $('bot-d2g').checked=!!st.discord_to_game;
  $('bot-ignore-cmd').checked=!!st.ignore_commands;
  $('bot-name-format').value=st.discord_name_format||'[Discord] {nama}';
  $('bot-rate-person').value=st.rate_per_person_sec;
  $('bot-rate-global').value=st.rate_global_per_minute;
  $('bot-max-game').value=st.max_game_text;
  $('bot-max-discord').value=st.max_discord_text;
  $('bot-presence-activity').value=st.presence_activity||'';
  $('bot-presence-status').value=st.presence_status||'online';
  $('bot-uptime-enabled').checked=!!st.uptime_enabled;
  $('bot-uptime-interval').value=st.uptime_edit_interval_min;
  $('bot-guild-id').value=st.discord_guild_id||'';
  $('bot-uptime-channel').value=st.uptime_channel_id||'';
  window._botChannels=j.channels||[];
  window._botLoaded={mappings:JSON.stringify(st.mappings||[]),
    uptime:String(st.uptime_channel_id||''),
    guild:String(st.discord_guild_id||'')};
  $('bot-current').textContent=j.bot?(j.bot.name+' ('+j.bot.id+')')
    :'tidak terbaca (token bermasalah?)';
  renderBotMappings(st.mappings||[]);
  fillChannelSelect('bot-uptime-channel-select',j.channels,
    st.uptime_channel_id);
  renderBotServices(j.services);}
function channelOptions(current){
  const cur=String(current||'');const chans=window._botChannels||[];
  let html=chans.map(c=>'<option value="'+esc(c.id)+'"'+
    (String(c.id)===cur?' selected':'')+'>#'+esc(c.name)+
    ' ('+esc(c.id)+')</option>').join('');
  if(cur&&!chans.some(c=>String(c.id)===cur))
    html='<option value="'+esc(cur)+'" selected>Channel sekarang ('+
      esc(cur)+')</option>'+html;
  return html;}
function mappingRowHtml(m){
  return '<div class="map-row"><div class="map-grid">'+
   '<div><label>Room</label><input class="map-room" type="number" min="1" max="9999" value="'+esc(m.room)+'"></div>'+
   '<div><label>Channel Discord</label><select class="map-channel-select" onchange="this.closest(\'.map-row\').querySelector(\'.map-channel\').value=this.value">'+channelOptions(m.channel_id)+'</select></div>'+
   '<div><label>ID channel (manual)</label><input class="map-channel" inputmode="numeric" value="'+esc(m.channel_id)+'" placeholder="1575096114552766484"></div>'+
   '</div><div class="map-actions">'+
   '<label class="switch"><input class="map-enabled" type="checkbox"'+(m.enabled?' checked':'')+'> Pemetaan aktif</label>'+
   '<button type="button" class="pink" onclick="removeBotMapping(this)">Hapus pemetaan</button>'+
   '</div></div>';}
function renderBotMappings(list){
  $('bot-mappings').innerHTML=(list||[]).map(mappingRowHtml).join('')
   ||'<p class="desc">Belum ada pemetaan. Tambah pemetaan untuk menghubungkan room ke channel Discord.</p>';}
function addBotMapping(){
  const rows=collectBotMappings(true);
  const used=new Set(rows.map(m=>m.room));let room=1;
  while(used.has(room))room++;
  const chans=window._botChannels||[];
  const usedCh=new Set(rows.map(m=>m.channel_id));
  const free=chans.find(c=>!usedCh.has(String(c.id)));
  rows.push({room:room,channel_id:free?String(free.id):'',enabled:true});
  renderBotMappings(rows);}
function removeBotMapping(btn){
  const row=btn.closest('.map-row');
  const room=row.querySelector('.map-room').value;
  if(!confirm('Hapus pemetaan Room '+room+' sekarang? Room itu tidak lagi terhubung ke Discord sesudah disimpan.'))return;
  row.remove();
  if(!$('bot-mappings').querySelector('.map-row'))
    renderBotMappings([]);}
function collectBotMappings(loose){
  const rows=[...document.querySelectorAll('#bot-mappings .map-row')];
  return rows.map(row=>({
    room:parseInt(row.querySelector('.map-room').value,10)||0,
    channel_id:row.querySelector('.map-channel').value.trim(),
    enabled:row.querySelector('.map-enabled').checked}));}
function fillChannelSelect(id,channels,current){
  const sel=$(id);const cur=String(current||'');
  let html=(channels||[]).map(c=>'<option value="'+esc(c.id)+'"'+
    (String(c.id)===cur?' selected':'')+'>#'+esc(c.name)+
    ' ('+esc(c.id)+')</option>').join('');
  if(!(channels||[]).some(c=>String(c.id)===cur))
    html='<option value="'+esc(cur)+'" selected>Channel sekarang ('+
      esc(cur)+')</option>'+html;
  sel.innerHTML=html;}
async function saveBotToken(){
  const token=$('bot-token').value.trim();
  if(!token){show('Token kosong, bot tidak berubah.');return;}
  if(!confirm('Ganti bot Discord sekarang? Token dicek dulu ke Discord; '+
    'bila valid, tiga layanan bot direstart dan bot lama berhenti dipakai.'))return;
  const j=await api('POST','/admin/api/bot/token',{token});
  if(j.ok){$('bot-token').value='';loadBot();}}
async function saveBotSettings(){
  const loaded=window._botLoaded||{};
  const mappings=collectBotMappings();
  const rooms=mappings.map(m=>m.room),chans=mappings.map(m=>m.channel_id);
  if(mappings.some(m=>!(m.room>=1))){show('Nomor room harus 1 atau lebih.');return;}
  if(mappings.some(m=>!/^\d{5,25}$/.test(m.channel_id))){
    show('ID channel pemetaan harus angka. Pilih dari daftar atau isi ID manual.');return;}
  if(new Set(rooms).size!==rooms.length){
    show('Nomor room ganda. Tiap room hanya boleh satu channel.');return;}
  if(new Set(chans).size!==chans.length){
    show('Channel Discord ganda. Tiap channel hanya boleh satu room.');return;}
  const changed=[];
  if(JSON.stringify(mappings)!==(loaded.mappings||'[]'))
    changed.push('pemetaan room ↔ channel jembatan chat');
  if($('bot-uptime-channel').value.trim()!==loaded.uptime)
    changed.push('channel poster uptime');
  if($('bot-guild-id').value.trim()!==loaded.guild)
    changed.push('server (guild) Discord');
  if(changed.length&&!confirm('Ganti '+changed.join(', ')+
    ' sekarang? Jembatan/poster langsung pindah ke channel baru.'))return;
  if(!$('bot-name-format').value.includes('{nama}')){
    show('Format nama harus mengandung {nama}, contoh: [Discord] {nama}');return;}
  const j=await api('POST','/admin/api/bot/settings',{
    enabled:$('bot-enabled').checked,
    game_to_discord:$('bot-g2d').checked,
    discord_to_game:$('bot-d2g').checked,
    ignore_commands:$('bot-ignore-cmd').checked,
    discord_name_format:$('bot-name-format').value.trim(),
    rate_per_person_sec:parseFloat($('bot-rate-person').value)||0,
    rate_global_per_minute:parseInt($('bot-rate-global').value,10)||30,
    max_game_text:parseInt($('bot-max-game').value,10)||500,
    max_discord_text:parseInt($('bot-max-discord').value,10)||200,
    presence_activity:$('bot-presence-activity').value.trim(),
    presence_status:$('bot-presence-status').value,
    uptime_enabled:$('bot-uptime-enabled').checked,
    uptime_edit_interval_min:parseInt($('bot-uptime-interval').value,10)||5,
    discord_channel_id:mappings.length?mappings[0].channel_id:'',
    mappings:mappings,
    discord_guild_id:$('bot-guild-id').value.trim(),
    uptime_channel_id:$('bot-uptime-channel').value.trim()});
  if(j.ok)loadBot();}
async function restartBotService(unit,label){
  if(!confirm('Restart layanan '+label+' sekarang? Bot-nya putus sebentar lalu menyambung lagi sendiri.'))return;
  const j=await api('POST','/admin/api/bot/service/restart',{unit});
  if(j.services)renderBotServices(j.services);loadBot();}
async function changePassword(){
  if($('pwnew').value.length<8){show('Password baru minimal 8 karakter.');return}
  if($('pwnew').value!==$('pwnew2').value){show('Password baru dan ulangannya tidak sama.');return}
  if(!confirm('Ganti password admin sekarang? Perangkat lain akan dikeluarkan.'))return;
  const j=await api('POST','/admin/api/change-password',{old_password:$('pwold').value,new_password:$('pwnew').value,new_password2:$('pwnew2').value});
  if(j.ok){$('pwold').value='';$('pwnew').value='';$('pwnew2').value=''}}
(async()=>{const r=await fetch('/admin/api/me');if(r.ok){const j=await r.json();csrf=j.csrf;
  $('login').classList.add('hidden');$('panel').classList.remove('hidden');
  $('logout').classList.remove('hidden');$('hdr-status').classList.remove('hidden');$('tabnav').classList.remove('hidden');initTab();loadStatus();loadPlayerHistory();loadPlayers();loadMapping();loadBot();}})();
</script><script>
/* Saklar bahasa ID/EN untuk UI Kaleido (admin/status/link).
   Teks Indonesia adalah sumbernya; mode EN menerjemahkan simpul teks,
   placeholder, title, aria-label, dan confirm() lewat kamus + pola.
   Pilihan tersimpan di localStorage + cookie. */
(function(){
"use strict";
var DICT={
/* umum / header / tab */
"Kaleido Admin":"Kaleido Admin","Kaleido — Status Server":"Kaleido — Server Status",
"Kaleido - Hubungkan Akun PC ke HP":"Kaleido - Link PC Account to Mobile",
"Memuat status…":"Loading status…","Status Server":"Server Status","Keluar":"Log out",
"Menu panel":"Panel menu","Dashboard":"Dashboard","Pemain":"Players","Item":"Items",
"Banner":"Banners","Bot":"Bot","Lainnya":"More","Panel Admin":"Admin Panel",
"Memproses...":"Processing...","Menghubungkan...":"Linking...","memuat…":"loading…",
"Lihat password":"Show password","Sembunyikan password":"Hide password",
"Lihat token":"Show token","Sembunyikan token":"Hide token",
"Detail teknis":"Technical details","Hasil":"Result","Belum ada aksi.":"No actions yet.",
"Berhasil.":"Success.","Gagal. Lihat detail teknis di bawah.":"Failed. See the technical details below.",
"Perbarui":"Refresh","Cari":"Search","Hubungkan":"Link","Restart":"Restart",
"Memuat status layanan…":"Loading service status…","Perbarui status":"Refresh status",
"sekarang":"now","Aktif":"Active","Tidak aktif":"Inactive","Belum buka":"Not open yet",
"Sudah tutup":"Closed","selalu":"always","Nama":"Name","Jadwal":"Schedule",
"Biaya 1x/10x":"1x/10x cost","Status":"Status","Scene":"Scene",
"Online sekarang":"Online now","Peak hari ini":"Peak today","Peak 7 hari":"Peak 7 days",
"Rata-rata 24 jam":"24-hour average","belum ada data":"no data yet",
"Resource aktif PC:":"Active PC resource:","Resource Android CN:":"CN Android resource:",
"Belum ada data riwayat; pencatatan baru mulai, tunggu semenit lalu Perbarui.":
 "No history data yet; recording just started, wait a minute then Refresh.",
"Berhasil: data pemain tersimpan.":"Success: player data saved.",
"Pemain sedang offline. Kirim lewat Mail saja.":"The player is offline. Send it via Mail instead.",
"Tidak ketemu. Periksa lagi ID pemainnya, contoh 1000001.":
 "Not found. Check the player ID again, e.g. 1000001.",
"Item itu tidak ada. Cari item lewat kolom pencarian nama.":
 "That item does not exist. Search for items by name.",
/* login + panduan */
"Masuk dulu ya":"Please log in first",
"Panel ini untuk mengelola server Kaleido. Masukkan password admin untuk mulai.":
 "This panel manages the Kaleido server. Enter the admin password to start.",
"Password admin":"Admin password","Masuk":"Log in",
"Gagal masuk. Periksa password-nya ya.":"Login failed. Please check the password.",
"Baru pertama kali? Mulai dari sini":"First time here? Start here",
"Lihat siapa yang online":"See who is online",
"di tab Pemain — klik nama pemain untuk mengisi ID-nya otomatis ke kartu lain.":
 "in the Players tab — click a player name to auto-fill their ID into other cards.",
"Kirim item":"Send items",
"pakai tab Item: Give untuk pemain online, Mail untuk pemain offline juga bisa.":
 "use the Items tab: Give for online players, Mail also works for offline players.",
"Aksi berbahaya":"Dangerous actions",
"(Ban, Kick, simpan banner) selalu minta konfirmasi dulu, jadi tidak perlu takut salah klik.":
 "(Ban, Kick, saving banners) always ask for confirmation first, so no need to fear misclicks.",
"Legenda istilah:":"Terms legend:",
"ID pemain = nomor akun, contoh 1000001":"Player ID = account number, e.g. 1000001",
"Gold (101) = uang dalam game":"Gold (101) = in-game money",
"Starstone (102) = mata uang premium":"Starstone (102) = premium currency",
"Rhombite (108) = mata uang gacha":"Rhombite (108) = gacha currency",
"Ringkasan kondisi server saat ini. Cek kartu ini dulu kalau ada laporan server bermasalah.":
 "Summary of the current server condition. Check this card first if players report problems.",
"Pemain Aktif":"Active Players",
"Riwayat jumlah pemain online, dicatat tiap menit. Peak = jumlah online terbanyak dalam rentang itu.":
 "History of online player counts, recorded every minute. Peak = the highest online count in that range.",
"24 jam terakhir (per jam)":"Last 24 hours (hourly)",
"Chart pemain online 24 jam terakhir":"Online players chart, last 24 hours",
"7 hari terakhir (per hari)":"Last 7 days (daily)",
"Chart pemain online 7 hari terakhir":"Online players chart, last 7 days",
/* pemain */
"Lihat pemain yang sedang online dan tindak pemain yang melanggar. Klik baris pemain untuk memilihnya.":
 "See players who are online and act on rule breakers. Click a player row to select them.",
"Perbarui daftar online":"Refresh online list",
"Cari pemain (ID atau nama yang online)":"Search players (ID or online name)",
"Contoh: 1000001 atau nyankuji":"Example: 1000001 or nyankuji",
"ID pemain target":"Target player ID","Contoh: 1000001":"Example: 1000001",
"Terisi otomatis kalau kamu klik pemain di tabel atas.":
 "Auto-filled when you click a player in the table above.",
"Alasan ban/mute":"Ban/mute reason","Contoh: spam chat":"Example: chat spam",
"Durasi hukuman (menit, kosong = permanen)":"Punishment duration (minutes, empty = permanent)",
"Contoh: 60 = 1 jam":"Example: 60 = 1 hour","Keluarkan (Kick)":"Kick player",
"Ban":"Ban","Cabut ban":"Unban","Mute":"Mute","Cabut mute":"Unmute",
"Lihat daftar ban/mute":"View ban/mute list",
"Tidak ada pemain online sekarang.":"No players online right now.",
"Klik untuk memilih pemain ini":"Click to select this player",
"Isi dulu ID pemain target, atau klik pemain di tabel atas.":
 "Fill in the target player ID first, or click a player in the table above.",
"Pemain akan dikeluarkan dan tidak bisa login selama masa ban.":
 "The player will be kicked and cannot log in during the ban.",
/* give + mail */
"Give item":"Give item","Kirim item ke pemain yang":"Send items to a player who is",
"sedang online":"currently online",
". Kalau pemain offline, pakai kartu Mail di bawah.":
 ". If the player is offline, use the Mail card below.",
"ID pemain":"Player ID","— ketik nama untuk mencari":"— type a name to search",
"Contoh: gold, starstone, rhombite":"Example: gold, starstone, rhombite",
"Nomor item":"Item number","Terisi otomatis dari hasil pencarian":"Auto-filled from search results",
"Jumlah":"Amount","Mail":"Mail","Kirim surat + item ke pemain,":"Send mail + items to a player,",
"online maupun offline":"online or offline",
". Cocok untuk kompensasi atau hadiah event.":". Great for compensation or event rewards.",
"Judul surat":"Mail title","Contoh: Kompensasi maintenance":"Example: Maintenance compensation",
"Isi surat":"Mail body","Tulis pesan untuk pemain...":"Write a message for the player...",
"Item lampiran — ketik nama untuk mencari":"Attachment item — type a name to search",
"Contoh: rhombite":"Example: rhombite",
"Daftar lampiran (nomor item:jumlah)":"Attachment list (item number:amount)",
"Contoh: 108:100 101:5000":"Example: 108:100 101:5000",
"Klik hasil pencarian untuk menambah lampiran. Format: nomor:jumlah, pisahkan dengan spasi.":
 "Click a search result to add an attachment. Format: number:amount, separated by spaces.",
"Kirim mail":"Send mail",
"Tidak ada item cocok. Coba kata lain, mis. gold / starstone / rhombite.":
 "No matching items. Try another word, e.g. gold / starstone / rhombite.",
"Isi ID pemain dan pilih item dulu ya.":"Fill in the player ID and pick an item first.",
"Tambah minimal satu item lampiran dulu ya.":"Add at least one attachment item first.",
/* mapping */
"Mapping akun HP":"Mobile account mapping",
"Menghubungkan akun login HP pemain ke karakter PC-nya, supaya satu karakter bisa dimainkan di dua perangkat.":
 "Links a player's mobile login account to their PC character, so one character can be played on two devices.",
"UID akun HP":"Mobile account UID","Contoh: 2000027":"Example: 2000027",
"UID ini muncul saat pemain login di HP; pemain juga bisa menghubungkan sendiri lewat halaman /link.":
 "This UID appears when the player logs in on mobile; players can also link themselves via the /link page.",
"ID pemain (akun PC)":"Player ID (PC account)","Putuskan UID di atas":"Unlink the UID above",
"UID akun HP":"Mobile account UID","ID pemain PC":"PC player ID",
/* banner */
"Banner gacha":"Gacha banners",
"Atur banner gacha: jadwal buka/tutup, biaya sekali tarik, dan daftar hadiahnya. Klik banner di tabel untuk mengedit. Perubahan berlaku setelah server restart.":
 "Manage gacha banners: open/close schedule, pull costs, and reward lists. Click a banner in the table to edit it. Changes apply after a server restart.",
"Muat daftar banner":"Load banner list","Banner yang diedit":"Banner being edited",
"Klik banner di tabel, atau ketik nomornya":"Click a banner in the table, or type its number",
"Waktu buka":"Opening time",
"Contoh: 2026-12-13 00:00:00 (kosong = selalu buka)":"Example: 2026-12-13 00:00:00 (empty = always open)",
"Waktu tutup":"Closing time",
"Contoh: 2026-12-27 23:59:59 (kosong = tidak tutup)":"Example: 2026-12-27 23:59:59 (empty = never closes)",
"Biaya 1x tarik":"1x pull cost","Contoh: 1":"Example: 1",
"Biaya 10x tarik":"10x pull cost","Contoh: 8":"Example: 8",
"Simpan banner":"Save banner","Daftar hadiah (reward pool) nomor":"Reward pool number",
"Terisi saat banner diklik":"Filled when a banner is clicked",
"Reward pool = daftar item yang bisa keluar dari banner ini.":
 "Reward pool = the list of items that can drop from this banner.",
"Nomor item hadiah (pisah koma/spasi)":"Reward item numbers (comma/space separated)",
"Contoh: 102001, 102002":"Example: 102001, 102002",
"Simpan daftar hadiah":"Save reward list",
"Backup otomatis sebelum simpan. Perubahan live setelah restart server.":
 "Automatic backup before saving. Changes go live after a server restart.",
"Mode ahli (JSON mentah)":"Expert mode (raw JSON)","Field banner (JSON)":"Banner fields (JSON)",
"Simpan field JSON":"Save JSON fields","Klik untuk mengedit banner ini":"Click to edit this banner",
"Klik dulu banner di tabel, atau ketik nomor banner-nya.":
 "Click a banner in the table first, or type its number.",
"JSON-nya belum valid. Periksa tanda kurung dan koma ya.":
 "The JSON is not valid yet. Check the brackets and commas.",
/* pengumuman + console + password */
"Pengumuman":"Announcement",
"Kirim pesan ke semua pemain yang sedang online, misalnya pemberitahuan maintenance.":
 "Send a message to all online players, e.g. a maintenance notice.",
"Contoh: Server restart 5 menit lagi ya!":"Example: Server restarts in 5 minutes!",
"Kirim pengumuman":"Send announcement","Tulis dulu pesan pengumumannya.":"Write the announcement first.",
"Console aman":"Safe console",
"Dua perintah aman saja: lihat pemain online, atau simpan data pemain sekarang.":
 "Only two safe commands: view online players, or save player data now.",
"Lihat pemain online":"View online players","Simpan data":"Save data",
"Ganti Password":"Change Password",
"Ganti password masuk panel ini. Sesudah diganti, perangkat lain yang sedang masuk akan dikeluarkan, kamu di sini tetap masuk.":
 "Change this panel's login password. Afterwards, other signed-in devices will be logged out; you stay signed in here.",
"Password lama":"Old password","Password yang dipakai masuk sekarang":"Password currently used to log in",
"Password baru":"New password","Minimal 8 karakter":"At least 8 characters",
"Pilih yang gampang kamu ingat tapi susah ditebak orang lain.":
 "Pick something easy for you to remember but hard for others to guess.",
"Ulangi password baru":"Repeat new password","Ketik lagi password barunya":"Type the new password again",
"Ganti password":"Change password",
"Password baru minimal 8 karakter.":"The new password must be at least 8 characters.",
"Password baru dan ulangannya tidak sama.":"The new password and its repeat do not match.",
"Ganti password admin sekarang? Perangkat lain akan dikeluarkan.":
 "Change the admin password now? Other devices will be logged out.",
/* bot */
"Status Layanan Bot":"Bot Service Status",
"Tiga layanan bot fih mod di Discord. Restart hanya bila layanannya macet atau sesudah mengubah presence/poster uptime di bawah.":
 "The three fih mod bot services on Discord. Restart only if a service is stuck or after changing presence/uptime poster below.",
"Status layanan tidak terbaca.":"Service status could not be read.",
"Bot yang Dipakai":"Bot in Use",
"Bot Discord yang menjalankan presence, poster uptime, dan jembatan chat.":
 "The Discord bot running presence, the uptime poster, and the chat bridge.",
"Bot aktif sekarang:":"Currently active bot:",
"Token bot baru (kosongkan bila tidak ganti)":"New bot token (leave empty to keep current)",
"Token bot dari Discord Developer Portal":"Bot token from the Discord Developer Portal",
"Token lama tidak pernah ditampilkan. Token baru dicek dulu ke Discord; bila tidak valid, bot lama tetap dipakai. Bila valid, tiga layanan bot direstart otomatis. Pastikan bot baru sudah masuk server dan punya izin kirim pesan + kelola webhook.":
 "The old token is never shown. The new token is checked with Discord first; if invalid, the old bot stays in use. If valid, the three bot services restart automatically. Make sure the new bot has joined the server and has send-messages + manage-webhooks permissions.",
"ID server (guild) Discord":"Discord server (guild) ID",
"Daftar channel di kartu Jembatan Chat & Poster Uptime diambil dari server ini. Simpan lewat tombol Simpan pengaturan bot.":
 "The channel lists in the Chat Bridge & Uptime Poster cards come from this server. Save via the Save bot settings button.",
"Simpan & terapkan bot":"Save & apply bot",
"Token kosong, bot tidak berubah.":"Token is empty; the bot is unchanged.",
"Ganti bot Discord sekarang? Token dicek dulu ke Discord; bila valid, tiga layanan bot direstart dan bot lama berhenti dipakai.":
 "Replace the Discord bot now? The token is checked with Discord first; if valid, the three bot services restart and the old bot stops being used.",
"tidak terbaca (token bermasalah?)":"could not be read (token problem?)",
"Jembatan Chat":"Chat Bridge","Menghubungkan":"Connects",
"World Chat Room":"World Chat Room",
"in-game dengan channel Discord pasangannya, bisa lebih dari satu: mis. Room 1 ke #general-chat, Room 2 ke channel lain, Room 3 ke channel lain lagi. Perubahan di kartu ini":
 "in-game with its paired Discord channel, more than one is allowed: e.g. Room 1 to #general-chat, Room 2 to another channel, Room 3 to yet another. Changes in this card",
"berlaku langsung":"apply immediately",
"tanpa restart server; webhook per channel dibuat otomatis.":
 "without a server restart; per-channel webhooks are created automatically.",
"Pemetaan Room ↔ Channel Discord":"Room ↔ Discord Channel Mappings",
"Tambah pemetaan":"Add mapping",
"Tiap room hanya boleh satu channel dan tiap channel hanya satu room. Saklar di tiap baris mengaktifkan/menonaktifkan pemetaan itu saja.":
 "Each room may have only one channel and each channel only one room. The switch on each row enables/disables just that mapping.",
"Jembatan chat aktif":"Chat bridge enabled",
"Game → Discord (pesan pemain tampil di channel pasangan room-nya)":
 "Game → Discord (player messages appear in their room's paired channel)",
"Discord → Game (pesan channel pasangan tampil di room pasangannya)":
 "Discord → Game (paired channel messages appear in their room)",
"Abaikan perintah Discord yang diawali ! atau /":"Ignore Discord commands starting with ! or /",
"Format nama pengirim Discord di dalam game":"Discord sender name format in-game",
"{nama} diganti nama pengirim Discord-nya. Contoh hasil: [Discord] nyanpoketto.":
 "{nama} is replaced with the Discord sender's name. Example result: [Discord] nyanpoketto.",
"Jeda minimum antar pesan per orang (detik, 0 = tanpa jeda)":
 "Minimum delay between messages per person (seconds, 0 = no delay)",
"Maksimum pesan jembatan per menit (semua orang)":"Maximum bridge messages per minute (everyone)",
"Panjang maksimum pesan Game → Discord (karakter)":"Maximum Game → Discord message length (characters)",
"Panjang maksimum pesan Discord → Game (karakter)":"Maximum Discord → Game message length (characters)",
"Kotak chat in-game sempit, jadi batas Discord → Game biasanya lebih pendek.":
 "The in-game chat box is narrow, so the Discord → Game limit is usually shorter.",
"Simpan pengaturan bot":"Save bot settings",
"Channel Discord":"Discord channel","ID channel (manual)":"Channel ID (manual)",
"Pemetaan aktif":"Mapping enabled","Hapus pemetaan":"Delete mapping",
"Belum ada pemetaan. Tambah pemetaan untuk menghubungkan room ke channel Discord.":
 "No mappings yet. Add a mapping to connect a room to a Discord channel.",
"Nomor room harus 1 atau lebih.":"Room number must be 1 or higher.",
"ID channel pemetaan harus angka. Pilih dari daftar atau isi ID manual.":
 "Mapping channel ID must be numeric. Pick from the list or enter an ID manually.",
"Nomor room ganda. Tiap room hanya boleh satu channel.":
 "Duplicate room number. Each room may have only one channel.",
"Channel Discord ganda. Tiap channel hanya boleh satu room.":
 "Duplicate Discord channel. Each channel may have only one room.",
"Format nama harus mengandung {nama}, contoh: [Discord] {nama}":
 "The name format must contain {nama}, e.g. [Discord] {nama}",
"Presence Bot":"Bot Presence",
"Tampilan bot fih mod di daftar member Discord. Berlaku setelah layanan":
 "How the fih mod bot appears in the Discord member list. Applies after the",
"Presence bot":"Bot presence","direstart dari kartu Status Layanan.":
 "service is restarted from the Service Status card.",
"Teks activity (tampil sebagai “Watching …”)":"Activity text (shown as “Watching …”)",
"Status bot":"Bot status","Online (hijau)":"Online (green)","Idle (kuning)":"Idle (yellow)",
"Do Not Disturb (merah)":"Do Not Disturb (red)",
"Poster Uptime":"Uptime Poster",
"Embed status server di channel Discord pilihan. Ganti channel berlaku pada siklus poster berikutnya (pesan embed baru dibuat di channel baru).":
 "Server status embed in the chosen Discord channel. Channel changes apply on the next poster cycle (a new embed message is created in the new channel).",
"Channel Discord poster uptime":"Uptime poster Discord channel",
"ID channel (manual, bila tidak ada di daftar)":"Channel ID (manual, if not in the list)",
"Poster uptime aktif":"Uptime poster enabled",
"Interval edit berkala (menit)":"Periodic edit interval (minutes)",
"Embed tetap langsung diedit bila ada layanan yang berubah status; interval ini untuk penyegaran berkala.":
 "The embed is still edited immediately when a service changes status; this interval is for periodic refresh.",
"Presence bot":"Bot presence","Poster uptime":"Uptime poster","Jembatan chat":"Chat bridge",
"Menjaga bot fih mod tampil online di Discord.":"Keeps the fih mod bot showing online on Discord.",
"Mengedit embed status server di channel uptime.":"Edits the server status embed in the uptime channel.",
"World Chat Room N <-> channel Discord pasangannya.":"World Chat Room N <-> its paired Discord channel.",
/* backend admin */
"Belum login":"Not logged in","CSRF token tidak valid":"Invalid CSRF token",
"Terlalu banyak percobaan. Coba lagi nanti.":"Too many attempts. Try again later.",
"Password salah":"Wrong password",
"Password lama salah. Coba ingat lagi ya.":"The old password is wrong. Please try to remember it.",
"Password baru sama dengan yang lama. Pilih yang lain ya.":
 "The new password is the same as the old one. Pick a different one.",
"Password admin berhasil diganti. Sesi lain sudah dikeluarkan, kamu tetap masuk di sini.":
 "Admin password changed. Other sessions have been logged out; you stay signed in here.",
"Nama hanya dicari di pemain online; pakai player_id untuk pemain offline.":
 "Names are only searched among online players; use player_id for offline players.",
"Pemain tidak ditemukan":"Player not found",
"Pemain offline; give butuh online. Pakai Mail untuk offline.":
 "Player is offline; give requires them online. Use Mail for offline.",
"Judul/isi tidak boleh mengandung '|'":"Title/body must not contain '|'",
"sdk_uid harus angka":"sdk_uid must be numeric","player_id tidak ditemukan":"player_id not found",
"Ikon tidak ada":"Icon not found","Gacha.json tidak terbaca":"Gacha.json could not be read",
"Perubahan Gacha.json live setelah restart server (resource di-cache saat boot).":
 "Gacha.json changes go live after a server restart (resources are cached at boot).",
"Banner tidak ditemukan":"Banner not found",
"Tersimpan. Live setelah restart server.":"Saved. Goes live after a server restart.",
"Reward pool tidak ditemukan":"Reward pool not found",
"Format nama harus mengandung {nama}, contoh: [Discord] {nama}":
 "The name format must contain {nama}, e.g. [Discord] {nama}",
"Nomor room ganda di daftar pemetaan. Tiap room hanya boleh satu channel.":
 "Duplicate room number in the mapping list. Each room may have only one channel.",
"Channel Discord ganda di daftar pemetaan. Tiap channel hanya boleh satu room.":
 "Duplicate Discord channel in the mapping list. Each channel may have only one room.",
"Pengaturan bot tersimpan. Jembatan chat berlaku langsung; presence & poster uptime berlaku setelah layanannya direstart dari kartu Status Layanan.":
 "Bot settings saved. The chat bridge applies immediately; presence & uptime poster apply after their services are restarted from the Service Status card.",
"Layanan tidak dikenal.":"Unknown service.",
"Token kosong, bot tidak berubah.":"Token is empty; the bot is unchanged.",
"Token tidak valid atau bukan token bot. Bot lama tetap dipakai, tidak ada yang berubah.":
 "Invalid token or not a bot token. The old bot stays in use; nothing changed.",
"pemetaan room ↔ channel jembatan chat":"chat bridge room ↔ channel mappings",
"channel poster uptime":"uptime poster channel","server (guild) Discord":"Discord server (guild)",
/* status */
"Legenda warna bar riwayat":"History bar color legend","Legenda warna bar":"Bar color legend",
"Hijau: online penuh (0% gangguan)":"Green: fully online (0% disruption)",
"Biru: semi minor (>0–5%)":"Blue: semi minor (>0–5%)",
"Kuning: minor (>5–15%)":"Yellow: minor (>5–15%)",
"Oren: semi mayor (>15–30%)":"Orange: semi major (>15–30%)",
"Ungu: mayor (>30–50%)":"Purple: major (>30–50%)",
"Merah: critical (>50–<100%)":"Red: critical (>50–<100%)",
"Hitam: dead (100%)":"Black: dead (100%)","Putih: belum ada data":"White: no data yet",
"Diperiksa tiap 60 detik · halaman ini menyegarkan diri tiap 60 detik · kotak riwayat = 30 menit terakhir selama 24 jam":
 "Checked every 60 seconds · this page refreshes itself every 60 seconds · history boxes = the last 30 minutes over 24 hours",
"Semua layanan online":"All services online","Ada gangguan":"There is a disruption",
"Gagal memuat status.":"Failed to load status.","Belum dicek":"Not checked yet",
"● Online":"● Online","● Offline":"● Offline",
"Uptime 24 jam":"24-hour uptime","Respons":"Response","Dicek":"Checked",
"System Usage":"System Usage","Pemakaian sumber daya VPS saat ini.":"Current VPS resource usage.",
"sejak cek terakhir":"since last check","Suhu":"Temperature",
"Insiden":"Incidents","Riwayat Insiden":"Incident History",
"Gangguan yang sedang terjadi saat ini.":"Disruptions happening right now.",
"Tidak ada insiden berlangsung. Semua aman.":"No ongoing incidents. All good.",
"Insiden terakhir dari riwayat pemeriksaan tiap menit, termasuk restart server sesaat.":
 "Latest incidents from the per-minute check history, including brief server restarts.",
"Belum ada insiden tercatat.":"No incidents recorded yet.",
"Berlangsung":"Ongoing","Selesai":"Resolved","semi minor":"semi minor","minor":"minor",
"semi mayor":"semi major","mayor":"major","critical":"critical",
"Server Game":"Game Server","Dunia game utama (PC & HP)":"Main game world (PC & mobile)",
"Login & Dispatch":"Login & Dispatch","Pintu masuk + update resource":"Login gateway + resource updates",
"Akun HP (Mock)":"Mobile Account (Mock)","Login akun mobile":"Mobile account login",
"Jembatan Android (Proxy)":"Android Bridge (Proxy)",
"Penghubung APK asli ke server kita":"Connects the original APK to our server",
"Server Staging":"Staging Server","Server uji coba (bukan utama)":"Test server (not the main one)",
"online penuh (0% gangguan)":"fully online (0% disruption)",
/* link */
"Hubungkan Akun PC ke HP":"Link PC Account to Mobile",
"Main karakter PC yang sama di HP, tanpa daftar ulang di game.":
 "Play the same PC character on mobile, without registering again in-game.",
"Cara kerjanya":"How it works",
"Akun HP di sini hanya kunci login. Karakter, item, dan progres tetap milik akun PC kamu.":
 "The mobile account here is only a login key. Your character, items, and progress stay with your PC account.",
"Masukkan akun PC":"Enter your PC account",
"Username dan password yang biasa kamu pakai main di PC.":
 "The username and password you normally use to play on PC.",
"Tentukan akun HP":"Choose a mobile account",
"Pilih nama akun dan password bebas. Kalau belum ada, akunnya dibuatkan sekalian.":
 "Pick any account name and password. If it does not exist yet, it will be created for you.",
"Login di game HP":"Log in on the mobile game",
"Masuk pakai nama akun HP + password tadi. Kamu langsung jadi karakter PC-mu.":
 "Log in with that mobile account name + password. You become your PC character right away.",
"PC dan HP tidak bisa online bersamaan dengan karakter yang sama. Salah satu akan keluar otomatis.":
 "PC and mobile cannot be online at the same time with the same character. One will be logged out automatically.",
"Akun PC kamu":"Your PC account","Username akun PC":"PC account username",
"Contoh: nyanpo":"Example: nyanpo","Password akun PC":"PC account password",
"Password PC kamu":"Your PC password",
"Dipakai hanya untuk memastikan ini benar akunmu.":"Only used to make sure this is really your account.",
"Nama akun HP":"Mobile account name","Contoh: kaleido123":"Example: kaleido123",
"Nama bebas untuk login di game HP. Anggap seperti username baru.":
 "Any name for logging in on the mobile game. Think of it as a new username.",
"Password akun HP":"Mobile account password",
"Buat password untuk login HP":"Create a password for mobile login",
"Wajib diisi kalau akun HP belum ada. Kalau akun HP sudah pernah dibuat, mengisi ini akan mengganti password-nya.":
 "Required if the mobile account does not exist yet. If it was already created, filling this in will change its password.",
"Hubungkan Akun":"Link Account","Kaleido - satu karakter untuk PC dan HP":"Kaleido - one character for PC and mobile",
"Masih ada yang kosong. Isi username PC, password PC, dan nama akun HP dulu ya.":
 "Something is still empty. Fill in the PC username, PC password, and mobile account name first.",
"Sebentar ya, lagi menghubungkan akunmu...":"One moment, linking your account...",
"Berhasil terhubung.":"Linked successfully.",
"Simpan nama akun HP dan password-nya baik-baik ya.":
 "Keep your mobile account name and password safe.",
"Gagal menghubungkan akun.":"Failed to link the account.",
"Periksa lagi isiannya, lalu coba sekali lagi.":"Check your entries, then try once more.",
"Tidak bisa menghubungi server. Periksa koneksi internetmu, lalu coba lagi.":
 "Cannot reach the server. Check your internet connection, then try again.",
"Username atau password PC salah.":"Wrong PC username or password.",
"Nomor HP kosong.":"Mobile number is empty.",
"Akun HP itu belum ada. Isi password akun HP untuk membuatnya sekalian.":
 "That mobile account does not exist yet. Fill in a mobile account password to create it at the same time.",
"Berhasil! Sekarang di game HP login pakai nama akun HP + password yang barusan kamu tentukan — kamu akan masuk sebagai karakter PC-mu.":
 "Success! Now log in on the mobile game with the mobile account name + password you just set — you will enter as your PC character.",
"Berhasil! Sekarang di game HP login pakai nama akun HP + password yang barusan kamu tentukan — kamu akan masuk sebagai karakter PC-mu. Simpan nama akun HP dan password-nya baik-baik ya.":
 "Success! Now log in on the mobile game with the mobile account name + password you just set — you will enter as your PC character. Keep your mobile account name and password safe."
};
var WORDS={"Senin":"Monday","Selasa":"Tuesday","Rabu":"Wednesday","Kamis":"Thursday",
"Jumat":"Friday","Sabtu":"Saturday","Minggu":"Sunday","Mei":"May","Agu":"Aug",
"Okt":"Oct","Des":"Dec"};
function tr(s){
  if(s==null)return s;
  var m=s.match(/^(\s*)([\s\S]*?)(\s*)$/);if(!m)return s;
  var lead=m[1],core=m[2],tail=m[3];
  if(!core)return s;
  if(DICT[core]!==undefined)return lead+DICT[core]+tail;
  var p;
  p=core.match(/^Berhasil: (\d+) pemain online\.$/);if(p)return lead+"Success: "+p[1]+" players online."+tail;
  p=core.match(/^Berhasil: pemain online (\d+)\.$/);if(p)return lead+"Success: "+p[1]+" players online."+tail;
  p=core.match(/^Berhasil: (\d+) mapping akun HP\.$/);if(p)return lead+"Success: "+p[1]+" mobile account mappings."+tail;
  p=core.match(/^Berhasil: (\d+) banner gacha dimuat\. Klik satu banner untuk mengedit\.$/);
  if(p)return lead+"Success: "+p[1]+" gacha banners loaded. Click a banner to edit it."+tail;
  p=core.match(/^Berhasil: server jalan, (\d+) pemain online\.$/);
  if(p)return lead+"Success: server is running, "+p[1]+" players online."+tail;
  p=core.match(/^Berhasil\. ([\s\S]+)$/);if(p)return lead+"Success. "+tr(p[1]).trim()+tail;
  p=core.match(/^Gagal: ([\s\S]+)$/);if(p)return lead+"Failed: "+tr(p[1]).trim()+tail;
  p=core.match(/^Pemain (\d+)( \(.+\))? dipilih\. ID-nya sudah terisi di kartu Pemain, Give, Mail, dan Mapping\.$/);
  if(p)return lead+"Player "+p[1]+(p[2]||"")+" selected. Their ID is filled into the Players, Give, Mail, and Mapping cards."+tail;
  p=core.match(/^Item terpilih: ([\s\S]+)$/);if(p)return lead+"Selected item: "+p[1]+tail;
  p=core.match(/^Lampiran terakhir: ([\s\S]+)$/);if(p)return lead+"Last attachment: "+p[1]+tail;
  p=core.match(/^Lampiran ditambah: ([\s\S]+)\. Ubah jumlahnya di kolom daftar lampiran bila perlu\.$/);
  if(p)return lead+"Attachment added: "+p[1]+". Change the amount in the attachment list field if needed."+tail;
  p=core.match(/^Banner (\d+) dipilih \((.+)\)\. Form edit di bawah sudah terisi\.$/);
  if(p)return lead+"Banner "+p[1]+" selected ("+tr(p[2]).trim()+"). The edit form below is filled in."+tail;
  p=core.match(/^Online: (\d+) · Uptime: (\d+)j (\d+)m$/);
  if(p)return lead+"Online: "+p[1]+" · Uptime: "+p[2]+"h "+p[3]+"m"+tail;
  p=core.match(/^Uptime: (\d+)j (\d+)m$/);if(p)return lead+"Uptime: "+p[1]+"h "+p[2]+"m"+tail;
  p=core.match(/^Ban: (\d+)$/);if(p)return lead+"Bans: "+p[1]+tail;
  p=core.match(/^Mapping: (\d+)$/);if(p)return lead+"Mappings: "+p[1]+tail;
  p=core.match(/^Banner: (\d+)$/);if(p)return lead+"Banners: "+p[1]+tail;
  p=core.match(/^Data mulai terkumpul sejak (.+) WIB \((\d+) titik\)\. Bar kosong berarti belum ada data di jam\/hari itu\.$/);
  if(p)return lead+"Data has been collected since "+tr(p[1]).trim()+" WIB ("+p[2]+" samples). Empty bars mean no data for that hour/day yet."+tail;
  p=core.match(/^(.+) - peak belum ada data$/);if(p)return lead+tr(p[1]).trim()+" - peak: no data yet"+tail;
  p=core.match(/^(.+) - peak (\d+), rata-rata ([\d,]+)$/);
  if(p)return lead+tr(p[1]).trim()+" - peak "+p[2]+", average "+p[3].replace(",",".")+tail;
  p=core.match(/^(Senin|Selasa|Rabu|Kamis|Jumat|Sabtu|Minggu) (.+)$/);
  if(p)return lead+WORDS[p[1]]+" "+p[2]+tail;
  p=core.match(/^Keluarkan pemain (\d+)\?$/);if(p)return lead+"Kick player "+p[1]+"?"+tail;
  p=core.match(/^Ban pemain (\d+)\? Pemain akan dikeluarkan dan tidak bisa login selama masa ban\.$/);
  if(p)return lead+"Ban player "+p[1]+"? The player will be kicked and cannot log in during the ban."+tail;
  p=core.match(/^Cabut ban pemain (\d+)\?$/);if(p)return lead+"Unban player "+p[1]+"?"+tail;
  p=core.match(/^Mute pemain (\d+)\?$/);if(p)return lead+"Mute player "+p[1]+"?"+tail;
  p=core.match(/^Cabut mute pemain (\d+)\?$/);if(p)return lead+"Unmute player "+p[1]+"?"+tail;
  p=core.match(/^Putuskan mapping UID (.+)\?$/);if(p)return lead+"Unlink mapping UID "+p[1]+"?"+tail;
  p=core.match(/^Simpan perubahan banner (\d+)\? Backup otomatis dibuat, berlaku setelah restart server\.$/);
  if(p)return lead+"Save changes to banner "+p[1]+"? An automatic backup is made; applies after a server restart."+tail;
  p=core.match(/^Simpan field JSON banner (.+)\?$/);
  if(p)return lead+"Save JSON fields for banner "+p[1]+"?"+tail;
  p=core.match(/^Simpan daftar hadiah pool (.+) \((\d+) item\)\? Backup otomatis dibuat\.$/);
  if(p)return lead+"Save reward list for pool "+p[1]+" ("+p[2]+" items)? An automatic backup is made."+tail;
  p=core.match(/^Hapus pemetaan Room (.+) sekarang\? Room itu tidak lagi terhubung ke Discord sesudah disimpan\.$/);
  if(p)return lead+"Delete the Room "+p[1]+" mapping now? That room will no longer be connected to Discord after saving."+tail;
  p=core.match(/^Ganti (.+) sekarang\? Jembatan\/poster langsung pindah ke channel baru\.$/);
  if(p)return lead+"Change "+p[1].split(", ").map(function(x){return tr(x).trim()}).join(", ")+
    " now? The bridge/poster will move to the new channel immediately."+tail;
  p=core.match(/^Restart layanan (.+) sekarang\? Bot-nya putus sebentar lalu menyambung lagi sendiri\.$/);
  if(p)return lead+"Restart the "+tr(p[1]).trim()+" service now? The bot will disconnect briefly, then reconnect on its own."+tail;
  p=core.match(/^item_id (\d+) tidak ada di Item\.json$/);
  if(p)return lead+"item_id "+p[1]+" is not in Item.json"+tail;
  p=core.match(/^item_id tidak ada di Item\.json: ([\s\S]+)$/);
  if(p)return lead+"item_id not in Item.json: "+p[1]+tail;
  p=core.match(/^Field '(.+)' tidak boleh diedit$/);
  if(p)return lead+"Field '"+p[1]+"' cannot be edited"+tail;
  p=core.match(/^Field '(.+)' tipe salah$/);
  if(p)return lead+"Field '"+p[1]+"' has the wrong type"+tail;
  p=core.match(/^JSON tidak valid: ([\s\S]+)$/);if(p)return lead+"Invalid JSON: "+p[1]+tail;
  p=core.match(/^Perintah tidak diizinkan\. Whitelist: ([\s\S]+)$/);
  if(p)return lead+"Command not allowed. Whitelist: "+p[1]+tail;
  p=core.match(/^Layanan (.+) gagal direstart\. Coba lagi sebentar lagi ya\.$/);
  if(p)return lead+"The "+tr(p[1]).trim()+" service failed to restart. Please try again shortly."+tail;
  p=core.match(/^Layanan (.+) berhasil direstart\.$/);
  if(p)return lead+"The "+tr(p[1]).trim()+" service restarted successfully."+tail;
  p=core.match(/^Bot diganti ke (.+) dan layanan bot direstart\. Sebagian layanan gagal direstart: ([\s\S]+)$/);
  if(p)return lead+"Bot replaced with "+p[1]+" and bot services restarted. Some services failed to restart: "+p[2]+tail;
  p=core.match(/^Bot diganti ke (.+) dan layanan bot direstart\.$/);
  if(p)return lead+"Bot replaced with "+p[1]+" and bot services restarted."+tail;
  p=core.match(/^Terakhir diperbarui ([\s\S]+)$/);
  if(p)return lead+"Last updated "+tr(p[1]).trim()+tail;
  p=core.match(/^24 jam terakhir: (\d+) insiden$/);if(p)return lead+"Last 24 hours: "+p[1]+" incidents"+tail;
  p=core.match(/^7 hari terakhir: (\d+) insiden$/);if(p)return lead+"Last 7 days: "+p[1]+" incidents"+tail;
  p=core.match(/^(.+) · belum ada data$/);if(p)return lead+p[1]+" · no data yet"+tail;
  p=core.match(/^(.+) · online penuh \(0% gangguan\)$/);
  if(p)return lead+p[1]+" · fully online (0% disruption)"+tail;
  p=core.match(/^(.+) · gangguan ([\d,]+)%$/);
  if(p)return lead+p[1]+" · disruption "+p[2].replace(",",".")+"%"+tail;
  p=core.match(/^-(\d+)j$/);if(p)return lead+"-"+p[1]+"h"+tail;
  p=core.match(/^([\d,]+) GB dari ([\d,]+) GB$/);
  if(p)return lead+p[1].replace(",",".")+" GB of "+p[2].replace(",",".")+" GB"+tail;
  p=core.match(/^Uptime VPS ([\s\S]+)$/);if(p)return lead+"VPS uptime "+tr(p[1]).trim()+tail;
  p=core.match(/^Load average ([\s\S]+)$/);
  if(p)return lead+"Load average "+p[1].replace(/(\d),(\d)/g,"$1.$2")+tail;
  p=core.match(/^Suhu ([\d,]+)°C$/);if(p)return lead+"Temperature "+p[1].replace(",",".")+"°C"+tail;
  p=core.match(/^(\d+) hari (\d+) jam (\d+) menit$/);
  if(p)return lead+p[1]+"d "+p[2]+"h "+p[3]+"m"+tail;
  p=core.match(/^(\d+) hari (\d+) jam$/);if(p)return lead+p[1]+" days "+p[2]+" hours"+tail;
  p=core.match(/^(\d+) hari$/);if(p)return lead+p[1]+" days"+tail;
  p=core.match(/^(\d+) jam (\d+) menit$/);if(p)return lead+p[1]+" hours "+p[2]+" minutes"+tail;
  p=core.match(/^(\d+) jam$/);if(p)return lead+p[1]+" hours"+tail;
  p=core.match(/^(\d+) menit$/);if(p)return lead+p[1]+" minutes"+tail;
  p=core.match(/^(\d+) detik$/);if(p)return lead+p[1]+" seconds"+tail;
  p=core.match(/^(Aktif|Tidak aktif) \(([^)]*)\)( · sejak ([\s\S]+))?$/);
  if(p)return lead+(p[1]==="Aktif"?"Active":"Inactive")+" ("+p[2]+")"+
    (p[4]?" · since "+tr(p[4]).trim():"")+tail;
  p=core.match(/^Channel sekarang \(([\s\S]+)\)$/);
  if(p)return lead+"Current channel ("+p[1]+")"+tail;
  p=core.match(/^(.+) s\/d (.+)$/);if(p)return lead+p[1]+" to "+(p[2]==="—"?"—":p[2])+tail;
  p=core.match(/^([\s\S]+) Periksa lagi isiannya, lalu coba sekali lagi\.$/);
  if(p)return lead+tr(p[1]).trim()+" Check your entries, then try once more."+tail;
  p=core.match(/^([\s\S]+) Simpan nama akun HP dan password-nya baik-baik ya\.$/);
  if(p)return lead+tr(p[1]).trim()+" Keep your mobile account name and password safe."+tail;
  if(/^\d+,\d+$/.test(core))return lead+core.replace(",",".")+tail;
  if(/^\d+,\d+%$/.test(core))return lead+core.replace(",",".")+tail;
  var out=core.replace(/\b(Senin|Selasa|Rabu|Kamis|Jumat|Sabtu|Minggu|Mei|Agu|Okt|Des)\b/g,
    function(w){return WORDS[w]||w});
  return lead+out+tail;
}
var lang="id";
try{lang=localStorage.getItem("kaleido-lang")||"id"}catch(e){}
if(lang!=="en")lang="id";
var origText=new WeakMap(),origAttr=new WeakMap(),origTitle=document.title,applying=false;
var ATTRS=["placeholder","title","aria-label"];
function setText(node){
  var cur=node.nodeValue;
  if(lang==="en"){
    var orig=origText.get(node);
    if(orig===undefined||(cur!==orig&&cur!==tr(orig))){orig=cur;origText.set(node,orig)}
    var t=tr(orig);if(cur!==t)node.nodeValue=t;
  }else{
    var o=origText.get(node);
    if(o!==undefined&&cur!==o)node.nodeValue=o;
  }
}
function setAttrs(el){
  ATTRS.forEach(function(a){
    if(!el.hasAttribute||!el.hasAttribute(a))return;
    var cur=el.getAttribute(a),store=origAttr.get(el);
    if(!store){store={};origAttr.set(el,store)}
    if(lang==="en"){
      if(store[a]===undefined||(cur!==store[a]&&cur!==tr(store[a])))store[a]=cur;
      var t=tr(store[a]);if(cur!==t)el.setAttribute(a,t);
    }else if(store[a]!==undefined&&cur!==store[a])el.setAttribute(a,store[a]);
  });
}
function walk(root){
  if(!root)return;
  if(root.nodeType===3){setText(root);return}
  if(root.nodeType!==1&&root!==document)return;
  if(root.tagName==="SCRIPT"||root.tagName==="STYLE"||root.tagName==="PRE"||
     root.tagName==="TEXTAREA")return;
  if(root.nodeType===1)setAttrs(root);
  var walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT|NodeFilter.SHOW_ELEMENT,{
    acceptNode:function(n){
      if(n.nodeType===1&&(n.tagName==="SCRIPT"||n.tagName==="STYLE"||
         n.tagName==="PRE"||n.tagName==="TEXTAREA"))return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT}});
  var n;while(n=walker.nextNode()){
    if(n.nodeType===3)setText(n);else setAttrs(n);
  }
}
function apply(){
  applying=true;
  try{
    walk(document.body);
    document.title=lang==="en"?tr(origTitle):origTitle;
    document.documentElement.lang=lang;
    var sw=document.getElementById("lang-switch");
    if(sw)sw.querySelectorAll("button").forEach(function(b){
      var on=b.dataset.lang===lang;
      b.classList.toggle("on",on);b.setAttribute("aria-pressed",on?"true":"false")});
  }finally{applying=false}
}
function setLang(l){
  lang=l==="en"?"en":"id";
  try{localStorage.setItem("kaleido-lang",lang)}catch(e){}
  try{document.cookie="kaleido-lang="+lang+";path=/;max-age=31536000;samesite=lax"}catch(e){}
  apply();
}
function buildSwitch(){
  if(document.getElementById("lang-switch"))return;
  var style=document.createElement("style");
  style.textContent="#lang-switch{display:inline-flex;flex:none;margin-left:auto;"+
   "border:2px solid #000;border-radius:999px;overflow:hidden;background:#fff;"+
   "box-shadow:2px 2px 0 #000}"+
   "#lang-switch button{border:0;background:#fff;color:#0b0b0f;font:inherit;"+
   "font-size:12px;font-weight:700;padding:6px 12px;cursor:pointer;min-height:34px}"+
   "#lang-switch button.on{background:#fde68a}"+
   "#lang-switch button+button{border-left:2px solid #000}"+
   "@media(max-width:720px){#lang-switch button{padding:6px 9px}}";
  document.head.appendChild(style);
  var sw=document.createElement("span");sw.id="lang-switch";
  sw.setAttribute("role","group");sw.setAttribute("aria-label","Bahasa / Language");
  sw.innerHTML='<button type="button" data-lang="id">ID</button>'+
               '<button type="button" data-lang="en">EN</button>';
  sw.querySelectorAll("button").forEach(function(b){
    b.addEventListener("click",function(){setLang(b.dataset.lang)})});
  var header=document.querySelector("header");
  if(header){
    var logout=document.getElementById("logout");
    if(logout&&logout.parentElement===header)header.insertBefore(sw,logout);
    else header.appendChild(sw);
  }else{
    sw.style.position="fixed";sw.style.top="12px";sw.style.right="12px";sw.style.zIndex="99";
    document.body.appendChild(sw);
  }
}
var nativeConfirm=window.confirm;
window.confirm=function(msg){
  return nativeConfirm.call(window,lang==="en"?tr(String(msg)):msg);
};
buildSwitch();
apply();
new MutationObserver(function(muts){
  if(applying||lang!=="en")return;
  applying=true;
  try{
    muts.forEach(function(m){
      if(m.type==="characterData")setText(m.target);
      else if(m.type==="attributes")setAttrs(m.target);
      else m.addedNodes.forEach(function(n){walk(n)});
    });
  }finally{applying=false}
}).observe(document.body,{childList:true,subtree:true,characterData:true,
  attributes:true,attributeFilter:ATTRS});
})();
</script>
</body></html>
"""
