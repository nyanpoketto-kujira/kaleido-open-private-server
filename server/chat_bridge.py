"""Jembatan chat dua arah multi-channel: World Chat Room N <-> Discord.

Pemetaan bebas room <-> channel Discord ada di config "mappings"
(daftar {room, channel_id, enabled, webhook_url}); config lama
(room_id + discord_channel_id) otomatis jadi pemetaan pertama.

Sisi server (modul ini):
- Game -> Discord: handler SendChatMsg memanggil enqueue_game_message()
  untuk pesan ChatRoom; bila room-nya punya pemetaan aktif, pesan
  di-append ke antrean file JSONL lokal yang dikonsumsi layanan
  fih-mod-chatbridge (~/discord-bot/chat_bridge.py) lalu diposting bot
  via webhook ke channel pasangan room tersebut.
- Discord -> Game: layanan bot meng-append pesan manusia dari channel
  pasangan ke antrean JSONL kedua (beserta room tujuannya); thread di
  modul ini mem-poll antrean itu dan menyiarkan ChatMsgNotice type
  ChatRoom hanya ke sesi online yang sedang di room tersebut, dengan
  nama pengirim "[Discord] <nama>".

Antrean file lokal (bukan endpoint HTTP) supaya tidak ada permukaan publik
baru: kedua proses berjalan sebagai user yang sama di VPS yang sama.
Saklar on/off + room/channel ada di ~/.config/kaleido-chatbridge.json
(dibaca ulang bila berubah; tanpa file = aktif dengan default).
Semua kegagalan jembatan ditelan + di-log: chat in-game tidak boleh
gagal gara-gara jembatan.
"""
from __future__ import annotations

import json
import logging
import os
import pickle
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

CONFIG_PATH = Path.home() / ".config" / "kaleido-chatbridge.json"
QUEUE_DIR = Path.home() / ".local" / "share" / "kaleido-chatbridge"
GAME_TO_DISCORD = QUEUE_DIR / "game_to_discord.jsonl"
DISCORD_TO_GAME = QUEUE_DIR / "discord_to_game.jsonl"
SERVER_STATE = QUEUE_DIR / "server_state.json"

DEFAULTS = {
    "enabled": True,
    "game_to_discord": True,
    "discord_to_game": True,
    "room_id": 1,
    "discord_channel_id": "1575096114552766484",
    "discord_guild_id": "1575091451837157446",
    "discord_name_format": "[Discord] {nama}",
    "rate_per_person_sec": 2.0,
    "rate_global_per_minute": 30,
    "max_game_text": 500,
    "max_discord_text": 200,
    "ignore_commands": True,
    "mappings": [],
}

MAX_GAME_TEXT = 500       # game -> Discord (Discord limit 2000)
MAX_DISCORD_TEXT = 200    # Discord -> game (kotak chat in-game sempit)
MAX_NAME = 40
PER_PLAYER_INTERVAL = 2.0     # detik antar pesan per pemain ke Discord
GLOBAL_PER_MINUTE = 30        # batas global game -> Discord
POLL_INTERVAL = 0.5

_config_cache: dict = {}
_config_mtime: float = -1.0
_config_lock = threading.Lock()
_append_lock = threading.Lock()
_rate_lock = threading.Lock()
_last_by_player: dict[int, float] = {}
_global_window: list[float] = []
_started = False


def load_config() -> dict:
    """Config gabungan default + file, di-cache berdasarkan mtime."""
    global _config_cache, _config_mtime
    try:
        mtime = CONFIG_PATH.stat().st_mtime
    except OSError:
        mtime = 0.0
    with _config_lock:
        if mtime != _config_mtime:
            cfg = dict(DEFAULTS)
            if mtime:
                try:
                    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        cfg.update(data)
                except Exception:
                    logger.exception("chatbridge: config tidak terbaca, pakai default")
            _config_cache = cfg
            _config_mtime = mtime
        return dict(_config_cache)


def normalize_mappings(cfg: dict) -> list[dict]:
    """Daftar pemetaan room<->channel yang sah dari config.

    Config baru: "mappings" daftar {room, channel_id, enabled,
    webhook_url}. Config lama tanpa mappings: room_id +
    discord_channel_id (+ webhook lama) jadi pemetaan pertama.
    Room/channel ganda: entri pertama yang menang.
    """
    out: list[dict] = []
    seen_rooms: set[int] = set()
    seen_channels: set[str] = set()
    raw = cfg.get("mappings")
    if isinstance(raw, list) and raw:
        items = raw
    else:
        channel = str(cfg.get("discord_channel_id") or "").strip()
        webhook = str(cfg.get("webhook_url") or "").strip()
        hook_channel = str(cfg.get("webhook_channel_id") or "").strip()
        if hook_channel and hook_channel != channel:
            webhook = ""
        items = [{"room": cfg.get("room_id", 1), "channel_id": channel,
                  "enabled": True, "webhook_url": webhook}]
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
        out.append({
            "room": room,
            "channel_id": channel,
            "enabled": bool(item.get("enabled", True)),
            "webhook_url": str(item.get("webhook_url") or "").strip(),
        })
    return out


def mapping_for_room(room_id, cfg: dict | None = None) -> dict | None:
    cfg = cfg if cfg is not None else load_config()
    try:
        room = int(room_id)
    except (TypeError, ValueError):
        return None
    for m in normalize_mappings(cfg):
        if m["room"] == room:
            return m
    return None


def mapping_for_channel(channel_id, cfg: dict | None = None) -> dict | None:
    cfg = cfg if cfg is not None else load_config()
    channel = str(channel_id or "").strip()
    for m in normalize_mappings(cfg):
        if m["channel_id"] == channel:
            return m
    return None


def sanitize_text(text: str, limit: int) -> str:
    """Satu baris, tanpa karakter kontrol, dipotong ke limit."""
    if not text:
        return ""
    cleaned = "".join(
        ch if (ch >= " " and ch != "\x7f") else " " for ch in str(text)
    )
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def sanitize_name(name: str) -> str:
    return sanitize_text(name, MAX_NAME) or "?"


def _rate_ok(player_id: int, now: float, cfg: dict | None = None) -> bool:
    cfg = cfg or {}
    try:
        interval = float(cfg.get("rate_per_person_sec", PER_PLAYER_INTERVAL))
    except (TypeError, ValueError):
        interval = PER_PLAYER_INTERVAL
    try:
        global_max = int(cfg.get("rate_global_per_minute", GLOBAL_PER_MINUTE))
    except (TypeError, ValueError):
        global_max = GLOBAL_PER_MINUTE
    with _rate_lock:
        last = _last_by_player.get(player_id, 0.0)
        if interval > 0 and now - last < interval:
            return False
        _global_window[:] = [t for t in _global_window if now - t < 60.0]
        if global_max > 0 and len(_global_window) >= global_max:
            return False
        _last_by_player[player_id] = now
        _global_window.append(now)
        return True


def _append_jsonl(path: Path, payload: dict) -> None:
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    with _append_lock:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)


def enqueue_game_message(player_id: int, name: str, text: str,
                         expression: int = 0, head: int = 0,
                         room_id: int = 1) -> bool:
    """Antrekan pesan World Chat pemain untuk diteruskan ke Discord.

    Hanya room yang punya pemetaan aktif yang diteruskan, ke channel
    pasangannya. Mengembalikan True bila terantre. Pesan kosong
    (stiker/ekspresi saja), jembatan mati, room tanpa pemetaan, atau
    kena rate limit -> False. Tidak pernah raise.
    """
    try:
        cfg = load_config()
        if not cfg.get("enabled", True) or not cfg.get("game_to_discord", True):
            return False
        mapping = mapping_for_room(room_id, cfg)
        if mapping is None or not mapping["enabled"]:
            return False
        try:
            limit = int(cfg.get("max_game_text", MAX_GAME_TEXT))
        except (TypeError, ValueError):
            limit = MAX_GAME_TEXT
        clean = sanitize_text(text, max(10, min(limit, 1900)))
        if not clean:
            return False
        if not _rate_ok(int(player_id), time.time(), cfg):
            logger.info("chatbridge: rate limit pemain %s, pesan dilewati",
                        player_id)
            return False
        _append_jsonl(GAME_TO_DISCORD, {
            "room": mapping["room"],
            "channel_id": mapping["channel_id"],
            "player_id": int(player_id),
            "name": sanitize_name(name),
            "text": clean,
            "expression": int(expression or 0),
            "head": int(head or 0),
            "ts": int(time.time() * 1000),
        })
        return True
    except Exception:
        logger.exception("chatbridge: gagal antre pesan game")
        return False


# Head bawaan yang is_show di Head.json: potret Discord->game dipilih
# deterministik dari author_id supaya tiap orang Discord punya PP
# karakter yang tetap (klien hanya menerima head id, bukan URL gambar).
_FALLBACK_HEAD = 41101
_show_heads_cache: list[int] | None = None


def _show_heads() -> list[int]:
    global _show_heads_cache
    if _show_heads_cache is None:
        try:
            data = json.loads(
                Path("resources/data/Head.json").read_text(encoding="utf-8"))
            heads = [int(h["head_i_d"]) for h in data["head"]["datas"]
                     if h.get("is_show") and h.get("head_i_d")]
            _show_heads_cache = heads or [_FALLBACK_HEAD]
        except Exception:
            logger.exception("chatbridge: Head.json tidak terbaca")
            _show_heads_cache = [_FALLBACK_HEAD]
    return _show_heads_cache


def discord_head(author_id: str, name: str = "") -> int:
    """Head id tetap per pengguna Discord (hash author_id/nama)."""
    import hashlib
    key = str(author_id or name or "?")
    digest = hashlib.md5(key.encode("utf-8")).digest()
    heads = _show_heads()
    return heads[int.from_bytes(digest[:4], "little") % len(heads)]


def broadcast_discord_message(name: str, text: str,
                              author_id: str = "",
                              room_id: int | None = None) -> int:
    """Siarkan pesan Discord ke World Chat Room pasangan channel-nya.

    Bentuk ChatMsgNotice sama seperti handlers/SendChatMsg.py bangun,
    type ChatRoom, player_id 0, nama "[Discord] <nama>". Hanya sesi
    online yang chat_channel_id-nya room tersebut. Juga disimpan ke
    riwayat chat publik type 1 supaya pemain yang baru login melihatnya.
    Mengembalikan jumlah sesi terkirim.
    """
    from network.msg_id import MsgId
    from proto.net_pb2 import ChatChannelType, ChatMsgNotice, StatusCode
    from server.scene_data import get_session

    cfg = load_config()
    if room_id is None:
        active = [m for m in normalize_mappings(cfg) if m["enabled"]]
        room_id = active[0]["room"] if active else int(cfg.get("room_id", 1))
    room_id = int(room_id)
    try:
        limit = int(cfg.get("max_discord_text", MAX_DISCORD_TEXT))
    except (TypeError, ValueError):
        limit = MAX_DISCORD_TEXT
    clean = sanitize_text(text, max(10, min(limit, 500)))
    if not clean:
        return 0
    fmt = str(cfg.get("discord_name_format") or "[Discord] {nama}")
    if "{nama}" not in fmt:
        fmt = "[Discord] {nama}"
    sender = sanitize_text(fmt.replace("{nama}", sanitize_name(name)), 60)

    notice = ChatMsgNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.type = ChatChannelType.ChatChannel_ChatRoom
    notice.msg.player_id = 0
    notice.msg.head = discord_head(author_id, name)
    notice.msg.badge = 0
    notice.msg.name = sender
    notice.msg.text = clean
    notice.msg.expression = 0
    notice.msg.send_time = int(time.time() * 1000)
    notice.msg.avatar_frame = 0

    sent = 0
    for session in get_session():
        if getattr(session, "chat_channel_id", None) != room_id:
            continue
        try:
            session.send(MsgId.ChatMsgNotice, notice, 0)
            sent += 1
        except Exception:
            logger.exception("chatbridge: gagal kirim ke pemain %s",
                             getattr(session, "player_id", "?"))

    # Riwayat publik (format dict sama seperti append_chat_history di
    # handlers/SendChatMsg.py untuk PUBLIC_CHANNELS).
    try:
        import utils.db as db
        from config import Config

        raw = db.get_kv(0, "chat_history", "1", b"")
        history = pickle.loads(raw) if raw else []
        history.append({
            "player_id": 0,
            "head": notice.msg.head,
            "badge": 0,
            "name": sender,
            "text": clean,
            "expression": 0,
            "send_time": notice.msg.send_time,
        })
        db.set_kv(0, "chat_history", "1",
                  pickle.dumps(history[-Config.CHAT_HISTORY_MAX:]))
    except Exception:
        logger.exception("chatbridge: gagal simpan riwayat chat")
    return sent


def _load_state() -> dict:
    try:
        return json.loads(SERVER_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        QUEUE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SERVER_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, SERVER_STATE)
    except Exception:
        logger.exception("chatbridge: gagal simpan state")


def _poll_loop() -> None:
    state = _load_state()
    seen_ids: list[str] = list(state.get("seen_ids", []))[-200:]
    offset = state.get("offset")
    inode = state.get("inode")
    if offset is None:
        # Start pertama: jangan replay antrean lama.
        try:
            st = DISCORD_TO_GAME.stat()
            offset, inode = st.st_size, st.st_ino
        except OSError:
            offset, inode = 0, None
        _save_state({"offset": offset, "inode": inode, "seen_ids": seen_ids})
    logger.info("chatbridge: poll Discord->game mulai (offset %s)", offset)

    while True:
        try:
            time.sleep(POLL_INTERVAL)
            try:
                st = DISCORD_TO_GAME.stat()
            except OSError:
                continue
            if inode is not None and st.st_ino != inode:
                offset, inode = 0, st.st_ino
            if st.st_size < offset:  # file dipotong/rotasi
                offset = 0
            if st.st_size == offset:
                continue
            with open(DISCORD_TO_GAME, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
            # Hanya proses baris lengkap; sisa parsial ditunggu tick berikut.
            if not chunk.endswith(b"\n"):
                cut = chunk.rfind(b"\n")
                if cut < 0:
                    continue
                chunk = chunk[: cut + 1]
            offset += len(chunk)
            _cfg = load_config()
            enabled = bool(_cfg.get("enabled", True)
                           and _cfg.get("discord_to_game", True))
            for line in chunk.decode("utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                msg_id = str(item.get("id", ""))
                if msg_id and msg_id in seen_ids:
                    continue
                if msg_id:
                    seen_ids.append(msg_id)
                if not enabled:
                    continue  # saklar mati: konsumsi tapi jangan siarkan
                mapping = None
                if item.get("room") is not None:
                    mapping = mapping_for_room(item.get("room"), _cfg)
                if mapping is None and item.get("channel_id"):
                    mapping = mapping_for_channel(
                        item.get("channel_id"), _cfg)
                if mapping is None and item.get("room") is None \
                        and not item.get("channel_id"):
                    # Antrean lama tanpa room/channel: pemetaan aktif
                    # pertama (perilaku Room 1 yang lama).
                    active = [m for m in normalize_mappings(_cfg)
                              if m["enabled"]]
                    mapping = active[0] if active else None
                if mapping is None or not mapping["enabled"]:
                    continue  # room/channel tanpa pemetaan aktif
                if item.get("channel_id") and \
                        str(item["channel_id"]) != mapping["channel_id"]:
                    continue  # pasangan room/channel tidak cocok
                sent = broadcast_discord_message(
                    str(item.get("name", "?")), str(item.get("text", "")),
                    str(item.get("author_id", "")),
                    room_id=mapping["room"])
                logger.info("chatbridge: Discord->game room %s dari %s "
                            "terkirim ke %d sesi", mapping["room"],
                            sanitize_name(str(item.get("name", "?"))), sent)
            seen_ids = seen_ids[-200:]
            _save_state({"offset": offset, "inode": inode,
                         "seen_ids": seen_ids})
        except Exception:
            logger.exception("chatbridge: poll loop error, lanjut")
            time.sleep(2.0)


def start() -> None:
    """Mulai thread poll Discord->game (idempotent, daemon)."""
    global _started
    if _started:
        return
    _started = True
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    thread = threading.Thread(target=_poll_loop, daemon=True,
                              name="chat-bridge")
    thread.start()
    logger.info("chatbridge: aktif (config %s)", CONFIG_PATH)
