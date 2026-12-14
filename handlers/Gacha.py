from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
import logging
import pickle
import random
import threading

from proto.net_pb2 import (
    EBagItemTag,
    GachaReq,
    GachaRsp,
    StatusCode,
    PackNotice,
    ItemDetail,
)
from config import Config
from utils.res_loader import res
import utils.db as db
from utils import item_mgr
from utils.pb_create import make_item
from utils import achieve_track

logger = logging.getLogger(__name__)


# Global client sends banner IDs that do not exist in the CN server data
# (client global vs data CN — see ofps-bug-hunt/gacha-molly.md and
# up-error-semua.md; proven by server log 2026-11-30 18:39/18:40:
# gacha_id=3017 / 103006 -> pool_found=False, status=12). Map each known
# global ID to the CN banner whose UP character is the same, BEFORE any
# data lookup. The response still echoes req.gacha_id, and guarantee /
# history stay keyed by the ID the client sent.
#   3017   -> 3023  Molly  (202002), "Detective of the City of Fog"
#   103006 -> 3006  Millia (302003), "Cowgirl Witch"
# 3006 is the only reward_pool in the data that contains 302003; its info
# row carries character_i_d1 = practice_character_i_d1 = 302003 with
# big_guarantee_pool_i_d = 3006 and the same 110 x1/x10 cost as 3023.
# NOTE: 3006's CN window (2025-07-11 -> 2025-07-31) is long expired; the
# pull path does not check closing_time (only GachaList advertises by
# window), so the alias works — the CN window simply cannot represent the
# global schedule.
GLOBAL_GACHA_ID_ALIAS = {
    3017: 3023,    # Molly (202002)
    103006: 3006,  # Millia (302003)
}


# Per-player draw lock (pola utils/shop_state.purchase_lock dan
# utils/treasure_box.player_box_lock; OpenField: e.lockPlayer(pid)).
# Satu pemain, satu draw / full-pick / pilih-UP yang berjalan: biaya, pity
# dan riwayat dibaca-diubah-tulis di dalam satu lock, jadi dua draw
# bersamaan tidak saling menimpa. BUKAN item_mgr.player_lock: lock itu
# dipakai ulang di dalam grant_* (threading.Lock biasa) sehingga membungkus
# _draw dengannya akan deadlock.
_draw_locks = {}


def gacha_draw_lock(player_id):
    """Lock gacha per pemain (draw, full pick, pilih UP/pool)."""
    return _draw_locks.setdefault(player_id, threading.Lock())


def _log_gacha(session, req, pool_id, pool_found, status):
    """Satu baris log per percobaan pull gacha."""
    logger.info(
        "Gacha player=%s gacha_id=%s is_single=%s pool_id=%s pool_found=%s status=%s",
        session.player_id,
        req.gacha_id,
        req.is_single,
        pool_id,
        pool_found,
        status,
    )


@packet_handler(MsgId.GachaReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GachaReq()
        req.ParseFromString(data)

        # Serialkan draw pemain yang sama (lock dilepas otomatis).
        with gacha_draw_lock(session.player_id):
            with achieve_track.batch(session):
                self._draw(session, req, packet_id)

    def _guaranteed_pick(self, session, gacha_id, rewards_gt):
        # Guarantee honours the player's chosen UP character: the choice is
        # saved by OptionalUpPoolItem in KV "gacha_optional_up" (key =
        # str(gacha_id), value = pickle {"item_id", "pool_id"}). If the
        # chosen item is in the guarantee pool, give it instead of a random
        # pick. Anything else (no choice, unreadable data, choice not in
        # the pool) falls back to the old random pick. The choice is kept
        # (not cleared) so the next guarantee gives the same chosen
        # character until the player changes it.
        # NOTE: pool_id simpanan TIDAK divalidasi di sini — nilai 500
        # (optional_pool_i_d banner 2000, dipakai test-gacha-up.py) sah
        # padahal bukan free_gacha_pool_i_d banner itu; yang dijaga adalah
        # item_id harus ada di guarantee pool.
        try:
            raw = db.get_kv(session.player_id, "gacha_optional_up", str(gacha_id))
        except Exception:
            raw = None
        if raw:
            try:
                choice = pickle.loads(raw)
            except Exception:
                choice = None
            if isinstance(choice, dict):
                item_id = choice.get("item_id")
                if isinstance(item_id, int) and item_id in rewards_gt:
                    return item_id
        return random.choice(rewards_gt)

    def _draw(self, session, req, packet_id):

        rsp = GachaRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.info.gacha_id = req.gacha_id
        # Resolve a known global banner ID to its CN banner before any
        # data lookup. Unmapped IDs pass through unchanged, so 1000 /
        # 2000 / 4000 and the rerun text_i_d fallback are untouched.
        _gacha_id = GLOBAL_GACHA_ID_ALIAS.get(req.gacha_id, req.gacha_id)
        rsp.info.gacha_times = 1 if req.is_single else 10
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        gt = db.get_gacha_guarantee(session.player_id, req.gacha_id)
        _gt_cap = next(
            (
                int(e.get("max_times") or 70)
                for e in res["Gacha"]["info"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == _gacha_id
            ),
            70,
        )
        _pool_found = False
        # Rerun banner (103xxx/203xxx) has no pool of its own: fall back to its
        # base banner id via text_i_d in info (e.g. 103005 -> 3000, 203015 -> 3004).
        _pool_id = _gacha_id
        _pool_ids = {
            e.get("i_d")
            for e in res["Gacha"]["pool"]["datas"]
            if isinstance(e, dict)
        }
        if _pool_id not in _pool_ids:
            _base_id = next(
                (
                    int(e.get("text_i_d") or 0)
                    for e in res["Gacha"]["info"]["datas"]
                    if isinstance(e, dict) and e.get("i_d") == _gacha_id
                ),
                0,
            )
            if _base_id and _base_id in _pool_ids:
                _pool_id = _base_id
        for i in res["Gacha"]["pool"]["datas"]:
            if i["i_d"] == _pool_id:
                _pool_found = True
                pools = []
                for i2 in i["items"]:
                    pools.append(i2["free_gacha_pool_i_d"])
                rewards = []
                rewards_gt = []
                gt_pool = 0
                for i2 in res["Gacha"]["info"]["datas"]:
                    if i2["i_d"] == _gacha_id:
                        # 单抽走 consume_item1(招募券), 十连走 consume_item2(星石)
                        # AUDIT BIAYA 2026-12-04 (tidak-terbukti overcharge,
                        # rumus TIDAK diubah): di Gacha.json method1_count=1
                        # dan consume_item1_num=1 di SEMUA 51 baris info, jadi
                        # method1_count*consume_item1_num == consume_item1_num.
                        # OpenField gachaDrawCost memakai num langsung sebagai
                        # total sekali request ("不再按抽取次数相乘"); cabang
                        # 十连 di bawah juga memakai num langsung (banner 1000:
                        # 十连=8, bukan 10x8; 4000: 3600, cocok screenshot
                        # tester "Recruit x10 X3600"). Bila data baru membawa
                        # method1_count>1, rumus ini jadi overcharge — audit
                        # ulang sebelum banner seperti itu tayang.
                        if req.is_single:
                            cost_id = i2.get("consume_item1_i_d", 0)
                            cost_num = int(i2.get("method1_count", 0) or 0) * int(
                                i2.get("consume_item1_num", 1) or 1
                            )
                        else:
                            cost_id = i2.get("consume_item2_i_d", 0)
                            cost_num = int(i2.get("consume_item2_num", 0) or 0)
                        if not cost_id or cost_num <= 0:
                            break
                        consume_b = db.get_item_detail(session.player_id, cost_id)
                        if not consume_b:
                            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                            _log_gacha(session, req, _pool_id, _pool_found, rsp.status)
                            session.send(MsgId.GachaRsp, rsp, packet_id)
                            return
                        item = rsp1.items.add()
                        item.ParseFromString(consume_b)
                        item.main_item.base_item.num -= cost_num
                        if item.main_item.base_item.num < 0:
                            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                            _log_gacha(session, req, _pool_id, _pool_found, rsp.status)
                            session.send(MsgId.GachaRsp, rsp, packet_id)
                            return
                        db.set_item_detail(
                            session.player_id,
                            item.SerializeToString(),
                            item.main_item.item_id,
                        )
                        gt_pool = i2.get("big_guarantee_pool_i_d", 0)
                        break
                for i2 in res["Gacha"]["reward_pool"]["datas"]:
                    if i2["i_d"] in pools:
                        for i3 in i2["items"]:
                            rewards.append(i3["item_i_d"])
                    if i2["i_d"] == gt_pool:
                        for i3 in i2["items"]:
                            rewards_gt.append(i3["item_i_d"])
        if not _pool_found or not rewards:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_gacha(session, req, _pool_id, _pool_found, rsp.status)
            session.send(MsgId.GachaRsp, rsp, packet_id)
            return
        for _ in range(10):
            if rewards_gt and gt + 1 >= _gt_cap:
                r = self._guaranteed_pick(session, req.gacha_id, rewards_gt)
                gt = 0
            else:
                r = random.choice(rewards)
                gt += 1
            if (
                not Config.SKIP_QUESTS
                and req.gacha_id == 2000
                and req.is_single
                and db.get_total_gacha_num(session.player_id, 2000) == 0
            ):
                r = 102001
            c = False
            for i in res["Character"]["character"]["datas"]:
                if i["i_d"] == r:
                    item = rsp.items.add()
                    # 重复角色自动转换为碎片(repeat_item_i_d)
                    dup = item_mgr.grant_character(
                        session.player_id, r, item, pack_notice=rsp1
                    )
                    if not dup:
                        extra = ItemDetail()
                        make_item(107, 500, session.player_id, extra)
                        item.extras.add().CopyFrom(extra.main_item)
                        item_mgr.grant_items(
                            session.player_id,
                            [(107, 500)],
                            pack_notice=rsp1,
                            session=session,
                        )
                        for i2 in res["Item"]["item"]["datas"]:
                            if i2["i_d"] == item.main_item.item_id:
                                item.extra_quality = i2.get("quality", 0)
                                break
                    c = True
                    break
            if not c:
                # Hadiah gacha (senjata/armor) selalu Lv.1: tanpa level
                # eksplisit, make_item me-roll grup properti + level acak
                # 1-101 (Rota Featured: Apple Lv.92, Sylvan Lv.99, 1 Des
                # 2026). Senjata gacha di game original Lv.1 lalu dinaikkan
                # pemain. Param ini diabaikan make_item untuk tag selain
                # senjata/armor (poster/fashion/dye/dll).
                item_mgr.grant_single_item(
                    session.player_id,
                    r,
                    num=1,
                    rsp_items=rsp.items,
                    pack_notice=rsp1,
                    equipment_level=1,
                )
            else:
                rsp1.items.add().CopyFrom(item)
            db.add_gacha_record(session.player_id, req.gacha_id, r)
            if req.is_single:
                break
        db.set_gacha_guarantee(session.player_id, req.gacha_id, gt)

        if gt_pool:
            rsp.info.guarantee = max(0, _gt_cap - gt)
        # Urutan tampil hasil (upstream 3a166cc "修复招募结果排序"): client
        # menandai item per tipe/kualitas lalu membacanya berurutan, jadi
        # hasil diurutkan dulu — tag utama (Fashion bila ada, kalau tidak
        # Card) lalu kualitas tertinggi dulu. Riwayat draw (db) TIDAK
        # diurutkan ulang: yang disimpan tetap urutan draw sebenarnya.
        _first_tag = (
            EBagItemTag.EBagItemTag_Fashion
            if any(
                item.main_item.item_tag == EBagItemTag.EBagItemTag_Fashion
                for item in rsp.items
            )
            else EBagItemTag.EBagItemTag_Card
        )
        _ordered = sorted(
            rsp.items,
            key=lambda item: (
                item.main_item.item_tag == _first_tag,
                item.extra_quality,
            ),
            reverse=True,
        )
        del rsp.items[:]
        rsp.items.extend(_ordered)
        _log_gacha(session, req, _pool_id, _pool_found, rsp.status)
        session.send(MsgId.GachaRsp, rsp, packet_id)
        session.send(MsgId.PackNotice, rsp1, 0)
        achieve_track.report(session, "gacha", amount=1 if req.is_single else 10)
