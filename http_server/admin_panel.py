"""Web admin panel for of-ps (Fase 3 P2, 2026-12-04).

Idea adopted from TheReal3rd/of-ps (web panel on port 21110 with
Players/Tools/Console/Settings, mass mail, soft reboot) -- but with the
hardening their panel lacks, because theirs is plain HTTP on 0.0.0.0:21110
with a cookie without Secure and an arbitrary console command:

1. BIND: localhost only. The panel refuses to start on any non-loopback
   host (127.0.0.1 / ::1 / localhost). Remote access must go through an
   SSH tunnel; see ~/workspace/ofps-bug-hunt/admin-panel-20261204.md.
2. AUTH: a random Bearer token, generated once at first start and stored
   in ~/.config/ofps-admin/token (0600). It is printed ONCE to the server
   log when generated. No token is hardcoded anywhere in this repo.
   Every endpoint requires the token (Authorization: Bearer <token>).
3. CONSOLE: not arbitrary. Only CONSOLE_WHITELIST commands may run
   (players, save, mail, kick, link); anything else is rejected. There is
   no eval / exec / shell anywhere in this module.
4. RATE LIMIT + AUDIT: 5 failed auth attempts from one IP lock that IP
   out for 10 minutes (429); every admin action is appended to
   data/admin_audit.log (JSON lines) and to the server log.

The panel is a SEPARATE FastAPI app served by its own uvicorn instance on
127.0.0.1:21110 -- it is NOT mounted on the main 0.0.0.0:21000 app, so the
admin surface never inherits the public bind. http_server/server.py only
starts it in a daemon thread; see start() below.

Features:
- GET  /admin/               single-page UI (token in sessionStorage)
- GET  /admin/api/status     online count + pid
- GET  /admin/api/players    online players (id, name, scene, channel)
- POST /admin/api/kick       kick one online player (PlayerOffline KICK)
- POST /admin/api/ban        persistent ban (JSON store) + immediate kick
- POST /admin/api/unban      lift a ban
- POST /admin/api/mute       persistent mute record (see note below)
- POST /admin/api/unmute     lift a mute
- GET  /admin/api/moderation list bans + mutes
- POST /admin/api/announce   system-channel chat message to all online
- POST /admin/api/mail       in-game mail to one player or all players,
                             via the existing console `mail` command
- POST /admin/api/console    whitelisted console commands only
- POST /admin/api/reboot     soft reboot: db.save() then os.execv the
                             same process (same PID, no kill signal)

LIMITS (honest, by design -- see the doc file):
- Ban is enforced at the launcher/oauth login path (/api/login in
  http_server/server.py, via is_banned()); a banned player who already
  holds a game token can still open a raw TCP session until the
  VerifyLoginToken hook lands (follow-up, needs a handler edit).
- Mute is a persistent RECORD only for now: enforcing it needs a hook in
  handlers/SendChatMsg.py, which is outside this task's file scope.
- Announcement uses the System chat channel (ChatMsgNotice type 3);
  how the client renders it has not been E2E-verified with a tester yet.
- Soft reboot re-execs sys.executable + sys.argv, so it only works when
  the server was started as `python main.py` (tmux / systemd); if the
  process was started some other way, restart it by hand instead.

This module is CODE ONLY: it goes live at the next server restart.
"""

import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

import utils.cmd_exec as cmd_exec
import utils.db as db
from network.msg_id import MsgId
from proto.net_pb2 import ChatChannelType, ChatMsgNotice, StatusCode
from server.scene_data import get_session

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"

# ---------------------------------------------------------------------------
# Configuration: bind + port + token
# ---------------------------------------------------------------------------

ADMIN_HOST = os.environ.get("OF_ADMIN_HOST", "127.0.0.1").strip() or "127.0.0.1"
try:
    ADMIN_PORT = int(os.environ.get("OF_ADMIN_PORT", "21110") or 21110)
except ValueError:
    ADMIN_PORT = 21110

# The panel NEVER listens on a public interface. Anything that is not
# loopback is refused at start() -- even if the operator sets it on purpose
# via OF_ADMIN_HOST. Remote access goes through `ssh -L 21110:127.0.0.1:21110`.
ALLOWED_BIND_HOSTS = ("127.0.0.1", "::1", "localhost")

TOKEN_DIR = Path.home() / ".config" / "ofps-admin"
TOKEN_FILE = TOKEN_DIR / "token"
AUDIT_FILE = DATA_DIR / "admin_audit.log"
MODERATION_FILE = DATA_DIR / "admin_moderation.json"

ANNOUNCE_SENDER = "[Admin]"
MAIL_MAX_ATTACHMENTS = 8


def _load_token() -> str:
    """Return the admin token.

    Precedence: OF_ADMIN_TOKEN env (operator override) -> token file
    (~/.config/ofps-admin/token, 0600) -> generate once, store 0600, and
    print it ONCE to the server log. The token is never in the repo.
    """
    env_token = os.environ.get("OF_ADMIN_TOKEN", "").strip()
    if env_token:
        return env_token
    try:
        if TOKEN_FILE.is_file():
            token = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if token:
                return token
    except Exception:
        logger.exception("admin panel: could not read token file %s", TOKEN_FILE)
    token = secrets.token_urlsafe(32)
    try:
        TOKEN_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(TOKEN_DIR, 0o700)
        fd, tmp = tempfile.mkstemp(dir=str(TOKEN_DIR), prefix=".token-")
        try:
            os.write(fd, token.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_FILE)
    except Exception:
        logger.exception("admin panel: could not store token file %s", TOKEN_FILE)
    # Printed exactly once, at generation time. After this the operator reads
    # it back from the 0600 file; it is never logged again.
    logger.info(
        "OF-PS ADMIN PANEL TOKEN (generated once, stored in %s): %s",
        TOKEN_FILE,
        token,
    )
    return token


ADMIN_TOKEN = _load_token()
# Constant-time compare needs equal-length inputs to be meaningful; hashing
# both sides first also avoids leaking the token length through timing.
_ADMIN_TOKEN_HASH = hashlib.sha256(ADMIN_TOKEN.encode("utf-8")).digest()


# ---------------------------------------------------------------------------
# Auth: Bearer token + per-IP failed-attempt lockout
# ---------------------------------------------------------------------------

MAX_FAILED_ATTEMPTS = 5
FAIL_WINDOW_SEC = 600  # 10 minutes: failures older than this do not count
LOCKOUT_SEC = 600  # 10 minutes locked out after MAX_FAILED_ATTEMPTS

_failed_lock = threading.Lock()
_failed_attempts: dict = {}  # ip -> {"count": int, "first": float, "locked_until": float}


def _client_ip(request: Request) -> str:
    if request.client is not None:
        return request.client.host or "unknown"
    return "unknown"


def _is_locked_out(ip: str) -> bool:
    with _failed_lock:
        rec = _failed_attempts.get(ip)
        if not rec:
            return False
        if rec.get("locked_until", 0) > time.monotonic():
            return True
        if time.monotonic() - rec.get("first", 0) > FAIL_WINDOW_SEC:
            # Window expired without reaching the limit: forget it.
            _failed_attempts.pop(ip, None)
        return False


def _record_failed(ip: str) -> None:
    now = time.monotonic()
    with _failed_lock:
        rec = _failed_attempts.get(ip)
        if not rec or now - rec.get("first", 0) > FAIL_WINDOW_SEC:
            rec = {"count": 0, "first": now, "locked_until": 0.0}
            _failed_attempts[ip] = rec
        rec["count"] += 1
        if rec["count"] >= MAX_FAILED_ATTEMPTS:
            rec["locked_until"] = now + LOCKOUT_SEC
            logger.warning(
                "admin panel: IP %s locked out for %ss after %s failed auth attempts",
                ip,
                LOCKOUT_SEC,
                rec["count"],
            )


def _record_success(ip: str) -> None:
    with _failed_lock:
        _failed_attempts.pop(ip, None)


async def require_admin(request: Request):
    """FastAPI dependency: every admin endpoint requires a valid token.

    Missing/wrong token -> 401 (and the failure counts toward lockout).
    5 failures from one IP within 10 minutes -> 429 for 10 minutes.
    """
    ip = _client_ip(request)
    if _is_locked_out(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Try again later.",
        )
    auth = request.headers.get("Authorization", "")
    presented = auth[7:] if auth.startswith("Bearer ") else ""
    presented_hash = hashlib.sha256(presented.encode("utf-8")).digest()
    if not presented or not hmac.compare_digest(presented_hash, _ADMIN_TOKEN_HASH):
        _record_failed(ip)
        logger.warning("admin panel: failed auth attempt from %s", ip)
        raise HTTPException(status_code=401, detail="Unauthorized")
    _record_success(ip)
    return True


# ---------------------------------------------------------------------------
# Audit log: every admin action, JSON lines, best-effort (never breaks a call)
# ---------------------------------------------------------------------------


def _audit(request: Request, action: str, detail: dict, ok: bool = True) -> None:
    entry = {
        "ts": int(time.time()),
        "ip": _client_ip(request),
        "action": action,
        "detail": detail,
        "ok": ok,
    }
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        logger.exception("admin panel: could not append audit log")
    logger.info("admin action %s ok=%s detail=%s", action, ok, detail)


# ---------------------------------------------------------------------------
# Moderation store: persistent bans + mutes (data/admin_moderation.json)
# ---------------------------------------------------------------------------
# Atomic write (tempfile + os.replace) so a crash mid-write never leaves a
# half-written store. Reads are cached by file mtime because is_banned()
# runs on the login path.

_mod_lock = threading.RLock()
_mod_cache = {"mtime": None, "data": None}


def _empty_moderation() -> dict:
    return {"bans": {}, "mutes": {}}


def _load_moderation() -> dict:
    with _mod_lock:
        try:
            mtime = MODERATION_FILE.stat().st_mtime
        except FileNotFoundError:
            return _empty_moderation()
        except Exception:
            logger.exception("admin panel: could not stat moderation store")
            return _empty_moderation()
        if _mod_cache["mtime"] == mtime and _mod_cache["data"] is not None:
            return json.loads(json.dumps(_mod_cache["data"]))
        try:
            data = json.loads(MODERATION_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("moderation store is not a JSON object")
            data.setdefault("bans", {})
            data.setdefault("mutes", {})
            if not isinstance(data["bans"], dict) or not isinstance(data["mutes"], dict):
                raise ValueError("moderation store bans/mutes are not objects")
        except Exception:
            logger.exception("admin panel: moderation store unreadable, treating as empty")
            return _empty_moderation()
        _mod_cache["mtime"] = mtime
        _mod_cache["data"] = data
        return json.loads(json.dumps(data))


def _save_moderation(data: dict) -> None:
    with _mod_lock:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix=".admin_moderation-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, MODERATION_FILE)
        try:
            _mod_cache["mtime"] = MODERATION_FILE.stat().st_mtime
        except OSError:
            _mod_cache["mtime"] = None
        _mod_cache["data"] = json.loads(json.dumps(data))


def _prune_expired(data: dict) -> bool:
    """Drop expired bans/mutes in place. Returns True if anything changed."""
    now_ms = int(time.time() * 1000)
    changed = False
    for section in ("bans", "mutes"):
        for pid in list(data.get(section, {}).keys()):
            until = data[section][pid].get("until_ms")
            if until is not None and until <= now_ms:
                del data[section][pid]
                changed = True
    return changed


def _lookup(data: dict, section: str, player_id: int):
    entry = data.get(section, {}).get(str(player_id))
    if not entry:
        return None
    until = entry.get("until_ms")
    if until is not None and until <= int(time.time() * 1000):
        # Expired: prune lazily and report "not moderated".
        fresh = _load_moderation()
        if _prune_expired(fresh):
            try:
                _save_moderation(fresh)
            except Exception:
                logger.exception("admin panel: could not prune expired moderation")
        return None
    return entry


def is_banned(player_id: int) -> bool:
    """True if the player is currently banned. Used by the /api/login gate
    in http_server/server.py. Fail-open on store errors (logged): a corrupt
    moderation file must never lock every player out of login."""
    try:
        return _lookup(_load_moderation(), "bans", int(player_id)) is not None
    except Exception:
        logger.exception("admin panel: is_banned check failed for %s", player_id)
        return False


def is_muted(player_id: int) -> bool:
    """True if the player is currently muted (record only for now -- see
    the module docstring: chat enforcement needs a SendChatMsg hook)."""
    try:
        return _lookup(_load_moderation(), "mutes", int(player_id)) is not None
    except Exception:
        logger.exception("admin panel: is_muted check failed for %s", player_id)
        return False


# ---------------------------------------------------------------------------
# Game actions (via existing code only -- nothing reimplemented here)
# ---------------------------------------------------------------------------


def _online_players() -> list:
    out = []
    for session in get_session():
        try:
            out.append(
                {
                    "player_id": session.player_id,
                    "player_name": session.player_name,
                    "scene_id": session.scene_id,
                    "channel_id": session.channel_id,
                }
            )
        except Exception:
            logger.exception("admin panel: could not read session info")
    return out


def _kick_player(player_id: int) -> None:
    """Kick one online player via the existing console `kick` command
    (PlayerOfflineRsp reason KICK). No-op with a warning if offline."""
    cmd_exec.cmd_exec(f"kick {int(player_id)}")


def _announce(text: str) -> int:
    """Broadcast a system-channel chat message to every online player.

    Reuses the exact ChatMsgNotice shape handlers/SendChatMsg.py builds
    (status/type/msg fields), with type System (3), sender "[Admin]" and
    player_id 0. Returns how many sessions it was sent to.
    """
    notice = ChatMsgNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.type = ChatChannelType.ChatChannel_System
    notice.msg.player_id = 0
    notice.msg.head = 0
    notice.msg.badge = 0
    notice.msg.name = ANNOUNCE_SENDER
    notice.msg.text = text
    notice.msg.expression = 0
    notice.msg.send_time = int(time.time() * 1000)
    notice.msg.avatar_frame = 0
    sent = 0
    for session in get_session():
        try:
            session.send(MsgId.ChatMsgNotice, notice, 0)
            sent += 1
        except Exception:
            logger.exception(
                "admin panel: announce failed for player %s", session.player_id
            )
    return sent


def _send_mail(player_id: int, title: str, content: str, items: list) -> None:
    """Send one in-game mail via the existing console `mail` command
    (utils/cmd_exec.mail: validates the player + every item id, writes the
    mail row, pushes ReceiveMailNotice if the player is online). Title /
    content must not contain "|" -- it is the field separator there."""
    attach = " ".join(f"{it['item_id']}:{it['num']}" for it in items)
    cmd_exec.cmd_exec(f"mail {int(player_id)} {title} | {content} | {attach}")


def _soft_reboot() -> None:
    """Soft reboot: save, then re-exec this same process (same PID).

    This is NOT a kill: db.save() runs first (IN_MEMORY mode snapshot),
    then os.execv replaces the process image with a fresh `python main.py`
    (sys.argv), so main() runs again from scratch. The HTTP 202 reply is
    sent before the reboot thread fires, hence the 1 s delay. Only works
    when the server was started as `python main.py`; otherwise restart by
    hand (see the doc file).
    """
    time.sleep(1.0)
    try:
        db.save()
        logger.info("admin panel: soft reboot -- database saved")
    except Exception:
        logger.exception("admin panel: soft reboot -- db.save() failed, rebooting anyway")
    try:
        logging.shutdown()
    except Exception:
        pass
    os.execv(sys.executable, [sys.executable] + sys.argv)


# ---------------------------------------------------------------------------
# Console whitelist: the ONLY console commands the panel may run.
# ---------------------------------------------------------------------------
# Decided from utils/cmd_exec.py (cmd_exec dispatch). Deliberately NOT
# included: `give` (arbitrary items, incl. `give all`), `unlock` (grants
# emotes/actions), `firework` / `time` (global effects for everyone),
# `tp` / `tpd` (teleports players). Everything else is rejected with 400.
# There is no eval / exec / shell anywhere in this module.

CONSOLE_WHITELIST = ("players", "save", "mail", "kick", "link")


def run_console_command(command: str) -> dict:
    """Run one whitelisted console command via utils.cmd_exec.cmd_exec.

    Raises ValueError for anything outside the whitelist or malformed.
    Output goes to the server log (cmd_exec only logs); the return value
    just confirms what ran.
    """
    parts = (command or "").strip().split()
    if not parts:
        raise ValueError("empty command")
    verb = parts[0]
    if verb not in CONSOLE_WHITELIST:
        raise ValueError(
            f"command '{verb}' is not allowed (allowed: {', '.join(CONSOLE_WHITELIST)})"
        )
    if verb == "kick":
        # Panel kicks one player only; `kick all` is refused.
        if len(parts) != 2 or not parts[1].lstrip("+-").isdigit():
            raise ValueError("usage: kick <player_id>")
    if verb == "mail":
        if "|" not in command:
            raise ValueError("usage: mail <player_id> <title> | <content> | <item_id[:num]> ...")
    cmd_exec.cmd_exec(command.strip())
    return {"ok": True, "command": verb}


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------


class PlayerRef(BaseModel):
    player_id: int = Field(..., gt=0)


class ModerateRequest(BaseModel):
    player_id: int = Field(..., gt=0)
    reason: str = Field(default="", max_length=200)
    # Duration in minutes; null = permanent (ban) / until lifted (mute).
    duration_minutes: int | None = Field(default=None, gt=0, le=60 * 24 * 365)


class AnnounceRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=500)


class MailItem(BaseModel):
    item_id: int = Field(..., gt=0)
    num: int = Field(default=1, gt=0, le=9999)


class MailRequest(BaseModel):
    # "all" = every registered player (db.get_player_ids()); otherwise one id.
    target: str | int
    title: str = Field(..., min_length=1, max_length=100)
    content: str = Field(..., min_length=1, max_length=1000)
    items: list[MailItem] = Field(..., min_length=1, max_length=MAIL_MAX_ATTACHMENTS)


class ConsoleRequest(BaseModel):
    command: str = Field(..., min_length=1, max_length=2000)


class RebootRequest(BaseModel):
    confirm: bool = False


# ---------------------------------------------------------------------------
# FastAPI app (separate from the main 0.0.0.0:21000 app -- localhost only)
# ---------------------------------------------------------------------------

admin_app = FastAPI(title="of-ps admin panel", docs_url=None, redoc_url=None)


@admin_app.get("/admin/", response_class=HTMLResponse)
async def admin_index(_ok: bool = Depends(require_admin)):
    return HTMLResponse(_ADMIN_HTML)


@admin_app.get("/admin/api/status")
async def admin_status(_ok: bool = Depends(require_admin)):
    return {
        "ok": True,
        "pid": os.getpid(),
        "online": len(_online_players()),
        "bind": f"{ADMIN_HOST}:{ADMIN_PORT}",
    }


@admin_app.get("/admin/api/players")
async def admin_players(_ok: bool = Depends(require_admin)):
    players = _online_players()
    for p in players:
        p["banned"] = is_banned(p["player_id"])
        p["muted"] = is_muted(p["player_id"])
    return {"ok": True, "players": players}


@admin_app.post("/admin/api/kick")
async def admin_kick(req: PlayerRef, request: Request, _ok: bool = Depends(require_admin)):
    _kick_player(req.player_id)
    _audit(request, "kick", {"player_id": req.player_id})
    return {"ok": True, "player_id": req.player_id}


@admin_app.post("/admin/api/ban")
async def admin_ban(req: ModerateRequest, request: Request, _ok: bool = Depends(require_admin)):
    now_ms = int(time.time() * 1000)
    until_ms = (
        None if req.duration_minutes is None else now_ms + req.duration_minutes * 60000
    )
    data = _load_moderation()
    data["bans"][str(req.player_id)] = {
        "player_id": req.player_id,
        "reason": req.reason,
        "until_ms": until_ms,
        "at": now_ms,
    }
    _save_moderation(data)
    _kick_player(req.player_id)  # banned players are kicked at once
    _audit(
        request,
        "ban",
        {"player_id": req.player_id, "reason": req.reason, "until_ms": until_ms},
    )
    return {"ok": True, "player_id": req.player_id, "until_ms": until_ms}


@admin_app.post("/admin/api/unban")
async def admin_unban(req: PlayerRef, request: Request, _ok: bool = Depends(require_admin)):
    data = _load_moderation()
    removed = data["bans"].pop(str(req.player_id), None) is not None
    _save_moderation(data)
    _audit(request, "unban", {"player_id": req.player_id, "removed": removed})
    return {"ok": True, "player_id": req.player_id, "removed": removed}


@admin_app.post("/admin/api/mute")
async def admin_mute(req: ModerateRequest, request: Request, _ok: bool = Depends(require_admin)):
    now_ms = int(time.time() * 1000)
    until_ms = (
        None if req.duration_minutes is None else now_ms + req.duration_minutes * 60000
    )
    data = _load_moderation()
    data["mutes"][str(req.player_id)] = {
        "player_id": req.player_id,
        "reason": req.reason,
        "until_ms": until_ms,
        "at": now_ms,
    }
    _save_moderation(data)
    _audit(
        request,
        "mute",
        {"player_id": req.player_id, "reason": req.reason, "until_ms": until_ms},
    )
    return {"ok": True, "player_id": req.player_id, "until_ms": until_ms}


@admin_app.post("/admin/api/unmute")
async def admin_unmute(req: PlayerRef, request: Request, _ok: bool = Depends(require_admin)):
    data = _load_moderation()
    removed = data["mutes"].pop(str(req.player_id), None) is not None
    _save_moderation(data)
    _audit(request, "unmute", {"player_id": req.player_id, "removed": removed})
    return {"ok": True, "player_id": req.player_id, "removed": removed}


@admin_app.get("/admin/api/moderation")
async def admin_moderation(_ok: bool = Depends(require_admin)):
    data = _load_moderation()
    if _prune_expired(data):
        try:
            _save_moderation(data)
        except Exception:
            logger.exception("admin panel: could not prune expired moderation")
    return {
        "ok": True,
        "bans": sorted(data["bans"].values(), key=lambda e: e["player_id"]),
        "mutes": sorted(data["mutes"].values(), key=lambda e: e["player_id"]),
    }


@admin_app.post("/admin/api/announce")
async def admin_announce(req: AnnounceRequest, request: Request, _ok: bool = Depends(require_admin)):
    text = req.text.strip()
    sent = _announce(text)
    _audit(request, "announce", {"text": text, "sent_to": sent})
    return {"ok": True, "sent_to": sent}


@admin_app.post("/admin/api/mail")
async def admin_mail(req: MailRequest, request: Request, _ok: bool = Depends(require_admin)):
    if "|" in req.title or "|" in req.content:
        _audit(request, "mail", {"error": "title/content contain |"}, ok=False)
        raise HTTPException(
            status_code=400, detail="title and content must not contain '|'"
        )
    items = [{"item_id": it.item_id, "num": it.num} for it in req.items]
    if req.target == "all":
        try:
            targets = [int(pid) for pid in db.get_player_ids()]
        except Exception:
            logger.exception("admin panel: get_player_ids failed for mass mail")
            raise HTTPException(status_code=500, detail="could not list players")
    else:
        try:
            target_id = int(req.target)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="target must be 'all' or a player id")
        if target_id <= 0:
            raise HTTPException(status_code=400, detail="target must be 'all' or a player id")
        try:
            exists = db.get_players_info(target_id, "player_id")
        except Exception:
            logger.exception("admin panel: player lookup failed for mail")
            raise HTTPException(status_code=500, detail="could not look up player")
        if not exists:
            raise HTTPException(status_code=404, detail="player not found")
        targets = [target_id]
    sent = 0
    for pid in targets:
        try:
            _send_mail(pid, req.title.strip(), req.content.strip(), items)
            sent += 1
        except Exception:
            logger.exception("admin panel: mass mail failed for player %s", pid)
    _audit(
        request,
        "mail",
        {"target": req.target, "title": req.title, "items": items, "sent": sent,
         "targets": len(targets)},
    )
    return {"ok": True, "sent": sent, "targets": len(targets)}


@admin_app.post("/admin/api/console")
async def admin_console(req: ConsoleRequest, request: Request, _ok: bool = Depends(require_admin)):
    try:
        result = run_console_command(req.command)
    except ValueError as e:
        _audit(request, "console", {"command": req.command, "error": str(e)}, ok=False)
        raise HTTPException(status_code=400, detail=str(e))
    _audit(request, "console", {"command": req.command})
    return result


@admin_app.post("/admin/api/reboot")
async def admin_reboot(req: RebootRequest, request: Request, _ok: bool = Depends(require_admin)):
    if not req.confirm:
        _audit(request, "reboot", {"error": "confirm=false"}, ok=False)
        raise HTTPException(
            status_code=400, detail="set confirm=true to soft-reboot the server"
        )
    _audit(request, "reboot", {"confirm": True})
    threading.Thread(target=_soft_reboot, daemon=True, name="admin-soft-reboot").start()
    return JSONResponse(
        {"ok": True, "detail": "soft reboot scheduled: saving, then re-execing the server process"},
        status_code=202,
    )


# ---------------------------------------------------------------------------
# Minimal single-page UI (token kept in sessionStorage, sent as Bearer)
# ---------------------------------------------------------------------------

_ADMIN_HTML = """<!DOCTYPE html>
<html lang="id"><head><meta charset="utf-8">
<title>of-ps admin panel</title>
<style>body{font-family:system-ui,sans-serif;max-width:720px;margin:2em auto;padding:0 1em}
input,textarea,button{font:inherit;margin:.2em 0;padding:.4em}input,textarea{width:100%;box-sizing:border-box}
section{border:1px solid #ccc;border-radius:8px;padding:1em;margin:1em 0}
pre{background:#111;color:#ddd;padding:1em;overflow:auto;max-height:300px}</style>
</head><body>
<h1>of-ps admin panel</h1>
<p>Panel ini hanya listen di <b>127.0.0.1:21110</b>. Token dibaca dari
<code>~/.config/ofps-admin/token</code> (dibuat sekali saat server pertama start).</p>
<label>Token admin <input id="tok" type="password" autocomplete="off"></label>
<button onclick="saveTok()">Simpan token (tab ini saja)</button>
<section><h2>Pemain online</h2><button onclick="api('GET','/admin/api/players')">Refresh</button>
<pre id="players"></pre></section>
<section><h2>Kick / Ban / Mute</h2>
<input id="pid" type="number" placeholder="player_id">
<input id="reason" placeholder="alasan (opsional)">
<input id="dur" type="number" placeholder="durasi menit (kosong = permanen)">
<button onclick="mod('kick')">Kick</button>
<button onclick="mod('ban')">Ban</button>
<button onclick="mod('unban')">Unban</button>
<button onclick="mod('mute')">Mute</button>
<button onclick="mod('unmute')">Unmute</button>
<button onclick="api('GET','/admin/api/moderation')">Lihat ban/mute</button></section>
<section><h2>Announcement</h2>
<textarea id="ann" placeholder="Pesan untuk semua pemain online"></textarea>
<button onclick="announce()">Kirim announcement</button></section>
<section><h2>Mail massal / per pemain</h2>
<input id="mtarget" placeholder='target: "all" atau player_id'>
<input id="mtitle" placeholder="judul">
<textarea id="mcontent" placeholder="isi"></textarea>
<input id="mitems" placeholder="item, contoh: 101:5 102:1 (wajib >=1 item)">
<button onclick="mail()">Kirim mail</button></section>
<section><h2>Console (whitelist: players, save, mail, kick, link)</h2>
<input id="cmd" placeholder="contoh: players">
<button onclick="consoleCmd()">Jalankan</button></section>
<section><h2>Soft reboot</h2>
<p>Save database lalu re-exec proses server (PID tetap).</p>
<button onclick="reboot()">Soft reboot (konfirmasi)</button></section>
<pre id="out"></pre>
<script>
let tok = sessionStorage.getItem('ofps_admin_token') || '';
document.getElementById('tok').value = tok;
function saveTok(){ tok = document.getElementById('tok').value.trim();
  sessionStorage.setItem('ofps_admin_token', tok); show('Token disimpan untuk tab ini.'); }
function show(x){ document.getElementById('out').textContent =
  (typeof x === 'string' ? x : JSON.stringify(x, null, 2)); }
async function api(method, path, body){
  const r = await fetch(path, {method, headers: {'Authorization': 'Bearer ' + tok,
    'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined});
  const j = await r.json().catch(() => ({status: r.status}));
  if (path.includes('players')) document.getElementById('players').textContent = JSON.stringify(j, null, 2);
  show({http: r.status, ...j}); return j;
}
async function mod(kind){
  const pid = parseInt(document.getElementById('pid').value, 10);
  const reason = document.getElementById('reason').value;
  const dur = parseInt(document.getElementById('dur').value, 10);
  const body = {player_id: pid};
  if (kind === 'ban' || kind === 'mute'){ body.reason = reason;
    if (!isNaN(dur)) body.duration_minutes = dur; }
  await api('POST', '/admin/api/' + kind, body);
}
async function announce(){ await api('POST', '/admin/api/announce',
  {text: document.getElementById('ann').value}); }
async function mail(){
  const items = document.getElementById('mitems').value.trim().split(/\\s+/).map(s => {
    const [item_id, num] = s.split(':'); return {item_id: parseInt(item_id, 10), num: parseInt(num || '1', 10)}; });
  let target = document.getElementById('mtarget').value.trim();
  if (target !== 'all') target = parseInt(target, 10);
  await api('POST', '/admin/api/mail', {target,
    title: document.getElementById('mtitle').value,
    content: document.getElementById('mcontent').value, items});
}
async function consoleCmd(){ await api('POST', '/admin/api/console',
  {command: document.getElementById('cmd').value}); }
async function reboot(){ if (confirm('Soft reboot server? (save + re-exec proses)'))
  await api('POST', '/admin/api/reboot', {confirm: true}); }
</script></body></html>
"""


def start():
    """Start the admin panel (called in a daemon thread from
    http_server/server.py start()). Refuses any non-loopback bind."""
    if ADMIN_HOST not in ALLOWED_BIND_HOSTS:
        logger.error(
            "admin panel refused to start: OF_ADMIN_HOST=%r is not loopback; "
            "use 127.0.0.1 and an SSH tunnel instead",
            ADMIN_HOST,
        )
        return
    logger.info(
        "admin panel listening on http://%s:%s (localhost only; Bearer token required)",
        ADMIN_HOST,
        ADMIN_PORT,
    )
    uvicorn.run(
        "http_server.admin_panel:admin_app",
        host=ADMIN_HOST,
        port=ADMIN_PORT,
        log_level="warning",
    )
