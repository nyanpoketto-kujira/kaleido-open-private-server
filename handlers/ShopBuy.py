import logging
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    ShopBuyReq,
    ShopBuyRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
    Character,
    ActivityBattlePassInfoNotice,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils.pb_create import make_item
from utils.reward_resolver import resolve_reward
from utils import achieve_track
from utils import activity_state
from utils import shop_state

logger = logging.getLogger(__name__)


def _log_shop_buy(session, req, grid_matched, item_matched, status):
    """Satu baris log per attempt, termasuk early-return (FAIL /
    ITEM_NOT_ENOUGH) — sebelumnya hanya attempt yang mencapai akhir _buy
    yang tercatat."""
    logger.info(
        "ShopBuy player=%s shop_id=%s grid_id=%s item_id=%s buy_times=%s "
        "grid_matched=%s item_matched=%s status=%s",
        session.player_id,
        req.shop_id,
        req.grid_id,
        req.item_id,
        req.buy_times,
        grid_matched,
        item_matched,
        status,
    )


_character_bp_shop_map_cache = None


def _character_bp_shop_map():
    """{shop_i_d: character i_d} dari Character.json (data-driven, bukan
    hardcode). Toko tanpa karakter (mis. 1301001) otomatis tidak ada di map."""
    global _character_bp_shop_map_cache
    if _character_bp_shop_map_cache is None:
        _character_bp_shop_map_cache = {
            d["shop_i_d"]: d["i_d"]
            for d in res["Character"]["character"]["datas"]
            if d.get("shop_i_d")
        }
    return _character_bp_shop_map_cache


def _character_bp_state(session, char_id):
    """(dimiliki, sudah_unlock) untuk karakter; pola handler 1483
    (GetCharacterAchievementUnlockPayment)."""
    characters = db.get_characters(session.player_id, char_id)
    if not characters:
        return False, False
    chr = Character()
    chr.ParseFromString(characters[0])
    return True, bool(chr.is_unlock_payment)


def _unlock_character_bp(session, char_id):
    """Set is_unlock_payment=True (pola handler 1483). False bila karakter
    tidak dimiliki."""
    characters = db.get_characters(session.player_id, char_id)
    if not characters:
        return False
    chr = Character()
    chr.ParseFromString(characters[0])
    if not chr.is_unlock_payment:
        chr.is_unlock_payment = True
        db.set_character(session.player_id, char_id, chr.SerializeToString())
    return True


def _bp_has_buy(session):
    """Apakah jalur paid (MASTER) battle pass terbuka untuk pemain ini.

    Aturan SAMA dengan _bp_paid_unlocked di GetActivityBattlePassLevelReward:
    paid terbuka bila SATU SAJA karakter yang dimiliki sudah unlock
    (Character.is_unlock_payment).
    """
    for blob in db.get_characters(session.player_id) or ():
        chr = Character()
        try:
            chr.ParseFromString(blob)
        except Exception:
            continue
        if chr.is_unlock_payment:
            return True
    return False


def _push_bp_info_notice(session):
    """Kirim ulang ActivityBattlePassInfoNotice (2138) sesudah pembelian
    Character Pass sukses, agar baris paid PASS ter-refresh di client tanpa
    menunggu relog.

    Akar masalah (verify-claimall-log-20261130.md Tugas 3): login notice
    activity_state.send_login_notices (kind==3) TIDAK PERNAH mengisi has_buy
    / free_lv_reward_lst / payment_lv_reward_lst — client tidak pernah
    menerima has_buy=True dari server mana pun, jadi paid row tetap gembok
    walau hadiah sudah ter-grant (dan sesudah relog hadiah tampil belum
    diklaim karena free/payment lists juga kosong). Push ini mengisi
    ketiganya; field lain (level/exp/quest) disalin persis dari login
    builder agar client tidak kehilangan state. Best-effort: gagal
    membangun notice = tanpa push, pembelian tetap sukses (Rsp sudah
    terkirim lebih dulu).
    """
    try:
        notice = ActivityBattlePassInfoNotice()
        notice.status = StatusCode.StatusCode_OK
        week_key = "exp:" + time.strftime("%G-W%V")
        has_buy = _bp_has_buy(session)
        for aid, kind, template, start, end in activity_state.active_instances():
            if kind != 3:
                continue
            info = notice.info.add()
            info.activity_id, info.open_time, info.close_time = aid, start, end
            info.level, info.total_exp, info.current_exp = db.bp_get_exp(
                session.player_id, aid
            )
            info.week_exp = int(
                db.get_kv(session.player_id, "battle_pass_week", week_key, 0) or 0
            )
            row = next(
                (
                    r
                    for r in res["BattlePass"]["battle_pass"]["datas"]
                    if r.get("i_d") == template
                ),
                {},
            )
            for field, key in (
                ("daily_achieve_reward_lst", "day_quest_i_d"),
                ("weekly_achieve_reward_lst", "week_quest_i_d"),
                ("season_achieve_reward_lst", "season_quest_i_d"),
            ):
                group = next(
                    (
                        r
                        for r in res["BattlePass"]["battle_pass_queset"]["datas"]
                        if r.get("i_d") == row.get(key)
                    ),
                    {},
                )
                for quest in group.get("battle_pass_queset_item", ()):
                    condition = quest["achieve_i_d"]
                    if db.has_claimed(
                        session.player_id,
                        "bp_quest_reward",
                        activity_state.bp_claim_key(aid, condition),
                    ):
                        getattr(info, field).append(condition)
            info.has_buy = has_buy
            free_lv = []
            paid_lv = []
            for key in db.get_claimed(session.player_id, "bp_level_reward"):
                parts = key.split(":")
                if len(parts) == 3 and parts[0] == str(aid):
                    try:
                        level = int(parts[1])
                    except ValueError:
                        continue
                    if parts[2] == "True":
                        free_lv.append(level)
                    elif parts[2] == "False":
                        paid_lv.append(level)
            info.free_lv_reward_lst.extend(sorted(free_lv))
            info.payment_lv_reward_lst.extend(sorted(paid_lv))
        session.send(MsgId.ActivityBattlePassInfoNotice, notice, 0)
        logger.info(
            "ShopBuy player=%s bp_info_push has_buy=%s",
            session.player_id,
            has_buy,
        )
    except Exception:
        logger.exception(
            "ShopBuy player=%s bp_info_push FAILED", session.player_id
        )


@packet_handler(MsgId.ShopBuyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ShopBuyReq()
        req.ParseFromString(data)

        with shop_state.purchase_lock(session.player_id), achieve_track.batch(session):
            self._buy(session, req, packet_id)

    def _buy(self, session, req, packet_id):

        player_level = int(db.get_players_info(session.player_id, "level")[0] or 0)

        rsp = ShopBuyRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.shop_id = req.shop_id
        pool_id_ok = 0
        pool_index_ok = 1
        new_buy_times = 0

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        _item_matched = False
        _grid_matched = False
        _bp_push_needed = False
        for data in res["Shop"]["grid"]["datas"]:
            if data["i_d"] == req.shop_id:
                _grid_matched = True
                # Pilih SATU baris grid: cocok persis grid_i_d dulu; bila
                # grid itu pool-nya tidak mengandung item yang diminta,
                # fallback ke baris yang display `index`-nya == grid_id
                # dan pool-nya mengandung item itu (klien mengirim display
                # index sebagai grid_id — mis. kendaraan Boutique index 15
                # vs grid_i_d 36/37). Satu baris saja, agar pembelian tidak
                # berjalan dua kali (grid 36 dan 37 sama-sama index 15).
                _selected_grid = shop_state.select_grid(
                    req.shop_id, req.grid_id, req.item_id
                )
                _grid_candidates = (
                    (_selected_grid,) if _selected_grid is not None else ()
                )
                for grid_cfg in _grid_candidates:
                    if grid_cfg is _selected_grid:
                        max_cnt = grid_cfg.get("buy_max_count", -1)
                        limit_key = shop_state.limit_key(grid_cfg)
                        bought = shop_state.buy_times(session.player_id, grid_cfg)
                        # Toko karakter (BP): deteksi pembelian BP di sini,
                        # SEBELUM cek limit. Hitungan beli yang teracuni
                        # crash pra-perbaikan (1101001:p/1101002:p = 1
                        # dengan is_unlock_payment masih False) akan
                        # menolak percobaan ulang selamanya bila cek limit
                        # mendahului (catch-22, character-pass.md): unlock
                        # butuh pembelian sukses, pembelian diblokir oleh
                        # hitungan dari pembelian yang gagal. Cabang BP di
                        # loop pool di bawah sudah menangani sudah-unlock
                        # (OK tanpa tagih) dan belum-unlock (tagih lalu
                        # unlock), jadi cek limit dilewati khusus untuk
                        # pembelian BP. Kondisi deteksi sama persis dengan
                        # cabang BP di bawah: toko ada di map, pool yang
                        # dipakai == shop_id, dan entri pool pada
                        # pool_index tidak punya item_i_d.
                        # buy_times > 1 tetap lewat cek limit (bukan
                        # pembelian BP normal) agar tidak tertagih ganda.
                        _is_bp_purchase = False
                        if req.buy_times == 1:
                            _bp_candidate = _character_bp_shop_map().get(
                                req.shop_id
                            )
                            if _bp_candidate is not None:
                                _bp_eff_pool_id = grid_cfg["shop_pool_i_d"]
                                if (
                                    grid_cfg.get("first_buy_shop_pool_i_d")
                                    and bought == 0
                                ):
                                    _bp_eff_pool_id = grid_cfg[
                                        "first_buy_shop_pool_i_d"
                                    ]
                                if _bp_eff_pool_id == req.shop_id:
                                    for _bp_pool in res["Shop"]["pool"]["datas"]:
                                        if _bp_pool["i_d"] == _bp_eff_pool_id:
                                            for _bp_entry in _bp_pool["items"]:
                                                if (
                                                    _bp_entry.get("index", 1)
                                                    == grid_cfg.get("pool_index", 1)
                                                    and not _bp_entry.get("item_i_d")
                                                ):
                                                    _is_bp_purchase = True
                                                    break
                                            break
                        if (
                            not _is_bp_purchase
                            and 0 <= max_cnt < bought + req.buy_times
                        ):
                            rsp.status = StatusCode.StatusCode_FAIL
                            _log_shop_buy(
                                session, req, _grid_matched, _item_matched, rsp.status
                            )
                            session.send(MsgId.ShopBuyRsp, rsp, packet_id)
                            return
                        # 首购特惠: 首次购买使用 first_buy_shop_pool_i_d
                        eff_pool_id = grid_cfg["shop_pool_i_d"]
                        pool_index_ok = grid_cfg.get("pool_index", 1)
                        if grid_cfg.get("first_buy_shop_pool_i_d") and bought == 0:
                            eff_pool_id = grid_cfg["first_buy_shop_pool_i_d"]
                        for pool in res["Shop"]["pool"]["datas"]:
                            if pool["i_d"] == eff_pool_id:
                                pool_id_ok = pool["i_d"]
                                for item_pool in pool["items"]:
                                    # Per-entry: toko karakter (BP) atau bukan.
                                    # Direset tiap entri agar tidak bocor ke
                                    # entri berikutnya dalam pool yang sama.
                                    _bp_character_id = None
                                    if item_pool.get("index", 1) != grid_cfg.get(
                                        "pool_index", 1
                                    ):
                                        continue
                                    # 多商品池: 客户端指定 item_id 时仅购买该商品
                                    if (
                                        req.item_id
                                        and item_pool.get("item_i_d") != req.item_id
                                    ):
                                        continue
                                    # P0 guard: entri pool tanpa item_i_d (mis.
                                    # shop karakter / gift pack 1101001 dst.)
                                    # tidak punya barang yang bisa diberikan.
                                    # Lewati agar pembelian berakhir CFG_NOT_FOUND
                                    # TANPA penagihan apa pun (potong saldo /
                                    # tulis DB / tambah hitungan beli semuanya
                                    # terjadi setelah titik ini).
                                    # Pengecualian: toko karakter (new_shop_type 7,
                                    # "角色BP") — barangnya adalah unlock BP, bukan
                                    # item inventory (lihat _character_bp_shop_map).
                                    if not item_pool.get("item_i_d"):
                                        if eff_pool_id == req.shop_id:
                                            _bp_character_id = (
                                                _character_bp_shop_map().get(
                                                    req.shop_id
                                                )
                                            )
                                        if _bp_character_id is None:
                                            continue
                                        # buy_times=0 tidak boleh membuka BP
                                        # gratis: harga (price * 0) = 0 tapi
                                        # unlock tetap jalan. Tolak sebagai
                                        # request tidak valid (BAD_REQ),
                                        # sebelum pre-check / penagihan /
                                        # unlock apa pun. < 1 juga menutup
                                        # nilai negatif bila field-nya int.
                                        if req.buy_times < 1:
                                            rsp.status = StatusCode.StatusCode_BAD_REQ
                                            _log_shop_buy(
                                                session,
                                                req,
                                                _grid_matched,
                                                _item_matched,
                                                rsp.status,
                                            )
                                            session.send(
                                                MsgId.ShopBuyRsp, rsp, packet_id
                                            )
                                            return
                                        # Pre-check SEBELUM penagihan: karakter
                                        # harus dimiliki; bila sudah unlock
                                        # (mis. via handler 1483), OK tanpa
                                        # tagih agar tidak double-charge.
                                        _bp_owned, _bp_unlocked = _character_bp_state(
                                            session, _bp_character_id
                                        )
                                        if not _bp_owned:
                                            rsp.status = StatusCode.StatusCode_BAD_REQ
                                            _log_shop_buy(
                                                session,
                                                req,
                                                _grid_matched,
                                                _item_matched,
                                                rsp.status,
                                            )
                                            session.send(
                                                MsgId.ShopBuyRsp, rsp, packet_id
                                            )
                                            return
                                        if _bp_unlocked:
                                            _item_matched = True
                                            db.set_kv(
                                                session.player_id,
                                                "shop_buy",
                                                limit_key,
                                                bought + req.buy_times,
                                            )
                                            new_buy_times = bought + req.buy_times
                                            logger.info(
                                                "ShopBuy player=%s shop_id=%s "
                                                "character_bp_already_unlocked "
                                                "char_id=%s",
                                                session.player_id,
                                                req.shop_id,
                                                _bp_character_id,
                                            )
                                            _bp_push_needed = True
                                            continue
                                    _item_matched = True
                                    cur_use = {}
                                    currencies = (
                                        item_pool.get("shop_currency_item") or ()
                                    )
                                    for currency in currencies:
                                        # 缺省货币为金币(Shop 表部分条目无 currency_i_d)
                                        currency_id = currency.get("currency_i_d", 101)
                                        _inc_id = currency.get("increasing_i_d")
                                        if _inc_id:
                                            _ladder = next(
                                                (
                                                    r.get("items", ())
                                                    for r in res["Shop"]["increasing"][
                                                        "datas"
                                                    ]
                                                    if r.get("i_d") == _inc_id
                                                ),
                                                (),
                                            )
                                            if _ladder:
                                                _idx = min(
                                                    int(bought),
                                                    len(_ladder) - 1,
                                                )
                                                cur = (
                                                    int(_ladder[_idx].get("price", 0))
                                                    * req.buy_times
                                                )
                                            else:
                                                cur = currency["price"] * req.buy_times
                                        else:
                                            cur = currency["price"] * req.buy_times
                                        cur_t = db.get_item_detail(
                                            session.player_id, currency_id
                                        )
                                        cur_item = ItemDetail()
                                        if not cur_t:
                                            make_item(
                                                currency_id,
                                                0,
                                                session.player_id,
                                                cur_item,
                                            )
                                        else:
                                            cur_item.ParseFromString(cur_t)
                                        num = cur_item.main_item.base_item.num
                                        if (
                                            num < cur and currency_id == 102
                                        ):  # 使用菱石补齐星石
                                            cur_t = db.get_item_detail(
                                                session.player_id, 108
                                            )
                                            if not cur_t:
                                                rsp.status = (
                                                    StatusCode.StatusCode_ITEM_NOT_ENOUGH
                                                )
                                                _log_shop_buy(
                                                    session,
                                                    req,
                                                    _grid_matched,
                                                    _item_matched,
                                                    rsp.status,
                                                )
                                                session.send(
                                                    MsgId.ShopBuyRsp, rsp, packet_id
                                                )
                                                return
                                            else:
                                                item_t = ItemDetail()
                                                item_t.ParseFromString(cur_t)
                                                if (
                                                    item_t.main_item.base_item.num + num
                                                    < cur
                                                ):
                                                    rsp.status = (
                                                        StatusCode.StatusCode_ITEM_NOT_ENOUGH
                                                    )
                                                    _log_shop_buy(
                                                        session,
                                                        req,
                                                        _grid_matched,
                                                        _item_matched,
                                                        rsp.status,
                                                    )
                                                    session.send(
                                                        MsgId.ShopBuyRsp, rsp, packet_id
                                                    )
                                                    return
                                                else:
                                                    item_t.main_item.base_item.num -= (
                                                        cur - num
                                                    )
                                                    db.set_item_detail(
                                                        session.player_id,
                                                        item_t.SerializeToString(),
                                                        108,
                                                    )
                                                    cur_item.main_item.base_item.num = (
                                                        cur
                                                    )
                                                    rsp1.items.add().CopyFrom(item_t)
                                        if cur_item.main_item.base_item.num < cur:
                                            rsp.status = (
                                                StatusCode.StatusCode_ITEM_NOT_ENOUGH
                                            )
                                            _log_shop_buy(
                                                session,
                                                req,
                                                _grid_matched,
                                                _item_matched,
                                                rsp.status,
                                            )
                                            session.send(
                                                MsgId.ShopBuyRsp, rsp, packet_id
                                            )
                                            return
                                        cur_item.main_item.base_item.num -= cur
                                        cur_use[currency_id] = cur_item
                                    # 没有 shop_currency_item 的格子是免费商品，
                                    # 例如 Shop 400/grid 1 的礼包 6020010。
                                    for k, v in cur_use.items():
                                        db.set_item_detail(
                                            session.player_id,
                                            v.SerializeToString(),
                                            k,
                                            None,
                                        )
                                        rsp1.items.add().CopyFrom(v)
                                        # 成就: 使用收集点购买(收集点货币 102/109)
                                        if k in (102, 109):
                                            achieve_track.report(
                                                session, "shop_collect_buy", match=k
                                            )
                                    db.set_kv(
                                        session.player_id,
                                        "shop_buy",
                                        limit_key,
                                        bought + req.buy_times,
                                    )
                                    new_buy_times = bought + req.buy_times
                                    if _bp_character_id is not None:
                                        # Toko karakter: hadiahnya adalah unlock
                                        # BP, bukan item inventory.
                                        if not _unlock_character_bp(
                                            session, _bp_character_id
                                        ):
                                            # Defensif: tidak mungkin terjadi di
                                            # bawah purchase_lock (kepemilikan
                                            # sudah diperiksa sebelum tagihan) —
                                            # jangan sukses diam-diam.
                                            rsp.status = StatusCode.StatusCode_FAIL
                                            logger.error(
                                                "ShopBuy player=%s shop_id=%s "
                                                "character_bp_unlock FAILED "
                                                "char_id=%s",
                                                session.player_id,
                                                req.shop_id,
                                                _bp_character_id,
                                            )
                                            _log_shop_buy(
                                                session,
                                                req,
                                                _grid_matched,
                                                _item_matched,
                                                rsp.status,
                                            )
                                            session.send(
                                                MsgId.ShopBuyRsp, rsp, packet_id
                                            )
                                            return
                                        logger.info(
                                            "ShopBuy player=%s shop_id=%s "
                                            "character_bp_unlock char_id=%s "
                                            "buy_times=%s",
                                            session.player_id,
                                            req.shop_id,
                                            _bp_character_id,
                                            req.buy_times,
                                        )
                                        _bp_push_needed = True
                                        continue
                                    _gift_item = item_pool["item_i_d"]
                                    _gift_tag = next(
                                        (
                                            e.get("new_bag_item_tag")
                                            for e in res["Item"]["item"]["datas"]
                                            if isinstance(e, dict)
                                            and e.get("i_d") == _gift_item
                                        ),
                                        0,
                                    )
                                    _expanded = (
                                        resolve_reward(_gift_item, player_level)
                                        if _gift_tag == 1
                                        else []
                                    )
                                    if _expanded:
                                        mult = []
                                        for _it, _n in _expanded:
                                            mult.append((_it, _n * req.buy_times))
                                        item_mgr.grant_items(
                                            session.player_id,
                                            mult,
                                            rsp_items=rsp.items,
                                            pack_notice=rsp1,
                                            session=session,
                                        )
                                        continue
                                    item_mgr.grant_items(
                                        session.player_id,
                                        [
                                            (
                                                item_pool["item_i_d"],
                                                item_pool.get("item_num", 1)
                                                * req.buy_times,
                                            )
                                        ],
                                        rsp_items=rsp.items,
                                        pack_notice=rsp1,
                                        session=session,
                                    )
        if req.item_id and not _item_matched:
            rsp.status = StatusCode.StatusCode_BAD_REQ
        if not _grid_matched:
            # 未找到对应商店网格: 拒绝而非静默成功
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
        if not _item_matched and rsp.status == StatusCode.StatusCode_OK:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
        if rsp.status == StatusCode.StatusCode_OK:
            rsp.grids.id = req.shop_id
            rsp.grids.grid_id = req.grid_id
            rsp.grids.pool_id = pool_id_ok
            rsp.grids.pool_index = pool_index_ok
            rsp.grids.buy_times = new_buy_times or req.buy_times
        _log_shop_buy(session, req, _grid_matched, _item_matched, rsp.status)
        session.send(MsgId.ShopBuyRsp, rsp, packet_id)
        if rsp.status == StatusCode.StatusCode_OK:
            session.send(MsgId.PackNotice, rsp1, 0)
        if rsp.status == StatusCode.StatusCode_OK and _bp_push_needed:
            _push_bp_info_notice(session)
