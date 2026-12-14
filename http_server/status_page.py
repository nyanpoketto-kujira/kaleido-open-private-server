"""Halaman status publik ala Uptime Kuma untuk of-ps.

Monitor latar (thread daemon, interval 60 dtk) mengecek layanan lokal,
menyimpan riwayat 7 hari ke ~/.local/share/kaleido-status/history.json
(di luar repo), dan melayani GET /status (HTML publik) + /status/api
(JSON publik). Hanya status layanan — tanpa data pemain/admin.
"""
import json
import logging
import os
import socket
import threading
import time
import urllib.request

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

logger = logging.getLogger(__name__)

INTERVAL_SEC = 60
TIMEOUT_SEC = 3
RETENTION_SEC = 7 * 24 * 3600
HISTORY_PATH = os.path.expanduser("~/.local/share/kaleido-status/history.json")

# (id, nama ramah, keterangan, jenis, target, aksen)
SERVICES = [
    ("game", "Server Game", "Dunia game utama (PC & HP)", "tcp",
     ("127.0.0.1", 11033), "mint"),
    ("dispatch", "Login & Dispatch", "Pintu masuk + update resource", "http",
     "http://127.0.0.1:21000/", "sky"),
    ("mock", "Akun HP (Mock)", "Login akun mobile", "http",
     "http://127.0.0.1:30036/healthz", "lilac"),
    ("proxy", "Jembatan Android (Proxy)", "Penghubung APK asli ke server kita",
     "tcp", ("127.0.0.1", 30037), "butter"),
    ("staging", "Server Staging", "Server uji coba (bukan utama)", "tcp",
     ("127.0.0.1", 11034), "coral"),
]

_cpu_last = None  # (total, idle) dari /proc/stat
_system_cache = (0.0, None)


def _cpu_percent():
    global _cpu_last
    try:
        with open("/proc/stat") as f:
            parts = [int(x) for x in f.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
    except Exception:
        return None
    prev, _cpu_last = _cpu_last, (total, idle)
    if not prev or total <= prev[0]:
        return None
    busy = (total - prev[0]) - (idle - prev[1])
    return round(100.0 * busy / (total - prev[0]), 1)


def _system_usage():
    global _system_cache
    now = time.time()
    if _system_cache[1] is not None and now - _system_cache[0] < 5:
        return _system_cache[1]
    out = {"cpu_percent": _cpu_percent()}
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                mem[k] = int(v.split()[0]) * 1024
        total = mem["MemTotal"]
        used = total - mem.get("MemAvailable", mem.get("MemFree", 0))
        out.update(ram_used_bytes=used, ram_total_bytes=total,
                   ram_percent=round(100.0 * used / total, 1))
    except Exception:
        out.update(ram_used_bytes=None, ram_total_bytes=None,
                   ram_percent=None)
    try:
        st = os.statvfs("/")
        total = st.f_blocks * st.f_frsize
        used = total - st.f_bfree * st.f_frsize
        avail = st.f_bavail * st.f_frsize
        out.update(disk_used_bytes=used, disk_total_bytes=total,
                   disk_percent=round(100.0 * used / (used + avail), 1))
    except Exception:
        out.update(disk_used_bytes=None, disk_total_bytes=None,
                   disk_percent=None)
    try:
        load = os.getloadavg()
        out["load_average"] = [round(x, 2) for x in load]
    except Exception:
        out["load_average"] = None
    try:
        with open("/proc/uptime") as f:
            out["uptime_sec"] = int(float(f.read().split()[0]))
    except Exception:
        out["uptime_sec"] = None
    out["temp_c"] = None
    try:
        import glob
        for path in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
            val = int(open(path).read().strip()) / 1000.0
            if 0 < val < 120:
                out["temp_c"] = round(val, 1)
                break
    except Exception:
        pass
    _system_cache = (now, out)
    return out


_lock = threading.Lock()
_history = {}  # id -> [[ts, ok(0/1), latency_ms], ...]
_started = False


def _load_history():
    global _history
    try:
        with open(HISTORY_PATH) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _history = {k: v for k, v in data.items() if isinstance(v, list)}
    except Exception:
        _history = {}


def _save_history():
    try:
        os.makedirs(os.path.dirname(HISTORY_PATH), exist_ok=True)
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_history, f)
        os.replace(tmp, HISTORY_PATH)
    except Exception:
        logger.exception("status: gagal simpan riwayat")


def _check(kind, target):
    start = time.time()
    try:
        if kind == "tcp":
            with socket.create_connection(target, timeout=TIMEOUT_SEC):
                pass
        else:
            req = urllib.request.Request(target, method="GET")
            with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
                resp.read(256)
                if resp.status >= 500:
                    raise OSError(f"HTTP {resp.status}")
        return True, round((time.time() - start) * 1000)
    except Exception:
        return False, round((time.time() - start) * 1000)


def _monitor_loop():
    time.sleep(15)  # beri waktu port game/API siap sesudah boot
    while True:
        try:
            now = int(time.time())
            cutoff = now - RETENTION_SEC
            with _lock:
                for sid, _name, _desc, kind, target, _accent in SERVICES:
                    ok, latency = _check(kind, target)
                    rows = _history.setdefault(sid, [])
                    rows.append([now, 1 if ok else 0, latency])
                    _history[sid] = [r for r in rows if r[0] >= cutoff]
                _save_history()
        except Exception:
            logger.exception("status: siklus monitor gagal")
        time.sleep(INTERVAL_SEC)


def _service_view(sid, name, desc, accent):
    rows = _history.get(sid, [])
    now = int(time.time())
    last = rows[-1] if rows else None
    day = [r for r in rows if r[0] >= now - 24 * 3600]
    uptime = (round(100.0 * sum(r[1] for r in day) / len(day), 2)
              if day else None)
    # Bar riwayat: 48 kotak, tiap kotak = 30 menit terakhir 24 jam.
    # bars = boolean lama (kompatibilitas), bars_pct = persen cek gagal
    # di dalam slot (0-100) untuk pewarnaan bertingkat, null = tak ada data.
    bars = []
    bars_pct = []
    bars_start = now - 48 * 1800
    for i in range(48):
        lo = now - (48 - i) * 1800
        hi = lo + 1800
        seg = [r for r in rows if lo <= r[0] < hi]
        if not seg:
            bars.append(None)
            bars_pct.append(None)
        else:
            bars.append(all(r[1] for r in seg))
            gagal = sum(1 for r in seg if not r[1])
            bars_pct.append(round(100.0 * gagal / len(seg), 2))
    return {
        "id": sid, "name": name, "desc": desc, "accent": accent,
        "online": bool(last[1]) if last else None,
        "latency_ms": last[2] if last else None,
        "checked_at": last[0] if last else None,
        "uptime_24h": uptime,
        "bars": bars,
        "bars_pct": bars_pct,
        "bars_start": bars_start,
    }


def _incidents(now):
    """Turunkan insiden dari riwayat cek.

    Insiden = rentang cek gagal berurutan untuk satu layanan; jeda
    sukses singkat (<3 menit) di tengah kegagalan digabung jadi satu
    insiden. Selesai saat cek sukses berikutnya; bila cek terakhir
    masih gagal, insiden dianggap berlangsung.
    """
    out = []
    for sid, name, _desc, _k, _t, _accent in SERVICES:
        rows = sorted(_history.get(sid, []), key=lambda r: r[0])
        cur = None  # [mulai, gagal_terakhir, jumlah_gagal, sukses_pertama]
        for ts, ok, _lat in rows:
            if not ok:
                if cur is None:
                    cur = [ts, ts, 1, None]
                elif cur[3] is not None and ts - cur[3] >= 180:
                    out.append((sid, name, cur))
                    cur = [ts, ts, 1, None]
                else:
                    cur[1] = ts
                    cur[2] += 1
                    cur[3] = None
            elif cur is not None and cur[3] is None:
                cur[3] = ts
        if cur is not None:
            out.append((sid, name, cur))
    incidents = []
    for sid, name, (start, _last_fail, fails, recovered) in out:
        ongoing = recovered is None
        end = None if ongoing else recovered
        incidents.append({
            "service_id": sid,
            "service": name,
            "started_at": start,
            "ended_at": end,
            "duration_sec": (now if ongoing else end) - start,
            "status": "ongoing" if ongoing else "resolved",
            "failed_checks": fails,
        })
    incidents.sort(key=lambda i: i["started_at"], reverse=True)
    return {
        "ongoing": [i for i in incidents if i["status"] == "ongoing"],
        "recent": incidents[:20],
        "summary": {
            "ongoing": sum(1 for i in incidents
                           if i["status"] == "ongoing"),
            "last_24h": sum(1 for i in incidents
                            if i["started_at"] >= now - 24 * 3600),
            "last_7d": sum(1 for i in incidents
                           if i["started_at"] >= now - 7 * 24 * 3600),
        },
    }


def _snapshot():
    now = int(time.time())
    with _lock:
        services = [_service_view(sid, name, desc, accent)
                    for sid, name, desc, _k, _t, accent in SERVICES]
        incidents = _incidents(now)
    known = [s for s in services if s["online"] is not None]
    all_ok = bool(known) and all(s["online"] for s in known)
    return {"ok": all_ok, "generated_at": now,
            "services": services, "system": _system_usage(),
            "incidents": incidents}


_PAGE = r"""<!doctype html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Kaleido — Status Server</title>
<style>
@import url('https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;600;700&display=swap');
:root{--page:#f6f4ee;--panel:#ffffff;--ink:#0b0b0f;--muted:#4a4a52;
--lilac:#c4b5fd;--mint:#86efac;--coral:#fda4af;--butter:#fde68a;--sky:#93c5fd}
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
.wrap{max-width:1440px;margin:0 auto;padding:24px 24px 44px}
@media(max-width:720px){.wrap{padding:16px 14px 36px}}
header{display:flex;align-items:center;gap:12px;background:var(--sky);
border:3px solid #000;border-radius:14px;box-shadow:5px 5px 0 #000;
padding:14px 18px;margin-bottom:18px}
header h1{margin:0;font-size:22px}
header a{margin-left:auto;color:var(--ink);font-weight:700;font-size:13px}
.summary{border:3px solid #000;border-radius:14px;box-shadow:5px 5px 0 #000;
padding:16px 18px;margin-bottom:18px;font-size:19px;font-weight:700;background:var(--panel)}
.summary.ok{background:var(--mint)} .summary.bad{background:var(--coral)}
.summary small{display:block;font-size:13px;font-weight:500;color:var(--muted);margin-top:4px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(520px,1fr));gap:20px}
@media(max-width:640px){.grid{grid-template-columns:1fr}}
.card{background:var(--panel);border:3px solid #000;border-radius:14px;
box-shadow:5px 5px 0 #000;overflow:hidden}
.strip{height:12px;border-bottom:3px solid #000}
.body{padding:14px 16px}
.name{font-size:17px;font-weight:700;display:flex;align-items:center;gap:8px}
.name svg{width:22px;height:22px;flex:none}
.name svg{width:19px;height:19px;padding:5px;box-sizing:content-box;background:var(--lilac);
 border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 var(--sh);stroke-width:2.5}
svg{flex:none;max-width:24px;max-height:24px}
.name svg,.meter .mlabel svg{max-width:none;max-height:none}
.badge{margin-left:auto;font-size:12px;font-weight:700;border:2px solid #000;
border-radius:999px;padding:2px 10px}
.badge.on{background:var(--mint)} .badge.off{background:var(--coral)}
.badge.unk{background:var(--butter)}
.desc{color:var(--muted);font-size:13px;margin:4px 0 10px}
.bars{display:flex;gap:2px;margin:10px 0 4px}
.bar{flex:1 1 0;min-width:0;height:34px;border:2px solid #000;border-radius:5px;background:var(--panel)}
.barlabels{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin:0 0 6px}
@media(max-width:720px){.bar{height:32px}}
.bar.on{background:var(--mint)} .bar.off{background:var(--coral)}
.bar.g0{background:var(--mint)}.bar.g1{background:var(--sky)}
.bar.g2{background:var(--butter)}.bar.g3{background:#fdba74}
.bar.g4{background:#a78bfa}.bar.g5{background:var(--coral)}
.bar.g6{background:var(--ink)}
.legend{background:var(--panel);border:3px solid #000;border-radius:14px;
box-shadow:5px 5px 0 #000;padding:14px 16px;margin:0 0 18px}
.legend h2{margin:0 0 10px;font-size:14px}
.legend .lchips{display:flex;flex-wrap:wrap;gap:10px}
.legend span{display:inline-flex;align-items:center;gap:8px;font-size:13px;
font-weight:600;color:var(--ink);background:var(--page);border:2px solid #000;
border-radius:10px;box-shadow:3px 3px 0 #000;padding:7px 12px}
.legend span:nth-child(2){background:#e0f2fe}.legend span:nth-child(3){background:#fef9c3}
.legend span:nth-child(4){background:#ffedd5}.legend span:nth-child(5){background:#ede9fe}
.legend span:nth-child(6){background:#ffe4e6}.legend span:nth-child(7){background:#e5e7eb}
.legend i{width:18px;height:18px;flex:none;border:2px solid #000;border-radius:5px;
display:inline-block}
.meta{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--muted)}
.meta b{color:var(--ink)}
.sys{margin-bottom:18px}
.meters{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
@media(max-width:640px){.meters{grid-template-columns:1fr}}
.meter .mlabel{display:flex;align-items:center;gap:7px;font-weight:700;font-size:14px}
.meter .mlabel svg{width:19px;height:19px;flex:none}
.meter .mlabel svg{width:17px;height:17px;padding:4px;box-sizing:content-box;background:var(--mint);
 border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 var(--sh);stroke-width:2.5}
.meter:nth-child(2) .mlabel svg{background:var(--sky)}
.meter:nth-child(3) .mlabel svg{background:var(--butter)}
.chip svg{stroke-width:2.5}
.meter .mval{margin-left:auto;font-size:14px}
.track{height:18px;border:2px solid #000;border-radius:8px;background:var(--panel);
overflow:hidden;margin:7px 0 5px}
.fill{height:100%;border-right:2px solid #000;transition:width .5s}
.fill.ok{background:var(--mint)}.fill.warn{background:var(--butter)}
.fill.hot{background:var(--coral)}
.msub{font-size:12px;color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.chip{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600;
border:2px solid #000;border-radius:999px;padding:3px 12px;background:var(--panel)}
.chip svg{width:14px;height:14px;padding:3px;box-sizing:content-box;flex:none;background:var(--sky);border:2px solid var(--edge);border-radius:8px;box-shadow:2px 2px 0 var(--sh)}
.chip:nth-child(2) svg{background:var(--lilac)}
.chip:nth-child(3) svg{background:var(--butter)}
.incgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(520px,1fr));gap:20px;margin-bottom:18px}
@media(max-width:640px){.incgrid{grid-template-columns:1fr}}
.incitem{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
border:2px solid #000;border-radius:10px;box-shadow:3px 3px 0 #000;
background:var(--page);padding:10px 12px;margin-top:10px}
.incitem .svc{font-weight:700}
.incitem .when{color:var(--muted);font-size:13px}
.incchip{font-size:12px;font-weight:700;border:2px solid #000;border-radius:999px;padding:2px 10px}
.incchip.g1{background:var(--sky)}.incchip.g2{background:var(--butter)}
.incchip.g3{background:#fdba74}.incchip.g4{background:#a78bfa}
.incchip.g5{background:var(--coral)}.incchip.ok{background:var(--mint)}
.incempty{display:flex;align-items:center;gap:10px;font-weight:600;margin-top:10px}
footer{margin-top:20px;font-size:12px;color:var(--muted);text-align:center}
</style></head><body><div class="wrap">
<header><h1>Kaleido — Status Server</h1><a href="/admin">Panel Admin</a></header>
<div id="summary" class="summary">Memuat status…</div>
<div class="legend" aria-label="Legenda warna bar riwayat"><h2>Legenda warna bar</h2><div class="lchips">
<span><i style="background:#86efac"></i>Hijau: online penuh (0% gangguan)</span>
<span><i style="background:#93c5fd"></i>Biru: semi minor (&gt;0–5%)</span>
<span><i style="background:#fde68a"></i>Kuning: minor (&gt;5–15%)</span>
<span><i style="background:#fdba74"></i>Oren: semi mayor (&gt;15–30%)</span>
<span><i style="background:#a78bfa"></i>Ungu: mayor (&gt;30–50%)</span>
<span><i style="background:#fda4af"></i>Merah: critical (&gt;50–&lt;100%)</span>
<span><i style="background:#0b0b0f"></i>Hitam: dead (100%)</span>
<span><i style="background:#ffffff"></i>Putih: belum ada data</span>
</div></div>
<div id="system"></div>
<div id="incidents" class="incgrid"></div>
<div id="grid" class="grid"></div>
<footer>Diperiksa tiap 60 detik · halaman ini menyegarkan diri tiap 60 detik ·
kotak riwayat = 30 menit terakhir selama 24 jam</footer>
</div><script>
const fmtT=ts=>ts?new Date(ts*1000).toLocaleTimeString('id-ID'):'—';

const ICO={
cpu:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 2v2M15 2v2M9 20v2M15 20v2M2 9h2M2 15h2M20 9h2M20 15h2"/></svg>',
ram:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 19v3M10 19v3M14 19v3M18 19v3"/><rect x="2" y="7" width="20" height="12" rx="2"/><path d="M6 11v4M10 11v4M14 11v4M18 11v4"/></svg>',
disk:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><path d="M6 16h.01M10 16h.01"/></svg>',
gauge:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0z"/></svg>',
act:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg>',
clock:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>',
alert:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><path d="M12 9v4M12 17h.01"/></svg>',
hist:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M12 7v5l4 2"/></svg>',
check:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><path d="m9 11 3 3L22 4"/></svg>'};
const gb=b=>b==null?'—':(b/1073741824).toFixed(1).replace('.',',')+' GB';
const pct=p=>p==null?'—':String(p).replace('.',',')+'%';
const mcls=p=>p==null?'ok':p<70?'ok':p<90?'warn':'hot';
function meter(ico,label,p,sub){
  const w=p==null?0:Math.min(100,Math.max(0,p));
  return '<div class="meter"><div class="mlabel">'+ico+label+
    '<span class="mval">'+pct(p)+'</span></div>'+
    '<div class="track"><div class="fill '+mcls(p)+'" style="width:'+w+'%"></div></div>'+
    '<div class="msub">'+sub+'</div></div>';
}
function fmtUp(sec){
  if(sec==null)return '—';
  const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
  return (d?d+' hari ':'')+h+' jam '+m+' menit';
}
function renderSystem(sys){
  const el=document.getElementById('system');
  if(!sys){el.innerHTML='';return;}
  const load=sys.load_average?sys.load_average.map(x=>String(x).replace('.',',')).join(' / '):'—';
  let chips='<span class="chip">'+ICO.act+'Load average '+load+'</span>'+
    '<span class="chip">'+ICO.clock+'Uptime VPS '+fmtUp(sys.uptime_sec)+'</span>';
  if(sys.temp_c!=null)chips+='<span class="chip">'+ICO.gauge+'Suhu '+String(sys.temp_c).replace('.',',')+'°C</span>';
  el.innerHTML='<div class="card sys"><div class="strip" style="background:var(--lilac)"></div>'+
    '<div class="body"><div class="name">'+ICO.gauge+'System Usage</div>'+
    '<div class="desc">Pemakaian sumber daya VPS saat ini.</div>'+
    '<div class="meters">'+
    meter(ICO.cpu,'CPU',sys.cpu_percent,'sejak cek terakhir')+
    meter(ICO.ram,'RAM',sys.ram_percent,gb(sys.ram_used_bytes)+' dari '+gb(sys.ram_total_bytes))+
    meter(ICO.disk,'Disk',sys.disk_percent,gb(sys.disk_used_bytes)+' dari '+gb(sys.disk_total_bytes))+
    '</div><div class="chips">'+chips+'</div></div></div>';
}
const fmtDT=ts=>ts?new Date(ts*1000).toLocaleString('id-ID',
  {timeZone:'Asia/Jakarta',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})+' WIB':'—';
function fmtDur(sec){
  if(sec==null)return '—';
  if(sec<60)return sec+' detik';
  const m=Math.round(sec/60);
  if(m<60)return m+' menit';
  const h=Math.floor(m/60),rm=m%60;
  if(h<24)return h+' jam'+(rm?' '+rm+' menit':'');
  const d=Math.floor(h/24),rh=h%24;
  return d+' hari'+(rh?' '+rh+' jam':'');
}
function incChip(i){
  if(i.status==='ongoing')return '<span class="incchip g5">Berlangsung</span>';
  const m=i.duration_sec/60;
  const c=m<=5?'g1':m<=15?'g2':m<=30?'g3':m<=60?'g4':'g5';
  const lbl=m<=5?'semi minor':m<=15?'minor':m<=30?'semi mayor':m<=60?'mayor':'critical';
  return '<span class="incchip '+c+'">'+lbl+'</span>';
}
function incItem(i){
  const when=fmtDT(i.started_at)+' → '+
    (i.status==='ongoing'?'sekarang':fmtDT(i.ended_at));
  return '<div class="incitem"><span class="svc">'+i.service+'</span>'+incChip(i)+
    '<span class="incchip ok">'+fmtDur(i.duration_sec)+'</span>'+
    '<span class="when">'+when+'</span>'+
    '<span class="badge '+(i.status==='ongoing'?'off':'on')+'">'+
    (i.status==='ongoing'?'Berlangsung':'Selesai')+'</span></div>';
}
function renderIncidents(inc){
  const el=document.getElementById('incidents');
  if(!inc){el.innerHTML='';return;}
  const ongoing=inc.ongoing||[],recent=inc.recent||[],sum=inc.summary||{};
  const nowCard='<div class="card"><div class="strip" style="background:'+
    (ongoing.length?'var(--coral)':'var(--mint)')+'"></div><div class="body">'+
    '<div class="name">'+ICO.alert+'Insiden</div>'+
    '<div class="desc">Gangguan yang sedang terjadi saat ini.</div>'+
    (ongoing.length?ongoing.map(incItem).join('')
      :'<div class="incempty">'+ICO.check+
       'Tidak ada insiden berlangsung. Semua aman.</div>')+
    '<div class="chips"><span class="chip">'+ICO.clock+'24 jam terakhir: '+
    (sum.last_24h??0)+' insiden</span>'+
    '<span class="chip">'+ICO.hist+'7 hari terakhir: '+
    (sum.last_7d??0)+' insiden</span></div></div></div>';
  const histCard='<div class="card"><div class="strip" style="background:var(--lilac)"></div>'+
    '<div class="body"><div class="name">'+ICO.hist+'Riwayat Insiden</div>'+
    '<div class="desc">Insiden terakhir dari riwayat pemeriksaan tiap menit, '+
    'termasuk restart server sesaat.</div>'+
    (recent.length?recent.map(incItem).join('')
      :'<div class="incempty">'+ICO.check+
       'Belum ada insiden tercatat.</div>')+
    '</div></div>';
  el.innerHTML=nowCard+histCard;
}
async function load(){
  try{
    const d=await (await fetch('/status/api')).json();
    const s=document.getElementById('summary');
    s.className='summary '+(d.ok?'ok':'bad');
    s.innerHTML=(d.ok?'Semua layanan online':'Ada gangguan')+
      '<small>Terakhir diperbarui '+fmtT(d.generated_at)+'</small>';
    renderSystem(d.system);
    renderIncidents(d.incidents);
    document.getElementById('grid').innerHTML=d.services.map(v=>{
      const badge=v.online===null?'<span class="badge unk">Belum dicek</span>'
        :v.online?'<span class="badge on">● Online</span>'
        :'<span class="badge off">● Offline</span>';
      const cls=p=>p===null?'':p===0?'g0':p<=5?'g1':p<=15?'g2':p<=30?'g3':p<=50?'g4':p<100?'g5':'g6';
      const lbl=p=>p===null?'belum ada data':p===0?'online penuh (0% gangguan)'
        :'gangguan '+String(p).replace('.',',')+'%';
      const bars=(v.bars_pct||v.bars.map(b=>b===null?null:b?0:100)).map((p,i)=>{
        const t0=v.bars_start?fmtT(v.bars_start+i*1800):'';
        const t1=v.bars_start?fmtT(v.bars_start+(i+1)*1800):'';
        const tip=(t0?t0+'–'+t1+' · ':'')+lbl(p);
        return '<div class="bar '+cls(p)+'" title="'+tip+'"></div>';
      }).join('');
      return '<div class="card"><div class="strip" style="background:var(--'+v.accent+')"></div>'+
      '<div class="body"><div class="name">'+v.name+badge+'</div>'+
      '<div class="desc">'+v.desc+'</div><div class="bars">'+bars+'</div>'+
      '<div class="barlabels"><span>-24j</span><span>-18j</span><span>-12j</span><span>-6j</span><span>sekarang</span></div>'+
      '<div class="meta"><span>Uptime 24 jam <b>'+(v.uptime_24h===null?'—':v.uptime_24h+'%')+'</b></span>'+
      '<span>Respons <b>'+(v.latency_ms===null?'—':v.latency_ms+' ms')+'</b></span>'+
      '<span>Dicek <b>'+fmtT(v.checked_at)+'</b></span></div></div></div>';
    }).join('');
  }catch(e){
    document.getElementById('summary').textContent='Gagal memuat status.';
  }
}
load(); setInterval(load,60000);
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
</body></html>"""


def register(app: FastAPI) -> None:
    global _started
    _load_history()
    _cpu_percent()
    if not _started:
        _started = True
        threading.Thread(target=_monitor_loop, daemon=True,
                         name="status-monitor").start()

    @app.get("/status", response_class=HTMLResponse)
    async def status_page():
        return HTMLResponse(_PAGE)

    @app.get("/status/api")
    async def status_api():
        return JSONResponse(_snapshot())
