#!/usr/bin/env python3
"""Mode B: end-to-end TCP load test.

Dependency: start a server instance using an isolated DB copy first.
Usage:
  venv/bin/python tools/load_test.py --players 150 --server-pid <pid>
"""

import argparse
import json
import os
import socket
import statistics
import struct
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from proto.net_pb2 import (
    PacketHead,
    PlayerLoginReq,
    PlayerMainDataReq,
    PlayerPingReq,
    VerifyLoginTokenReq,
)
from network.msg_id import MsgId

# Target default (server live). Override dengan --host/--port/--api-url.
HOST = "127.0.0.1"
PORT = 11033
API_URL = f"http://{HOST}:21000/api/login"
REGISTER_URL = f"http://{HOST}:21000/api/register"

# ── retry "Server is busy" (token bucket) ──────────────────────────────
# Gate login/register menunggu sampai 10 dtk lalu fail-fast {"success": false,
# "msg": "Server is busy. Please try again."} (HTTP 200). Harness me-retry
# "busy" supaya pengukuran mencerminkan launch day (user sungguhan akan
# klik lagi) — tanpa retry, satu "busy" di salah satu dari 3 panggilan
# (login→register→login) = bot gagal.
HTTP_TIMEOUT = 12  # > 10 dtk max-wait gate, supaya fail-fast "busy" diterima
BUSY_MAX_RETRIES = 3  # total 4 percobaan per panggilan HTTP
BUSY_BACKOFFS = (1.0, 2.0, 4.0)  # detik tunggu sebelum retry ke-1/2/3
BUSY_MARKER = "busy"


def _is_busy(msg):
    """True kalau pesan server adalah fail-fast "Server is busy"."""
    return BUSY_MARKER in str(msg).lower()


# ── minimal protocol helpers (sengaja tidak pakai requests/snappy) ──


def recvall(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return buf
        buf += chunk
    return buf


def send_packet(sock, msg_id, req):
    body = req.SerializeToString()
    head = PacketHead()
    head.msg_id = msg_id
    head.flag = 0
    head.body_len = len(body)
    head.seq_id = 0
    head_data = head.SerializeToString()
    sock.sendall(struct.pack(">H", len(head_data)) + head_data + body)


def recv_packet(sock, timeout=5):
    sock.settimeout(timeout)
    try:
        head_len_bytes = recvall(sock, 2)
        if len(head_len_bytes) < 2:
            return None
        head_len = struct.unpack(">H", head_len_bytes)[0]
        head_bytes = recvall(sock, head_len)
        if len(head_bytes) < head_len:
            return None
        head = PacketHead()
        head.ParseFromString(head_bytes)
        body = recvall(sock, head.body_len)
        if len(body) < head.body_len:
            return None
        if head.flag == 1:
            from cramjam import snappy

            body = snappy.decompress_raw(body)
        return head.msg_id, body
    except (socket.timeout, OSError):
        return None


def recv_until(sock, want_mid, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        pkt = recv_packet(sock, max(0.05, deadline - time.time()))
        if pkt is None:
            return None
        if pkt[0] == want_mid:
            return pkt
    return None


def drain(sock, timeout=0.2):
    while recv_packet(sock, timeout) is not None:
        pass


def _login_once(username, password="1"):
    """Satu urutan POST /api/login dengan retry "Server is busy".

    Return (creds, msg, retries): creds = (uid, token) atau None; msg = pesan
    server kalau gagal; retries = jumlah retry "busy" yang dilakukan (0 kalau
    percobaan pertama langsung berhasil atau gagal karena alasan lain).
    """
    retries = 0
    for attempt in range(BUSY_MAX_RETRIES + 1):
        payload = json.dumps({"username": username, "password": password}).encode()
        req = urllib.request.Request(
            API_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception:
            return None, "http error", retries
        success_url = data.get("successUrl", "")
        if not success_url:
            msg = str(data.get("msg", ""))
            if _is_busy(msg) and attempt < BUSY_MAX_RETRIES:
                time.sleep(BUSY_BACKOFFS[attempt])
                retries += 1
                continue
            return None, msg, retries
        qs = parse_qs(urlparse(success_url).query)
        uid = qs.get("uid", [None])[0]
        token = qs.get("userToken", [None])[0]
        if uid and token:
            return (uid, token), "", retries
        return None, "bad successUrl", retries


def http_register(username, password="1"):
    """POST /api/register dengan retry "Server is busy".

    Return (ok, retries): True kalau akun dibuat atau sudah ada; retries =
    jumlah retry "busy" yang dilakukan.
    """
    retries = 0
    for attempt in range(BUSY_MAX_RETRIES + 1):
        payload = json.dumps({"username": username, "password": password}).encode()
        req = urllib.request.Request(
            REGISTER_URL, data=payload, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception:
            return False, retries
        if data.get("success"):
            return True, retries
        msg = str(data.get("msg", ""))
        if _is_busy(msg) and attempt < BUSY_MAX_RETRIES:
            time.sleep(BUSY_BACKOFFS[attempt])
            retries += 1
            continue
        return "already taken" in msg.lower(), retries


def http_login(username, password="1"):
    """Login; kalau akun belum ada, buat dulu via /api/register lalu login ulang.

    Server baru (27 Nov) memisah login dan register: /api/login tidak lagi
    membuat akun otomatis. Harness ini menyesuaikan supaya pre-create dan
    burst dingin tetap jalan.

    Tiap panggilan HTTP me-retry "Server is busy" dengan backoff (maks 3x:
    1 dtk, 2 dtk, 4 dtk) supaya pengukuran mencerminkan launch day (user
    sungguhan akan klik lagi).

    Return (creds, stats): creds None kalau gagal; stats = {"retries":
    <total retry busy di seluruh urutan>, "first_attempt_ok": <bool>}.
    first_attempt_ok True kalau login berhasil tanpa satu pun retry busy —
    alur normal, atau login→register→login untuk akun baru, lolos di pass
    pertama.
    """
    retries = 0
    creds, msg, n = _login_once(username, password)
    retries += n
    if creds:
        return creds, {"retries": retries, "first_attempt_ok": retries == 0}
    if "not found" in msg.lower():
        registered, n = http_register(username, password)
        retries += n
        if registered:
            creds, _msg, n = _login_once(username, password)
            retries += n
            if creds:
                return creds, {"retries": retries, "first_attempt_ok": retries == 0}
    return None, {"retries": retries, "first_attempt_ok": False}


def make_socket():
    sock = socket.socket()
    sock.settimeout(10)
    sock.connect((HOST, PORT))
    return sock


class Results:
    def __init__(self):
        self.lock = threading.Lock()
        self.login_ms = []
        self.login_steps = {
            "http": [],
            "verify": [],
            "player": [],
            "maindata": [],
        }
        self.login_ok = 0
        self.login_fail = []
        self.rtt_ms = []
        self.timeouts = 0
        self.disconnects = 0
        self.sockets = []
        # Hasil mentah per-bot (untuk --results-json / mode sharded).
        self.records = []
        self.ping_samples = []

    def add_login(self, ok, elapsed_ms, error=""):
        with self.lock:
            if ok:
                self.login_ok += 1
                self.login_ms.append(elapsed_ms)
            else:
                self.login_fail.append(error)

    def add_login_record(
        self, idx, ok, elapsed_ms, error, steps, retries=0, first_attempt_ok=False
    ):
        """Satu baris hasil mentah per-bot (untuk --results-json).

        retries = jumlah retry "Server is busy" pada urutan HTTP bot ini;
        first_attempt_ok = login berhasil tanpa satu pun retry busy.
        """
        with self.lock:
            self.records.append(
                {
                    "idx": idx,
                    "ok": ok,
                    "login_ms": round(elapsed_ms, 3) if ok else None,
                    "error": error,
                    "steps": {
                        name: round(value, 3) for name, value in steps.items()
                    },
                    "retries": retries,
                    "first_attempt_ok": first_attempt_ok,
                }
            )

    def add_steps(self, steps):
        with self.lock:
            for name, value in steps.items():
                self.login_steps[name].append(value)

    def add_rtt(self, rtt, idx=None):
        with self.lock:
            self.rtt_ms.append(rtt)
            if idx is not None:
                self.ping_samples.append({"idx": idx, "rtt_ms": round(rtt, 3)})

    def add_timeout(self):
        with self.lock:
            self.timeouts += 1

    def add_disconnect(self):
        with self.lock:
            self.disconnects += 1

    def add_socket(self, sock):
        with self.lock:
            self.sockets.append(sock)


class ServerMonitor(threading.Thread):
    def __init__(self, pid, stop_event):
        super().__init__(daemon=True)
        self.pid = pid
        self.stop_event = stop_event
        self.max_rss_mb = 0.0
        self.max_threads = 0
        self.cpu_samples = []
        self._last = None

    @staticmethod
    def _ticks(pid):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="ascii") as f:
                parts = f.read().rsplit(") ", 1)[1].split()
            return int(parts[11]) + int(parts[12])
        except (OSError, IndexError, ValueError):
            return None

    def run(self):
        clk = os.sysconf("SC_CLK_TCK")
        while not self.stop_event.is_set():
            try:
                with open(f"/proc/{self.pid}/status", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            self.max_rss_mb = max(
                                self.max_rss_mb, int(line.split()[1]) / 1024.0
                            )
                        elif line.startswith("Threads:"):
                            self.max_threads = max(
                                self.max_threads, int(line.split()[1])
                            )
                now = self._ticks(self.pid)
                stamp = time.monotonic()
                if self._last is not None and now is not None:
                    prev_ticks, prev_stamp = self._last
                    elapsed = stamp - prev_stamp
                    if elapsed > 0:
                        self.cpu_samples.append(
                            (now - prev_ticks) / clk / elapsed * 100.0
                        )
                if now is not None:
                    self._last = (now, stamp)
            except OSError:
                break
            self.stop_event.wait(1.0)


def percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * pct))], 3)


def _retry_summary(records):
    """Ringkasan retry "Server is busy" dari baris per-bot (kunci aditif).

    first_attempt_ok = bot yang login sukses tanpa satu pun retry busy.
    needed_retry = bot yang butuh >= 1 retry busy (sukses maupun gagal).
    retried_ok = bot yang sukses BERKAT retry (ok dan retries > 0).
    total_retries = jumlah retry busy di semua bot.
    File --results-json lama (tanpa field retries) dihitung sebagai 0 retry.
    """
    return {
        "first_attempt_ok": sum(
            1 for r in records if r.get("ok") and r.get("first_attempt_ok")
        ),
        "needed_retry": sum(1 for r in records if r.get("retries", 0) > 0),
        "retried_ok": sum(
            1 for r in records if r.get("ok") and r.get("retries", 0) > 0
        ),
        "total_retries": sum(r.get("retries", 0) for r in records),
    }


def login_one(idx, run_id):
    steps = {}
    username = f"load_{run_id}_{idx}"

    mark = time.perf_counter()
    creds, http_stats = http_login(username, "1")
    steps["http"] = (time.perf_counter() - mark) * 1000.0
    if not creds:
        return None, "http_login failed", steps, http_stats
    uid, token = creds

    sock = make_socket()

    req = VerifyLoginTokenReq()
    req.sdk_uid = uid
    req.login_token = token
    mark = time.perf_counter()
    send_packet(sock, MsgId.VerifyLoginTokenReq, req)
    if not recv_until(sock, MsgId.VerifyLoginTokenRsp, 8):
        sock.close()
        return None, "verify timeout", steps, http_stats
    steps["verify"] = (time.perf_counter() - mark) * 1000.0

    mark = time.perf_counter()
    send_packet(sock, MsgId.PlayerLoginReq, PlayerLoginReq())
    if not recv_until(sock, MsgId.PlayerLoginRsp, 10):
        sock.close()
        return None, "login timeout", steps, http_stats
    steps["player"] = (time.perf_counter() - mark) * 1000.0

    mark = time.perf_counter()
    send_packet(sock, MsgId.PlayerMainDataReq, PlayerMainDataReq())
    if not recv_until(sock, MsgId.PlayerMainDataRsp, 10):
        sock.close()
        return None, "maindata timeout", steps, http_stats
    steps["maindata"] = (time.perf_counter() - mark) * 1000.0

    drain(sock, 0.2)
    return sock, "", steps, http_stats


def worker(idx, start_at, run_id, stop_event, results, ping_interval):
    delay = start_at - time.time()
    if delay > 0:
        stop_event.wait(delay)
    if stop_event.is_set():
        return

    started = time.perf_counter()
    try:
        sock, error, steps, http_stats = login_one(idx, run_id)
    except Exception as exc:  # noqa: BLE001 - catat semua kegagalan
        results.add_login(False, 0.0, f"exception: {exc}")
        results.add_login_record(idx, False, 0.0, f"exception: {exc}", {})
        return
    if sock is None:
        elapsed = (time.perf_counter() - started) * 1000.0
        results.add_login(False, elapsed, error)
        results.add_steps(steps)
        results.add_login_record(
            idx,
            False,
            elapsed,
            error,
            steps,
            http_stats.get("retries", 0),
            http_stats.get("first_attempt_ok", False),
        )
        return

    elapsed = (time.perf_counter() - started) * 1000.0
    results.add_login(True, elapsed)
    results.add_steps(steps)
    results.add_login_record(
        idx,
        True,
        elapsed,
        "",
        steps,
        http_stats.get("retries", 0),
        http_stats.get("first_attempt_ok", False),
    )
    results.add_socket(sock)

    while not stop_event.is_set():
        sent = time.perf_counter()
        req = PlayerPingReq()
        req.client_time_ms = int(sent * 1000)
        try:
            send_packet(sock, MsgId.PlayerPingReq, req)
            pkt = recv_until(sock, MsgId.PlayerPingRsp, 3)
        except OSError:
            results.add_disconnect()
            break
        if pkt is None:
            results.add_timeout()
        else:
            results.add_rtt((time.perf_counter() - sent) * 1000.0, idx)
        stop_event.wait(ping_interval)


def merge_results(files):
    """Gabung beberapa file --results-json (satu per shard) jadi satu ringkasan.

    Dipakai: python3 tools/load_test.py --merge shard0.json shard1.json
    Mengembalikan dict ringkasan dengan struktur yang sama seperti main()
    (shard_index -1 menandai hasil gabungan; "merged_from" mencatat sumbernya).
    """
    raws = []
    for path in files:
        with open(path, "r", encoding="utf-8") as f:
            raws.append(json.load(f))

    records = []
    ping_samples = []
    timeouts = 0
    disconnects = 0
    phases_by_target = {}
    server_rss = []
    server_threads = []
    server_cpu = []
    run_id = raws[0].get("run_id") if raws else None
    for raw in raws:
        records.extend(raw.get("records", []))
        ping_samples.extend(raw.get("ping_samples", []))
        timeouts += raw.get("timeouts", 0)
        disconnects += raw.get("disconnects", 0)
        for phase in raw.get("phases", []):
            merged_phase = phases_by_target.setdefault(
                phase["target"],
                {"target": phase["target"], "login_ok": 0, "login_fail": 0, "pings": 0},
            )
            merged_phase["login_ok"] += phase.get("login_ok", 0)
            merged_phase["login_fail"] += phase.get("login_fail", 0)
            merged_phase["pings"] += phase.get("pings", 0)
        server = raw.get("server", {}) or {}
        if server.get("max_rss_mb") is not None:
            server_rss.append(server["max_rss_mb"])
        if server.get("max_threads") is not None:
            server_threads.append(server["max_threads"])
        if server.get("avg_cpu_pct") is not None:
            server_cpu.append(server["avg_cpu_pct"])

    login_ms = [
        r["login_ms"]
        for r in records
        if r.get("ok") and r.get("login_ms") is not None
    ]
    steps = {"http": [], "verify": [], "player": [], "maindata": []}
    for r in records:
        for name, value in (r.get("steps") or {}).items():
            if name in steps and value is not None:
                steps[name].append(value)
    rtt_ms = [s["rtt_ms"] for s in ping_samples if s.get("rtt_ms") is not None]
    errors = [r.get("error", "") for r in records if not r.get("ok")][:20]
    retry = _retry_summary(records)

    return {
        "run_id": run_id,
        "shard_index": -1,
        "shard_count": len(raws),
        "merged_from": list(files),
        "phases": [phases_by_target[t] for t in sorted(phases_by_target)],
        "login": {
            "ok": sum(1 for r in records if r.get("ok")),
            "fail": sum(1 for r in records if not r.get("ok")),
            "errors": errors,
            "first_attempt_ok": retry["first_attempt_ok"],
            "needed_retry": retry["needed_retry"],
            "retried_ok": retry["retried_ok"],
            "total_retries": retry["total_retries"],
            "p50_ms": percentile(login_ms, 0.50),
            "p95_ms": percentile(login_ms, 0.95),
            "steps_p50_ms": {
                name: percentile(values, 0.50) for name, values in steps.items()
            },
            "steps_p95_ms": {
                name: percentile(values, 0.95) for name, values in steps.items()
            },
        },
        "ping": {
            "count": len(rtt_ms),
            "p50_ms": percentile(rtt_ms, 0.50),
            "p95_ms": percentile(rtt_ms, 0.95),
            "p99_ms": percentile(rtt_ms, 0.99),
            "timeouts": timeouts,
            "disconnects": disconnects,
        },
        "server": {
            "max_rss_mb": round(max(server_rss), 1) if server_rss else None,
            "max_threads": max(server_threads) if server_threads else None,
            "avg_cpu_pct": round(statistics.mean(server_cpu), 1) if server_cpu else None,
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ramp", default="10,25,50,100,150")
    parser.add_argument("--hold", type=float, default=20.0)
    parser.add_argument("--stagger", type=float, default=0.05)
    parser.add_argument("--login-wait", type=float, default=90.0)
    parser.add_argument("--ping-interval", type=float, default=1.0)
    parser.add_argument("--server-pid", type=int, default=0)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11033)
    parser.add_argument(
        "--api-url",
        default=None,
        help="override penuh URL /api/login (default: http://<host>:<port>/api/login)",
    )
    parser.add_argument("--run-id", default=str(int(time.time())))
    parser.add_argument(
        "--no-precreate",
        action="store_true",
        help="jangan buat akun lebih dulu (mengukur cold registration storm)",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=0,
        help="indeks shard ini (0-based); shard i menangani bot i, i+N, i+2N, ...",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=1,
        help="jumlah shard (default 1 = single-process, perilaku lama)",
    )
    parser.add_argument(
        "--results-json",
        default=None,
        help="tulis hasil mentah per-bot (login + sampel ping) ke file JSON ini",
    )
    parser.add_argument(
        "--merge",
        nargs="+",
        default=None,
        metavar="RESULTS_JSON",
        help="gabung beberapa file --results-json lalu cetak ringkasan gabungan",
    )
    args = parser.parse_args()

    if args.merge:
        merged = merge_results(args.merge)
        print(json.dumps(merged, sort_keys=True, indent=2))
        return
    if args.shard_count < 1:
        parser.error("--shard-count minimal 1")
    if not 0 <= args.shard_index < args.shard_count:
        parser.error("--shard-index harus 0 <= index < --shard-count")

    # Target server (staging/live). http_login/make_socket memakai global ini.
    global HOST, PORT, API_URL, REGISTER_URL
    HOST = args.host
    PORT = args.port
    # HTTP port is independent of the game --port (live: 21000, staging: 21001).
    # Pass --api-url explicitly when the HTTP port is not 21000.
    API_URL = args.api_url or f"http://{HOST}:21000/api/login"
    if "/api/login" in API_URL:
        REGISTER_URL = API_URL.replace("/api/login", "/api/register")
    else:
        REGISTER_URL = f"http://{HOST}:{PORT}/api/register"

    ramp = sorted(int(x) for x in args.ramp.split(",") if x.strip())
    target = max(ramp)

    # HTTP login membuat player baru (~50 ms/player) saat first-time login.
    #Untuk mengukur kapasitas sesi aktif, akun dibuat dulu di luar periode ukur.
    # Shard i hanya membuat akun bot miliknya (idx % shard_count == shard_index).
    mine = list(range(args.shard_index, target, args.shard_count))
    if not args.no_precreate:
        pre_started = time.time()
        for idx in mine:
            creds, _http_stats = http_login(f"load_{args.run_id}_{idx}", "1")
            if not creds:
                print(f"[precreate] gagal pada idx={idx}", flush=True)
                break
        print(
            f"[precreate] {len(mine)} akun siap dalam "
            f"{time.time() - pre_started:.1f}s",
            flush=True,
        )

    stop_event = threading.Event()
    results = Results()
    monitor = ServerMonitor(args.server_pid, stop_event) if args.server_pid else None
    if monitor:
        monitor.start()

    futures = []
    phases = []
    started = 0
    pool = ThreadPoolExecutor(max_workers=max(1, len(mine)))

    try:
        for wanted in ramp:
            now = time.time()
            for j in mine:
                if started <= j < wanted:
                    futures.append(
                        pool.submit(
                            worker,
                            j,
                            now + (j - started) * args.stagger,
                            args.run_id,
                            stop_event,
                            results,
                            args.ping_interval,
                        )
                    )
            started = wanted

            # Tunggu semua worker fase ini selesai login sebelum mulai hold,
            # supaya jumlah sesi aktif benar-benar sesuai target.
            # (Di mode sharded, yang ditunggu hanya bot milik shard ini;
            # stagger memakai indeks global j supaya pola kedatangan antar
            # shard tetap 1 login per interval stagger, seperti single-process.)
            expected = sum(1 for j in mine if j < wanted)
            login_deadline = time.time() + args.login_wait
            while time.time() < login_deadline:
                with results.lock:
                    resolved = results.login_ok + len(results.login_fail)
                if resolved >= expected:
                    break
                stop_event.wait(0.5)

            phase_started = time.time()
            while time.time() - phase_started < args.hold:
                stop_event.wait(min(1.0, args.hold - (time.time() - phase_started)))
            with results.lock:
                phases.append(
                    {
                        "target": wanted,
                        "login_ok": results.login_ok,
                        "login_fail": len(results.login_fail),
                        "pings": len(results.rtt_ms),
                    }
                )
            print(
                f"[phase] target={wanted} login_ok={results.login_ok} "
                f"login_fail={len(results.login_fail)} pings={len(results.rtt_ms)}",
                flush=True,
            )
    finally:
        stop_event.set()
        for fut in futures:
            fut.result(timeout=15)
        pool.shutdown(wait=False, cancel_futures=True)
        with results.lock:
            sockets = list(results.sockets)
        for sock in sockets:
            try:
                sock.close()
            except OSError:
                pass
        if monitor:
            monitor.join(timeout=2)

    retry = _retry_summary(results.records)

    summary = {
        "run_id": args.run_id,
        "shard_index": args.shard_index,
        "shard_count": args.shard_count,
        "phases": phases,
        "login": {
            "ok": results.login_ok,
            "fail": len(results.login_fail),
            "errors": results.login_fail[:20],
            "first_attempt_ok": retry["first_attempt_ok"],
            "needed_retry": retry["needed_retry"],
            "retried_ok": retry["retried_ok"],
            "total_retries": retry["total_retries"],
            "p50_ms": percentile(results.login_ms, 0.50),
            "p95_ms": percentile(results.login_ms, 0.95),
            "steps_p50_ms": {
                name: percentile(values, 0.50)
                for name, values in results.login_steps.items()
            },
            "steps_p95_ms": {
                name: percentile(values, 0.95)
                for name, values in results.login_steps.items()
            },
        },
        "ping": {
            "count": len(results.rtt_ms),
            "p50_ms": percentile(results.rtt_ms, 0.50),
            "p95_ms": percentile(results.rtt_ms, 0.95),
            "p99_ms": percentile(results.rtt_ms, 0.99),
            "timeouts": results.timeouts,
            "disconnects": results.disconnects,
        },
        "server": {
            "max_rss_mb": round(monitor.max_rss_mb, 1) if monitor else None,
            "max_threads": monitor.max_threads if monitor else None,
            "avg_cpu_pct": (
                round(statistics.mean(monitor.cpu_samples), 1)
                if monitor and monitor.cpu_samples
                else None
            ),
        },
    }
    print(json.dumps(summary, sort_keys=True, indent=2))

    if args.results_json:
        raw = {
            "run_id": args.run_id,
            "shard_index": args.shard_index,
            "shard_count": args.shard_count,
            "host": HOST,
            "port": PORT,
            "ramp": ramp,
            "records": results.records,
            "ping_samples": results.ping_samples,
            "timeouts": results.timeouts,
            "disconnects": results.disconnects,
            "phases": phases,
            "server": summary["server"],
        }
        parent = os.path.dirname(os.path.abspath(args.results_json))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.results_json, "w", encoding="utf-8") as f:
            json.dump(raw, f, sort_keys=True, indent=2)
        print(f"[results-json] {args.results_json}", flush=True)


if __name__ == "__main__":
    main()
