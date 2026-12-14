"""Per-player "action sedang berjalan" state (server-side).

Satu-satunya tempat state action tinggal — terpusat supaya handler tool
apa pun bisa menanyakan "apakah pemain ini sedang memainkan action?"
dengan satu panggilan `is_action_active()` / `get_action_id()`.

Kenapa di sini, bukan di session:
- `network/game_session.py` memakai `__slots__` tanpa slot action, dan
  tidak ada pesan "action selesai" dari client — jadi tidak ada tempat
  yang lebih alami untuk atribut per-sesi ini.
- Config `Action.json` tidak punya durasi, dan protokol tidak punya pesan
  ActionEnd/ActionCancel, sehingga entri HARUS kedaluwarsa sendiri lewat
  TTL: fail-open (guard berhenti menolak setelah TTL) lebih aman daripada
  fail-closed (pemain terkunci selamanya bila sinyal akhir tidak datang).

Dipakai oleh:
- `handlers/SendAction.py` — mencatat action saat broadcast.
- `handlers/SceneSitVehicle.py` — menolak naik kendaraan selama action.
- (follow-up) `CharacterGatherWeaponUpdate`, `Gather`, `ItemUse` — guard
  yang sama, satu baris `is_action_active()` per handler.

TIDAK dipakai untuk mengirim FreezePlayerActionNotice (2534): perilaku
client terhadap 2534 belum terbukti (butuh client asli + tester), dan
protokol tidak punya Unfreeze notice dari server — mengirim 2534 tanpa
bukti bisa membekukan Tools pemain sampai relog. Lihat laporan
impl-interaction-20261201.md §5.
"""

import logging
import threading
import time

logger = logging.getLogger(__name__)

# Action adalah animasi pendek (beberapa detik). 30 dtk jauh di atas
# animasi action mana pun, tapi cukup pendek supaya state basi tidak
# pernah mengunci tool pemain lebih dari setengah menit.
ACTION_TTL_SECONDS = 30.0

_lock = threading.Lock()
_active = {}  # player_id -> (action_id, monotonic deadline)


def mark_action_started(player_id, action_id, now=None):
    """Catat pemain mulai memainkan action_id (0/None = batalkan/clear)."""
    if not action_id:
        clear_action(player_id)
        return
    t = time.monotonic() if now is None else now
    with _lock:
        _active[player_id] = (int(action_id), t + ACTION_TTL_SECONDS)


def clear_action(player_id):
    """Hapus state action pemain (bila ada)."""
    with _lock:
        _active.pop(player_id, None)


def get_action_id(player_id, now=None):
    """action_id yang sedang berjalan, atau 0 bila tidak ada/kedaluwarsa."""
    t = time.monotonic() if now is None else now
    with _lock:
        entry = _active.get(player_id)
        if entry is None:
            return 0
        action_id, deadline = entry
        if t > deadline:
            del _active[player_id]
            return 0
        return action_id


def is_action_active(player_id, now=None):
    """True bila pemain sedang memainkan sebuah action (belum kedaluwarsa)."""
    return get_action_id(player_id, now=now) != 0
