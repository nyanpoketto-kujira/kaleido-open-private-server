import logging

from config import Config
from utils import achieve_track

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import ItemSweepReq, ItemSweepRsp, StatusCode, PackNotice, ItemDetail

import utils.db as db
from utils.res_loader import res
from utils import item_mgr
from utils.pb_create import make_item


logger = logging.getLogger(__name__)

# 102 = starstone (星石); 108 = rhombite (菱石) — JANGAN tertukar.
STARSTONE_ITEM_ID = 102
RHOMBITE_ITEM_ID = 108


def _log_item_sweep(session, req, vitality_cost, starstone_cost, status, have_102=0, have_108=0, topup_108=0):
    """Satu baris log per percobaan ItemSweep.

    starstone_cost = harga starstone (102) pada jalur starstone, 0 pada
    jalur vitality. Proto ItemSweepRsp tidak punya field harga
    (hanya status + rewards; ItemDetail/ItemInfo/BaseItem juga tidak
    punya field harga — dicek di proto/net.proto 1 Des 2026), jadi
    harga starstone dicatat di log ini; client sudah menampilkan harga
    dari QuickObtaining.json lokalnya.
    have_102 / have_108 / topup_108 = saldo 102, saldo 108, dan
    besar top-up 108 pada jalur starstone (0 pada jalur lain) —
    mengikuti _log_buy_exp di ActivityBattlePassBuyExp.
    """
    logger.info(
        "ItemSweep player=%s item_id=%s count=%s is_sweep=%s vitality=%s "
        "starstone=%s have_102=%s have_108=%s topup_108=%s status=%s",
        session.player_id,
        req.item_id,
        req.count,
        req.is_sweep,
        vitality_cost,
        starstone_cost,
        have_102,
        have_108,
        topup_108,
        status,
    )


def _quick_cfg(item_id, player_level):
    """QuickObtaining.json quick_obtaining: 按物品 id 查速刷条目,
    quick_obtaining_item 按 player_level 分档, 取 <= 玩家等级的最高档。
    返回 {"num": 单次获得数量, "need_vitality": 单次体力消耗,
    "need_specialcurrency": 单次星石消耗} 或 None。"""
    for e in res.get("QuickObtaining", {}).get("quick_obtaining", {}).get("datas", ()):
        if e.get("i_d") != item_id:
            continue
        picked = None
        for g in e.get("quick_obtaining_item", ()):
            lv = g.get("player_level", 1)
            if lv <= player_level and (
                picked is None or lv > picked.get("player_level", 1)
            ):
                picked = g
        if picked is None and e.get("quick_obtaining_item"):
            picked = e["quick_obtaining_item"][0]  # 低于最低档时按最低档
        return picked
    return None


@packet_handler(MsgId.ItemSweepReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ItemSweepReq()
        req.ParseFromString(data)

        rsp = ItemSweepRsp()
        rsp.status = StatusCode.StatusCode_OK

        count = req.count
        if not req.item_id or count <= 0:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            _log_item_sweep(session, req, 0, 0, rsp.status)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return

        player_level = db.get_players_info(session.player_id, "level")[0]
        cfg = _quick_cfg(req.item_id, player_level)
        if not cfg:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_item_sweep(session, req, 0, 0, rsp.status)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return

        per_round = cfg.get("num", 0)
        if not per_round or count % per_round:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            _log_item_sweep(session, req, 0, 0, rsp.status)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return
        rounds = count // per_round
        gain = count
        # Cabang biaya (keputusan nyanpo 6 Des 2026, opsi A2 — MENGGANTIKAN
        # keputusan parent 1 Des 2026 yang selalu menagih starstone bila
        # need_specialcurrency > 0): Quick Obtain harusnya menagih STAMINA
        # (vitality, item Config.VITALITY_ITEM_ID = 10) seperti yang
        # ditampilkan client (need_vitality). Bila saldo vitality cukup
        # untuk seluruh biaya -> pakai vitality. Bila kurang -> fallback
        # ke starstone (102 dulu, kekurangan dari 108 rhombite 1:1,
        # mekanisme top-up atomik yang sudah live sejak ke-14). Keduanya
        # kurang -> ITEM_NOT_ENOUGH.
        # Catatan data (dicek 1 Des 2026): SEMUA 24 item QuickObtaining
        # punya need_specialcurrency > 0 di semua tier, jadi sebelum A2
        # jalur vitality tidak pernah tercapai.
        # Catatan proto: ItemSweepReq/Rsp tidak punya field mode untuk
        # membedakan tombol Quick Obtain vs tombol starstone — ini
        # kebijakan server; client menghitung biaya dari
        # QuickObtaining.json lokalnya, jadi bila fallback starstone yang
        # terpakai, tampilan biaya di client (stamina) bisa mismatch
        # dengan tagihan server (starstone) — dicatat di log per
        # percobaan (_log_item_sweep).
        _vit_cost = cfg.get("need_vitality", 0) * rounds
        _stone_cost = cfg.get("need_specialcurrency", 0) * rounds
        if _vit_cost and _stone_cost:
            # Dua-duanya berharga: vitality dulu bila saldo item 10
            # cukup. Saldo dibaca di luar lock; consume_items di bawah
            # memeriksa ulang secara atomik (all-or-nothing) di dalam
            # player_lock — bila saldo berubah di antara baca dan potong,
            # consume gagal -> ITEM_NOT_ENOUGH (aman: tanpa potongan
            # apa pun, dan tidak ada tagihan yang salah).
            _vit_detail = ItemDetail()
            _raw_vit = db.get_item_detail(session.player_id, Config.VITALITY_ITEM_ID)
            if _raw_vit:
                _vit_detail.ParseFromString(_raw_vit)
            else:
                make_item(Config.VITALITY_ITEM_ID, 0, session.player_id, _vit_detail)
            _use_vitality = _vit_detail.main_item.base_item.num >= _vit_cost
        elif _stone_cost:
            _use_vitality = False
        else:
            _use_vitality = True
        if _use_vitality:
            vitality_cost, starstone_cost = _vit_cost, 0
            gain_exp = vitality_cost * Config.EXP_PER_VITALITY
        else:
            vitality_cost, starstone_cost = 0, _stone_cost
            gain_exp = 0  # pembelian starstone tidak memberi EXP sweep

        if not req.is_sweep:
            # 预览: 只返回将要获得的物品, 不扣体力不入库
            tmp = rsp.rewards.add()
            tmp.main_item.item_id = req.item_id
            tmp.main_item.base_item.item_id = req.item_id
            tmp.main_item.base_item.num = gain
            _log_item_sweep(session, req, vitality_cost, starstone_cost, rsp.status)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return

        notice = PackNotice()
        notice.status = StatusCode.StatusCode_OK
        _have_102 = 0
        _have_108 = 0
        _topup_108 = 0
        if starstone_cost:
            # Jalur starstone (102): tagih sesuai need_specialcurrency.
            # Top-up 108 (rhombite) 1:1 — pola sama dengan
            # ActivityBattlePassBuyExp / PlayerVitalityBuy / OutFitDyeSave:
            # 102 dulu; bila kurang, tutup kekurangan dari 108 (tawaran
            # client "Use 100 Rhombite to make up the difference?").
            # Seluruh baca-potong dalam satu player_lock agar atomik;
            # gagal = tanpa potongan apa pun.
            _charged = False
            with item_mgr.player_lock(session.player_id):
                _detail_102 = ItemDetail()
                _raw_102 = db.get_item_detail(session.player_id, STARSTONE_ITEM_ID)
                if _raw_102:
                    _detail_102.ParseFromString(_raw_102)
                else:
                    make_item(STARSTONE_ITEM_ID, 0, session.player_id, _detail_102)
                _have_102 = _detail_102.main_item.base_item.num
                _detail_108 = ItemDetail()
                _raw_108 = db.get_item_detail(session.player_id, RHOMBITE_ITEM_ID)
                if _raw_108:
                    _detail_108.ParseFromString(_raw_108)
                else:
                    make_item(RHOMBITE_ITEM_ID, 0, session.player_id, _detail_108)
                _have_108 = _detail_108.main_item.base_item.num
                if _have_102 < starstone_cost and _have_108 >= starstone_cost - _have_102:
                    _topup_108 = starstone_cost - _have_102
                    _detail_108.main_item.base_item.num -= _topup_108
                    db.set_item_detail(
                        session.player_id,
                        _detail_108.SerializeToString(),
                        RHOMBITE_ITEM_ID,
                        None,
                    )
                    notice.items.add().CopyFrom(_detail_108)
                if _have_102 + _topup_108 >= starstone_cost:
                    _detail_102.main_item.base_item.num = (
                        _have_102 + _topup_108 - starstone_cost
                    )
                    db.set_item_detail(
                        session.player_id,
                        _detail_102.SerializeToString(),
                        STARSTONE_ITEM_ID,
                        None,
                    )
                    notice.items.add().CopyFrom(_detail_102)
                    _charged = True
            if not _charged:
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                _log_item_sweep(session, req, vitality_cost, starstone_cost, rsp.status, _have_102, _have_108, _topup_108)
                session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
                return
        elif vitality_cost and not item_mgr.consume_items(
            session.player_id,
            [(Config.VITALITY_ITEM_ID, vitality_cost)],
            pack_notice=notice,
            session=session,
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            _log_item_sweep(session, req, vitality_cost, starstone_cost, rsp.status)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            return
        reward_list = [(req.item_id, gain)]
        if gain_exp > 0:
            reward_list.append((1, gain_exp))

        with achieve_track.batch(session):
            item_mgr.grant_items(
                session.player_id,
                reward_list,
                rsp_items=rsp.rewards,
                pack_notice=notice,
                session=session,
            )
            _log_item_sweep(session, req, vitality_cost, starstone_cost, rsp.status, _have_102, _have_108, _topup_108)
            session.send(MsgId.ItemSweepRsp, rsp, packet_id)  # 1355,1356
            if len(notice.items):
                session.send(MsgId.PackNotice, notice, 0)  # 1400
