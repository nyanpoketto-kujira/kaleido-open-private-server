from fastapi import Depends, FastAPI, Request, Response, HTTPException, status
from fastapi.responses import JSONResponse, PlainTextResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from pathlib import Path
import asyncio
import logging
import threading
import time
import uvicorn
import os
from urllib.parse import urlencode

from http_server.handlers.dispatch_handler import DispatchHandler
from http_server.client_versions import request_params
from http_server.handlers.oauth_handler import OAuthHandler
import utils.db as db
from config import Config

logger = logging.getLogger(__name__)

APP_DIR = Path("resources").resolve()
WEBSTATIC_DIR = APP_DIR / "webstatic"
ASSETS_DIR = APP_DIR / "assets"

app = FastAPI(title="gadget")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LoginRequest(BaseModel):
    username: str
    password: str


def millis() -> int:
    return round(time.time() * 1000)


# --- Login pacing (Fase 1) -------------------------------------------------
# /api/login and /api/register are the burst entry point: every player must
# pass through one of them (oauth page, launcher pre-flight) before the game
# client opens its TCP login, so pacing here also paces the TCP login stream
# that follows. Both endpoints share the DB lock (lock_db), but they do NOT
# share one budget: /api/login draws from the login bucket and /api/register
# from a separate register bucket (below). Register is the heaviest single
# lock holder in the system (init_player's 11,882-row executemany) and a
# cold burst of new accounts costs 3 HTTP calls per bot (login->register->
# login) while a returning player costs only 1, so register must neither
# starve login nor be starved by it.
#
# Shape of failure: the game client is fixed and does not auto-retry, so a
# rejected login must use a shape the client already understands - HTTP 200
# with {"success": false, "msg": ...}, the same shape as "Username not
# found." / "Incorrect password.". The oauth page shows the message and the
# user clicks Log in again; the launcher pre-flight shows it as a red error
# and the user presses PLAY again. That is why the normal case here is a
# QUEUE (wait for a token), not a reject: requests only fail fast with
# "Server is busy. Please try again." after waiting LOGIN_MAX_WAIT_SEC
# (login) / REGISTER_MAX_WAIT_SEC (register).
# Max wait is 10 s to match the load-test harness's 10 s urllib timeout.
# Note it EXCEEDS the launcher pre-flight's 5 s HTTP timeout, so a launcher
# pre-flight request can time out client-side before the server's fail-fast
# fires; the pre-flight retry (with backoff) is what turns that into a
# delayed success instead of a failure.
# Login rate 30/s (bucket tuning, 2026-11-28): each login holds lock_db
# ~5-25 ms, so 30/s is ~15-75% of the lock, leaving headroom for gameplay
# DB work. 30/s is a TUNING CHOICE made now and must be validated by the
# re-measurement: if it shows rate 30 hurts (lock saturation, worse p95),
# revert LOGIN_RATE_PER_SEC and LOGIN_BUCKET_BURST to 20. Register stays
# at 20/s - its bulk insert is the longest single lock hold, so its budget
# stays conservative.
#
# The token WAIT runs on the asyncio event loop, not in the threadpool
# (Fase 1 bucket fix): the gate is an async FastAPI dependency
# (_acquire_login_slot_async) that awaits the bucket with asyncio.sleep
# BEFORE the plain-def endpoint is dispatched to the threadpool. The old
# code waited inside the sync endpoint, so every waiting request held one
# of FastAPI's 40 threadpool threads for up to LOGIN_MAX_WAIT_SEC - a cold
# burst of 300 HTTP calls (100 bots x login->register->login) filled the
# pool and the clients timed out at 10 s even though tokens were still
# being refilled. Now a waiting request holds no thread at all; the
# threadpool is only used for the actual DB work after the gate.
# One consequence of a dependency: it runs BEFORE the endpoint's own body
# validation, so a malformed /api/register request (bad username/password
# shape) consumes a token before it is rejected with 422. That is
# accepted: the real clients (oauth page, launcher pre-flight) always
# send well-formed requests, and one token is cheap. The endpoint's cheap
# input validation still runs before any DB work.
LOGIN_RATE_PER_SEC = 30.0
LOGIN_BUCKET_BURST = 30
LOGIN_MAX_WAIT_SEC = 10.0

REGISTER_RATE_PER_SEC = 20.0
REGISTER_BUCKET_BURST = 20
REGISTER_MAX_WAIT_SEC = 10.0


class _LoginTokenBucket:
    """Token bucket with an async wait. acquire_async() waits (up to
    max_wait) for a token using asyncio.sleep, so it runs on the event
    loop and never holds a threadpool thread while waiting. The lock is
    only held for the token arithmetic itself, never across an await.
    """

    def __init__(self, rate: float, burst: int):
        self._rate = rate
        self._burst = burst
        self._tokens = float(burst)
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    async def acquire_async(self, max_wait: float) -> bool:
        deadline = time.monotonic() + max_wait
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated
                if elapsed > 0:
                    self._tokens = min(
                        self._burst, self._tokens + elapsed * self._rate
                    )
                    self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return True
                wait = (1.0 - self._tokens) / self._rate
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(wait, remaining))


_login_bucket = _LoginTokenBucket(LOGIN_RATE_PER_SEC, LOGIN_BUCKET_BURST)
_register_bucket = _LoginTokenBucket(REGISTER_RATE_PER_SEC, REGISTER_BUCKET_BURST)


async def _acquire_login_slot_async() -> bool:
    """Async login gate (FastAPI dependency).

    Awaits a token from the login bucket on the event loop. FastAPI
    resolves async dependencies BEFORE dispatching a plain-def endpoint
    to the threadpool, so the (up to LOGIN_MAX_WAIT_SEC) wait holds no
    threadpool thread. Returns False when the queue stayed full (fail
    fast); the endpoint then returns the "Server is busy" JSON.
    """
    return await _login_bucket.acquire_async(LOGIN_MAX_WAIT_SEC)


async def _acquire_register_slot_async() -> bool:
    """Async register gate (FastAPI dependency).

    Same shape as _acquire_login_slot_async, but draws from the separate
    register bucket. Register must not compete with login for tokens: a
    cold burst of new accounts costs 3 HTTP calls per bot, and each
    register does the heaviest single lock hold (init_player), so its
    budget is independent and conservative (20/s, 10 s max wait).
    """
    return await _register_bucket.acquire_async(REGISTER_MAX_WAIT_SEC)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    # Quick Win (Fase 1 item 7, 2026-11-28): the per-request logger.debug
    # ("<< GET / ... (x ms)") used to live here. It logged every HTTP
    # request at DEBUG to the console, and the prompt_toolkit console
    # redraws on every log record (1 redraw per request; ~300 lines per
    # burst-100). The middleware is kept as a pass-through so request
    # forwarding is unchanged; re-add the logger.debug call here to
    # re-enable per-request logging.
    response = await call_next(request)
    return response


@app.get("/", response_class=PlainTextResponse)
async def hello_world(request: Request):
    # Subdomain admin.* (di belakang forward/TLS panel VPS) -> panel admin.
    host = (request.headers.get("x-forwarded-host")
            or request.headers.get("host") or "")
    if host.split(":")[0].lower().startswith("admin."):
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/admin", status_code=302)
    return "hello, World"


def _dispatch_log(msg):
    try:
        import time as _t
        with open("/home/nyanpo/dispatch.log", "a") as _f:
            _f.write(f"{_t.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


@app.post("/dispatch/client_hot_update")
async def route_client_hot_update(request: Request):
    _dispatch_log(f"client_hot_update from {request.client.host if request.client else '?'}")
    return JSONResponse(DispatchHandler.hot_update(await request_params(request)))


@app.get("/Resources/{version:path}/{filename:path}")
async def get_image(version: str, filename: str, request: Request):
    target = os.path.abspath(os.path.join(ASSETS_DIR, version, filename))
    if (
        not target.startswith(os.path.abspath(ASSETS_DIR) + os.sep)
        and os.path.abspath(ASSETS_DIR) != target
    ):
        # 不是子路径，拒绝
        raise HTTPException(status_code=400, detail="Illegal path")
    # 检查文件是否存在
    if not os.path.exists(target) or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=target, filename=os.path.basename(target))


_HEAD_ICON_DIR = Path.home() / "item-icons"
_head_ids_cache: set[int] | None = None


def _head_ids() -> set[int]:
    """head_i_d sah dari Head.json — whitelist endpoint avatar publik."""
    global _head_ids_cache
    if _head_ids_cache is None:
        try:
            import json as _json
            data = _json.loads(
                Path("resources/data/Head.json").read_text(encoding="utf-8"))
            _head_ids_cache = {int(h["head_i_d"])
                               for h in data["head"]["datas"]
                               if h.get("head_i_d")}
        except Exception:
            _head_ids_cache = set()
    return _head_ids_cache


@app.get("/chatbridge/avatar/{head_id:int}.webp")
async def chatbridge_avatar(head_id: int):
    """Potret head karakter untuk avatar_url webhook Discord.

    Publik tanpa login (Discord yang mengambil gambarnya), tapi hanya
    head id sah dari Head.json yang dilayani.
    """
    if head_id not in _head_ids():
        raise HTTPException(status_code=404, detail="File not found")
    target = _HEAD_ICON_DIR / f"{head_id}.webp"
    if not target.is_file():
        # 6 dari 207 head tidak punya ikon di katalog: pakai potret
        # bawaan daripada avatar webhook kosong.
        target = _HEAD_ICON_DIR / "41101.webp"
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        path=str(target), media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"})


@app.post("/dispatch/region_info")
async def route_region_info(request: Request):
    _dispatch_log(f"region_info from {request.client.host if request.client else '?'}")
    return JSONResponse(DispatchHandler.region_info(await request_params(request)))


@app.post("/dispatch/get_notice_url_list")
async def get_notice_url_list():
    return JSONResponse({"data": []})


@app.post("/dispatch/get_notice_list")
async def get_notice_list():
    t = millis()
    return JSONResponse({"data": [], "serverTime": t})


@app.get("/config")
async def get_config():
    t = millis()
    return JSONResponse(
        {
            "code": 0,
            "data": {
                "server_timestamp": t,
                "sync_batch_size": 100,
                "sync_interval": 90,
            },
            "msg": "",
        }
    )


@app.get("/onlineHeartbeat")
async def online_heartbeat():
    return JSONResponse(
        {"status": True, "data": {"needLogout": 0, "needLogoutTip": 0}, "message": ""}
    )


@app.post("/openCenter/setGameRoleInfo")
async def set_game_role_info():
    return JSONResponse({"code": 0})


@app.post("/sync")
async def sync_endpoint():
    return JSONResponse({"status": True, "data": None, "message": "role up success"})


@app.post("/dispatch/get_login_url_list")
async def dispatch_get_login_url_list(request: Request):
    _dispatch_log(f"get_login_url_list from {request.client.host if request.client else '?'}")
    return JSONResponse({})


@app.get("/open/oauth")
async def open_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.get("/openapi/oauth")
async def open_oauth():
    return OAuthHandler.oauth_page(WEBSTATIC_DIR)


@app.post("/api/login")
def api_login(login: LoginRequest, slot_ok: bool = Depends(_acquire_login_slot_async)):
    # Plain `def` on purpose (Fase 1): FastAPI runs plain-def endpoints in its
    # threadpool, so the synchronous db.* calls below no longer block the
    # single asyncio event loop (which also serves /onlineHeartbeat,
    # /Resources/* and /open/oauth). The DB work still serializes on lock_db,
    # so this fixes responsiveness during a login burst, not the throughput
    # ceiling - that needs the pacing below plus the DB work in Fase 2.
    # Login only: never creates an account. A typo'd username must not
    # silently register a new account; use POST /api/register for that.
    # The login gate already ran as an async dependency (slot_ok) before
    # this function was dispatched to the threadpool, so a waiting request
    # never held a threadpool thread; here we only read the result.
    if not slot_ok:
        return JSONResponse(
            {"success": False, "msg": "Server is busy. Please try again."},
            status_code=200,
        )
    user = db.verify_sdk_user(login.username, login.password)
    if not user:
        if not db.sdk_user_exists(login.username):
            return JSONResponse(
                {"success": False, "msg": "Username not found."}, status_code=200
            )
        return JSONResponse(
            {"success": False, "msg": "Incorrect password."}, status_code=200
        )

    uid = str(user["id"])
    username = user["username"]
    user_token = user["user_token"]

    # The Steam patch rejects unnamed characters; use the account name at creation.
    player_id = db.get_player_id(user["id"])
    # Admin panel ban gate (Fase 3 P2): a banned account cannot log in via
    # the launcher/oauth path. Lazy import + broad guard: a panel failure
    # must never break login, so on error the check is skipped (fail-open)
    # and the failure is logged.
    try:
        from http_server import admin_panel as _admin_panel

        if _admin_panel.is_banned(player_id):
            return JSONResponse(
                {"success": False, "msg": "Account is banned."}, status_code=200
            )
    except Exception:
        logger.exception("admin ban check failed; allowing login")
    if not db.get_players_info(player_id, "player_name")[0]:
        if not username or len(username.encode("utf-8")) > 48:
            return JSONResponse(
                {"success": False, "msg": "Username must be between 1 and 48 bytes."}
            )
        if db.get_player_name_exists(username):
            return JSONResponse(
                {"success": False, "msg": "Username is already used as a player name."}
            )
        db.set_players_info(player_id, "player_name", username)
        if not Config.SKIP_QUESTS:
            db.set_kv(player_id, "profile", "tutorial_pending", 1)

    success_url = "/loginSuccess.html?" + urlencode(
        {
            "uid": uid,
            "username": username,
            "userToken": user_token,
            "authToken": user_token,
            "timeleft": -1,
        }
    )

    return JSONResponse({"success": True, "successUrl": success_url})


@app.post("/api/register")
def api_register(login: LoginRequest, slot_ok: bool = Depends(_acquire_register_slot_async)):
    """Create a new account. This is the only endpoint that creates users;
    POST /api/login never does."""
    # Plain `def` (same reason as api_login): the db.* calls below are
    # synchronous, and register does the heaviest single lock hold in the
    # system (init_player's 11,882-row executemany), so it must not run on
    # the event loop. Gated by the separate register token bucket via the
    # async dependency (slot_ok) - note the gate runs BEFORE this endpoint's
    # cheap input validation below, so a malformed request consumes a token
    # before being rejected; accepted as rare and cheap (see the pacing
    # header comment). The validation itself still runs before any DB work,
    # and the slot_ok check below runs before the first DB call.
    username = login.username
    if not username or len(username.encode("utf-8")) > 48:
        return JSONResponse(
            {"success": False, "msg": "Username must be between 1 and 48 bytes."},
            status_code=200,
        )
    if not login.password:
        return JSONResponse(
            {"success": False, "msg": "Password must not be empty."}, status_code=200
        )
    if not slot_ok:
        return JSONResponse(
            {"success": False, "msg": "Server is busy. Please try again."},
            status_code=200,
        )
    if db.sdk_user_exists(username):
        return JSONResponse(
            {"success": False, "msg": "Username is already taken."}, status_code=200
        )
    try:
        user = db.get_sdk_user_info(username, login.password)
    except Exception:
        # Lost a race with another registration of the same username
        # (users.username is UNIQUE); report it as taken.
        return JSONResponse(
            {"success": False, "msg": "Username is already taken."}, status_code=200
        )
    if not user:
        return JSONResponse(
            {"success": False, "msg": "Registration failed."}, status_code=200
        )
    return JSONResponse({"success": True, "msg": "Account created."}, status_code=200)


@app.get("/loginSuccess.html")
async def login_success():
    return Response(content="", status_code=200)


def start():
    logger.info(f"HTTP server started at http://{Config.HTTP_HOST}:{Config.HTTP_PORT}")
    # Admin panel (Fase 3 P2): a separate FastAPI app on 127.0.0.1:21110,
    # NOT mounted on the public 0.0.0.0:21000 app. A failure here must never
    # take down the main HTTP server, so the import + thread start are
    # guarded; the panel itself also refuses any non-loopback bind.
    try:
        from http_server import admin_panel

        threading.Thread(
            target=admin_panel.start, daemon=True, name="admin-panel"
        ).start()
    except Exception:
        logger.exception("admin panel failed to start; main HTTP server continues")
    uvicorn.run(
        "http_server.server:app",
        host=Config.HTTP_HOST,
        port=Config.HTTP_PORT,
        log_level="warning",
    )


class LinkPhoneRequest(BaseModel):
    username: str
    password: str
    phone: str
    new_password: str = ""


@app.get("/link")
def link_page():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(r"""<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Kaleido - Hubungkan Akun PC ke HP</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&display=swap');
:root{--page:#f6f4ee;--panel:#ffffff;--ink:#0b0b0f;--muted:#4a4a52;
--lilac:#c4b5fd;--mint:#86efac;--coral:#fda4af;--butter:#fde68a;--sky:#93c5fd;
--edge:#000;--bw:3px;--r:14px}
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
body{margin:0;background:var(--page);color:var(--ink);min-height:100vh;
font-family:'Space Grotesk','Sora',ui-sans-serif,system-ui,sans-serif;padding:18px 14px 32px}
.wrap{max-width:980px;margin:0 auto}
header{background:var(--sky);border:var(--bw) solid var(--edge);border-radius:var(--r);
box-shadow:5px 5px 0 #000;padding:18px 20px;display:flex;gap:14px;align-items:center}
header .badge{flex:none;width:52px;height:52px;background:var(--lilac);border:var(--bw) solid var(--edge);
border-radius:12px;display:grid;place-items:center;box-shadow:3px 3px 0 #000}
h1{margin:0;font-size:clamp(22px,5vw,32px);line-height:1.1}
.sub{margin:4px 0 0;color:#22222a;font-size:15px}
.grid{display:grid;grid-template-columns:5fr 7fr;gap:18px;margin-top:18px;align-items:start}
.card{background:var(--panel);border:var(--bw) solid var(--edge);border-radius:var(--r);
box-shadow:5px 5px 0 #000;overflow:hidden}
.strip{height:14px;border-bottom:var(--bw) solid var(--edge)}
.strip.lilac{background:var(--lilac)}.strip.mint{background:var(--mint)}
.body{padding:18px 20px 20px}
h2{margin:0 0 6px;font-size:20px;display:flex;align-items:center;gap:9px}
.lead{margin:0 0 14px;color:var(--muted);font-size:15px;line-height:1.45}
.step{display:flex;gap:12px;padding:12px;border:2px solid var(--edge);border-radius:12px;margin-top:10px;background:var(--page)}
.step .num{flex:none;width:34px;height:34px;border:2px solid var(--edge);border-radius:10px;
display:grid;place-items:center;font-weight:700;box-shadow:2px 2px 0 #000}
.step:nth-child(odd) .num{background:var(--butter)}.step:nth-child(even) .num{background:var(--mint)}
.step b{display:block}.step span{color:var(--muted);font-size:14px;line-height:1.4}
.note{margin-top:14px;background:var(--butter);border:2px solid var(--edge);border-radius:12px;
padding:11px 13px;font-size:14px;line-height:1.45;display:flex;gap:9px}
label{display:block;margin:16px 0 6px;font-weight:700;font-size:15px}
.hint{margin:5px 0 0;color:var(--muted);font-size:13px;line-height:1.4}
.field{position:relative}
input{width:100%;min-height:52px;padding:12px 14px;font:inherit;font-size:16px;color:var(--ink);
background:#fff;border:var(--bw) solid var(--edge);border-radius:12px;outline:none}
input:focus{box-shadow:3px 3px 0 #000;background:#fffdf4}
.field input{padding-right:58px}
.eye{position:absolute;right:6px;top:50%;transform:translateY(-50%);width:44px;height:44px;
display:grid;place-items:center;background:var(--lilac);border:2px solid var(--edge);
border-radius:8px;box-shadow:2px 2px 0 #000;cursor:pointer;color:var(--ink);padding:0}
.eye:active{transform:translateY(-50%) translate(1px,1px)}
button.go{margin-top:22px;width:100%;min-height:56px;padding:13px;border:var(--bw) solid var(--edge);
border-radius:12px;background:var(--mint);color:var(--ink);font:inherit;font-size:17px;font-weight:700;
cursor:pointer;box-shadow:4px 4px 0 #000;display:flex;align-items:center;justify-content:center;gap:9px;
transition:translate .12s ease,box-shadow .12s ease}
button.go:hover:not(:disabled){translate:2px 2px;box-shadow:2px 2px 0 #000}
button.go:active:not(:disabled){translate:3px 3px;box-shadow:1px 1px 0 #000}
button.go:disabled{opacity:.55;cursor:wait}
#msg{display:none;margin-top:16px;border:var(--bw) solid var(--edge);border-radius:12px;
padding:13px 15px;font-size:15px;line-height:1.5;gap:10px;align-items:flex-start}
#msg.ok{display:flex;background:var(--mint)}
#msg.err{display:flex;background:var(--coral)}
#msg.info{display:flex;background:var(--sky)}
svg{flex:none}
svg{flex:none}
h2 svg{padding:5px;box-sizing:content-box;background:var(--lilac);border:2px solid var(--edge);
 border-radius:8px;box-shadow:2px 2px 0 #000}
.grid .card:last-child h2 svg{background:var(--mint)}
.note svg{padding:4px;box-sizing:content-box;background:var(--sky);border:2px solid var(--edge);
 border-radius:8px;box-shadow:2px 2px 0 #000}
button.go svg{padding:4px;box-sizing:content-box;background:var(--butter);border:2px solid var(--edge);
 border-radius:8px;box-shadow:2px 2px 0 #000}
#msg svg{padding:4px;box-sizing:content-box;background:var(--panel);border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 #000}
footer{text-align:center;color:var(--muted);font-size:13px;margin-top:18px}
@media(max-width:720px){.grid{grid-template-columns:1fr}header{padding:16px}
.body{padding:16px}.wrap{max-width:100%}}
</style></head><body>
<div class="wrap">
<header>
<div class="badge"><svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg></div>
<div><h1>Hubungkan Akun PC ke HP</h1>
<p class="sub">Main karakter PC yang sama di HP, tanpa daftar ulang di game.</p></div>
</header>
<div class="grid">
<section class="card"><div class="strip lilac"></div><div class="body">
<h2><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/></svg>Cara kerjanya</h2>
<p class="lead">Akun HP di sini hanya kunci login. Karakter, item, dan progres tetap milik akun PC kamu.</p>
<div class="step"><div class="num">1</div><div><b>Masukkan akun PC</b><span>Username dan password yang biasa kamu pakai main di PC.</span></div></div>
<div class="step"><div class="num">2</div><div><b>Tentukan akun HP</b><span>Pilih nama akun dan password bebas. Kalau belum ada, akunnya dibuatkan sekalian.</span></div></div>
<div class="step"><div class="num">3</div><div><b>Login di game HP</b><span>Masuk pakai nama akun HP + password tadi. Kamu langsung jadi karakter PC-mu.</span></div></div>
<div class="note"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>
<span>PC dan HP tidak bisa online bersamaan dengan karakter yang sama. Salah satu akan keluar otomatis.</span></div>
</div></section>
<section class="card"><div class="strip mint"></div><div class="body">
<h2><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8"/><path d="M12 17v4"/></svg>Akun PC kamu</h2>
<label for="u">Username akun PC</label>
<input id="u" autocomplete="username" placeholder="Contoh: nyanpo">
<label for="p">Password akun PC</label>
<div class="field"><input id="p" type="password" autocomplete="current-password" placeholder="Password PC kamu">
<button type="button" class="eye" data-eye="p" aria-label="Lihat password"></button></div>
<p class="hint">Dipakai hanya untuk memastikan ini benar akunmu.</p>
<label for="ph">Nama akun HP</label>
<input id="ph" autocomplete="off" placeholder="Contoh: kaleido123">
<p class="hint">Nama bebas untuk login di game HP. Anggap seperti username baru.</p>
<label for="np">Password akun HP</label>
<div class="field"><input id="np" type="password" autocomplete="new-password" placeholder="Buat password untuk login HP">
<button type="button" class="eye" data-eye="np" aria-label="Lihat password"></button></div>
<p class="hint">Wajib diisi kalau akun HP belum ada. Kalau akun HP sudah pernah dibuat, mengisi ini akan mengganti password-nya.</p>
<button class="go" id="goBtn" onclick="go()">
<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="7" y="2" width="10" height="20" rx="2"/><path d="M12 18h.01"/></svg>
<span>Hubungkan Akun</span></button>
<div id="msg" role="status"></div>
</div></section>
</div>
<footer>Kaleido - satu karakter untuk PC dan HP</footer>
</div>
<script>
const EYE='<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.06 12.35a1 1 0 0 1 0-.7 10.75 10.75 0 0 1 19.88 0 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-19.88 0"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_OFF='<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.73 5.08a10.43 10.43 0 0 1 11.21 6.57 1 1 0 0 1 0 .7 10.75 10.75 0 0 1-4.14 4.05"/><path d="M6.61 6.61A13.53 13.53 0 0 0 2.06 11.65a1 1 0 0 0 0 .7 10.75 10.75 0 0 0 10.47 6.57 10.34 10.34 0 0 0 3.74-.69"/><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="m2 2 20 20"/></svg>';
document.querySelectorAll('[data-eye]').forEach(function(b){
  b.innerHTML=EYE;
  b.addEventListener('click',function(){
    const inp=document.getElementById(b.dataset.eye);
    const show=inp.type==='password';
    inp.type=show?'text':'password';
    b.innerHTML=show?EYE_OFF:EYE;
    b.setAttribute('aria-label',show?'Sembunyikan password':'Lihat password');
    inp.focus();
  });
});
function showMsg(kind,text){
  const msg=document.getElementById('msg');
  const icon=kind==='ok'
    ?'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>'
    :'<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M12 8v4"/><path d="M12 16h.01"/></svg>';
  msg.className=kind;msg.innerHTML=icon+'<span></span>';
  msg.querySelector('span').textContent=text;
}
async function go(){
  const btn=document.getElementById('goBtn');
  if(!u.value.trim()||!p.value||!ph.value.trim()){
    showMsg('err','Masih ada yang kosong. Isi username PC, password PC, dan nama akun HP dulu ya.');
    return;
  }
  btn.disabled=true;btn.querySelector('span').textContent='Menghubungkan...';
  showMsg('info','Sebentar ya, lagi menghubungkan akunmu...');
  try{
    const r=await fetch('/api/link-phone',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({username:u.value.trim(),password:p.value,phone:ph.value.trim(),new_password:np.value})});
    const d=await r.json();
    if(d.success){
      showMsg('ok',(d.msg||'Berhasil terhubung.')+' Simpan nama akun HP dan password-nya baik-baik ya.');
    }else{
      showMsg('err',(d.msg||'Gagal menghubungkan akun.')+' Periksa lagi isiannya, lalu coba sekali lagi.');
    }
  }catch(e){
    showMsg('err','Tidak bisa menghubungi server. Periksa koneksi internetmu, lalu coba lagi.');
  }finally{
    btn.disabled=false;btn.querySelector('span').textContent='Hubungkan Akun';
  }
}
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
</body></html>""")


@app.post("/api/link-phone")
def api_link_phone(req: LinkPhoneRequest):
    """Hubungkan login HP (nomor telepon di mock QG) ke akun PC.

    Verifikasi username+password PC, cari uid mock dari nomor HP
    (akun phone_<nomor> di mock accounts.json), lalu tulis mapping
    sdk_uid -> player_id ke resources/android_uid_map.json (dibaca
    ulang tiap login game, tanpa restart).
    """
    import json as _json
    user = db.verify_sdk_user(req.username, req.password)
    if not user:
        return JSONResponse({"success": False, "msg": "Username atau password PC salah."})
    player_id = db.get_player_id(user["id"])
    phone = (req.phone or "").strip()
    if not phone:
        return JSONResponse({"success": False, "msg": "Nomor HP kosong."})
    try:
        with open("/home/nyanpo/mock-qg/data/accounts.json") as f:
            accounts = _json.load(f).get("accounts", {})
    except Exception:
        accounts = {}
    uid = None
    for acc in accounts.values() if isinstance(accounts, dict) else accounts:
        if acc.get("username") in (f"phone_{phone}", phone):
            uid = str(acc.get("uid"))
            break
    if not uid:
        if not req.new_password:
            return JSONResponse({"success": False, "msg": "Akun HP itu belum ada. Isi password akun HP untuk membuatnya sekalian."})
        import hashlib as _hl, secrets as _sec, time as _time
        _acc_path = "/home/nyanpo/mock-qg/data/accounts.json"
        with open(_acc_path) as f:
            _data = _json.load(f)
        uid = str(_data["next_uid"])
        _data["next_uid"] += 1
        _data["accounts"][uid] = {
            "uid": uid, "username": phone, "is_guest": 0,
            "password_md5": _hl.md5(req.new_password.encode()).hexdigest(),
            "authToken": _sec.token_hex(16), "token": _sec.token_hex(16),
            "user_token": "", "channelToken": "",
            "created_at": int(_time.time()),
        }
        with open(_acc_path, "w") as f:
            _json.dump(_data, f)
        logger.info("link-phone buat akun mobile uid=%s", uid)
    map_path = "resources/android_uid_map.json"
    try:
        with open(map_path) as f:
            uid_map = _json.load(f)
    except Exception:
        uid_map = {}
    for k, v in list(uid_map.items()):
        if v == player_id and k != uid:
            del uid_map[k]
    if req.new_password:
        import hashlib as _hl
        _acc_path = "/home/nyanpo/mock-qg/data/accounts.json"
        try:
            with open(_acc_path) as f:
                _data = _json.load(f)
            _acc = _data.get("accounts", {}).get(uid)
            if _acc is not None:
                _acc["password_md5"] = _hl.md5(req.new_password.encode()).hexdigest()
                with open(_acc_path, "w") as f:
                    _json.dump(_data, f)
        except Exception:
            logger.exception("link-phone set mobile password failed")
    uid_map[uid] = player_id
    with open(map_path, "w") as f:
        _json.dump(uid_map, f)
    logger.info("link-phone uid=%s -> player=%s", uid, player_id)
    return JSONResponse({"success": True, "msg": "Berhasil! Sekarang di game HP login pakai nama akun HP + password yang barusan kamu tentukan — kamu akan masuk sebagai karakter PC-mu."})


# Panel admin web publik (/admin, password + session + CSRF).
# Port lokal sama dengan app utama: 21000 (publik :30035; subdomain
# admin.nyanpo.my.id di-forward ke port ini, TLS di panel VPS).
try:
    from http_server import admin_web as _admin_web
    _admin_web.register(app)
except Exception:
    logger.exception("admin web gagal didaftarkan; server utama lanjut")

# Halaman status publik ala Uptime Kuma (/status + /status/api).
try:
    from http_server import status_page as _status_page
    _status_page.register(app)
except Exception:
    logger.exception("status page gagal didaftarkan; server utama lanjut")
