"""商店展示、商品池选择与限购周期统一读取当前资源配置。"""

import threading
import time
from datetime import datetime

import utils.db as db
from utils import refresh
from utils.res_loader import res

_purchase_locks = {}


def purchase_lock(player_id):
    """同一玩家的限购检查、扣款和发奖串行，避免免费礼包并发重复领取。"""
    return _purchase_locks.setdefault(player_id, threading.Lock())


def limit_key(grid):
    """展示与购买使用同一周期计数；每日沿用全服游戏日重置时间。"""
    refresh_type = grid.get("new_shop_refresh_type")
    if refresh_type == 2:
        period = f"d{refresh.day_index()}"
    elif refresh_type == 3:
        period = "w" + time.strftime("%G-W%V")
    elif refresh_type == 4:
        period = "m" + time.strftime("%Y%m")
    else:
        period = "p"
    return f"{grid['shop_pool_i_d']}:{period}"


def buy_times(player_id, grid):
    return int(db.get_kv(player_id, "shop_buy", limit_key(grid), 0) or 0)


def grid_rows(shop_id):
    row = next((r for r in res["Shop"]["grid"]["datas"] if r["i_d"] == shop_id), None)
    if row is None:
        return None
    pools = {pool["i_d"]: pool for pool in res["Shop"]["pool"]["datas"]}
    result = []
    for source in row.get("items", ()):
        item = dict(source)
        # grid.index是展示排序，不是商品在pool.items中的index。
        pool_items = pools.get(source["shop_pool_i_d"], {}).get("items", ())
        item["pool_index"] = pool_items[0].get("index", 1) if pool_items else 1
        result.append(item)
    return result


def _pool_item_entry(pool_id, pool_index, item_id):
    """Entri pool pada pool_index yang mengandung item yang diminta.

    item_id == 0 berarti klien tidak menentukan item: entri apa pun pada
    index itu dianggap cocok. Mengembalikan dict entri pool atau None.
    """
    pool = next(
        (p for p in res["Shop"]["pool"]["datas"] if p["i_d"] == pool_id), None
    )
    if pool is None:
        return None
    for item_pool in pool.get("items", ()):
        if item_pool.get("index", 1) != pool_index:
            continue
        if not item_id or item_pool.get("item_i_d") == item_id:
            return item_pool
    return None


def _pool_has_item(pool_id, pool_index, item_id):
    """Apakah pool berisi item pada index pool yang diminta.

    item_id == 0 berarti klien tidak menentukan item: item apa pun pada
    index itu dianggap cocok.
    """
    return _pool_item_entry(pool_id, pool_index, item_id) is not None


def _grid_pool_entry(grid_cfg, item_id):
    """Entri pool yang cocok untuk grid ini (pool utama dulu, lalu
    first-buy pool bila ada), atau None bila tidak ada yang cocok."""
    pool_index = grid_cfg.get("pool_index", 1)
    entry = _pool_item_entry(grid_cfg.get("shop_pool_i_d"), pool_index, item_id)
    if entry is not None:
        return entry
    first_buy = grid_cfg.get("first_buy_shop_pool_i_d")
    if first_buy:
        return _pool_item_entry(first_buy, pool_index, item_id)
    return None


def grid_pool_has_item(grid_cfg, item_id):
    """Apakah pool grid ini mengandung item yang diminta (pada pool_index
    grid). Memeriksa pool utama dan first-buy pool bila ada."""
    return _grid_pool_entry(grid_cfg, item_id) is not None


def _entry_is_active(entry):
    """Apakah entri pool sedang dalam window waktunya.

    Tanpa opening_time/closing_time = selalu aktif. Mengikuti konvensi
    handlers/GachaList.py: bandingkan datetime.now() lokal dengan
    "%Y-%m-%d %H:%M:%S"; closing inklusif (now > closing berarti
    kedaluwarsa). Nilai yang tidak bisa diparse dianggap tanpa window.
    """
    if entry is None:
        return False
    now = datetime.now()
    opening = entry.get("opening_time")
    if opening:
        try:
            if now < datetime.strptime(opening, "%Y-%m-%d %H:%M:%S"):
                return False
        except ValueError:
            pass
    closing = entry.get("closing_time")
    if closing:
        try:
            if now > datetime.strptime(closing, "%Y-%m-%d %H:%M:%S"):
                return False
        except ValueError:
            pass
    return True


def select_grid(shop_id, grid_id, item_id):
    """Pilih SATU baris grid untuk pembelian (bentuk sama seperti grid_rows()).

    1. Baris yang grid_i_d-nya == grid_id DAN pool-nya mengandung item yang
       diminta (atau item apa pun pada pool_index bila item_id == 0).
    2. Bila tidak ada, fallback: baris pertama yang display `index`-nya
       == grid_id DAN pool-nya mengandung item yang diminta. Klien mengirim
       display index sebagai grid_id — mis. kendaraan Boutique index 15
       vs grid_i_d 36/37.
    3. Bila masih tidak ada dan item_id != 0, resolusi berbasis item_id:
       cari di SELURUH grid shop satu baris yang pool-nya mengandung item
       yang diminta. Dipakai bila grid_id yang dikirim klien tidak cocok
       dengan grid_i_d maupun display index grid yang benar — mis. hairband
       4610131 ada di grid 31 tapi klien mengirim 32.
       Aturan tie-break (item dijual di beberapa grid): utamakan grid yang
       entri pool-nya sedang dalam window waktu (opening_time/closing_time
       pada entri pool; tanpa window = selalu aktif); bila seri atau tidak
       ada yang aktif, ambil yang pertama dalam urutan datas. Bila semua
       kandidat kedaluwarsa, tetap kembalikan yang pertama — server selama
       ini tidak pernah menegakkan window waktu, jadi menolak pembelian
       hanya karena kedaluwarsa akan mengubah perilaku di luar scope
       perbaikan ini.
    Mengembalikan grid row atau None. Satu baris saja, agar pembelian tidak
    berjalan dua kali (mis. grid 36 dan 37 sama-sama index 15).
    """
    rows = grid_rows(shop_id) or ()
    for grid_cfg in rows:
        if grid_cfg["grid_i_d"] == grid_id and grid_pool_has_item(
            grid_cfg, item_id
        ):
            return grid_cfg
    for grid_cfg in rows:
        if grid_cfg.get("index") == grid_id and grid_pool_has_item(
            grid_cfg, item_id
        ):
            return grid_cfg
    if item_id:
        candidates = [
            grid_cfg for grid_cfg in rows if grid_pool_has_item(grid_cfg, item_id)
        ]
        for grid_cfg in candidates:
            if _entry_is_active(_grid_pool_entry(grid_cfg, item_id)):
                return grid_cfg
        if candidates:
            return candidates[0]
    return None
