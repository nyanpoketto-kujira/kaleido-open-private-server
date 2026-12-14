import logging

from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActivityBattlePassBuyExpReq,
    ActivityBattlePassBuyExpRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr
from utils.pb_create import make_item
from utils.res_loader import res

logger = logging.getLogger(__name__)


def _buy_exp_cfg():
    for e in res.get("GlobalConfig", {}).get("config", {}).get("datas", ()) or ():
        if e.get("key") == "BattlePass_BuyExp_Currency":
            values = e.get("values") or ()
            if values:
                parts = values[0].split(":")
                if len(parts) == 3 and all(p.strip().isdigit() for p in parts):
                    cur, cost, exp = parts
                    return int(cur), int(cost), int(exp)
                return Config.ACTIVITY_BATTLE_PASS_BUY_EXP_FALLBACK_BUY
    return Config.ACTIVITY_BATTLE_PASS_BUY_EXP_FALLBACK_BUY


def _log_buy_exp(session, req, cost, have_102, have_108, topup_108, status):
    """Satu baris log per percobaan Level Up battle pass, termasuk gagal
    (ITEM_NOT_ENOUGH) — sebelumnya handler ini tidak pernah log apa pun."""
    logger.info(
        "ActivityBattlePassBuyExp player=%s bp_id=%s cost=%s "
        "have_102=%s have_108=%s topup_108=%s status=%s",
        session.player_id,
        req.activity_battle_pass_id,
        cost,
        have_102,
        have_108,
        topup_108,
        status,
    )


@packet_handler(MsgId.ActivityBattlePassBuyExpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActivityBattlePassBuyExpReq()
        req.ParseFromString(data)

        rsp = ActivityBattlePassBuyExpRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.activity_battle_pass_id = req.activity_battle_pass_id

        currency_id, cost, add_exp = _buy_exp_cfg()

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK

        # 扣购买货币: Starstone (102) dulu; bila kurang, tutup kekurangan
        # dari Rhombite (108) 1:1 — tawaran client "Use 50 Rhombite to make
        # up the difference". Pola sama dengan PlayerVitalityBuy /
        # OutFitDyeSave (dan ShopBuy): seluruh baca-potong dalam satu
        # player_lock agar atomik; gagal = tanpa potongan apa pun.
        _have_102 = 0
        _have_108 = 0
        _topup_108 = 0
        _charged = False
        with item_mgr.player_lock(session.player_id):
            _detail_102 = ItemDetail()
            _raw_102 = db.get_item_detail(session.player_id, currency_id)
            if _raw_102:
                _detail_102.ParseFromString(_raw_102)
            else:
                make_item(currency_id, 0, session.player_id, _detail_102)
            _have_102 = _detail_102.main_item.base_item.num
            if currency_id == 102:
                _detail_108 = ItemDetail()
                _raw_108 = db.get_item_detail(session.player_id, 108)
                if _raw_108:
                    _detail_108.ParseFromString(_raw_108)
                else:
                    make_item(108, 0, session.player_id, _detail_108)
                _have_108 = _detail_108.main_item.base_item.num
                if _have_102 < cost and _have_108 >= cost - _have_102:
                    _topup_108 = cost - _have_102
                    _detail_108.main_item.base_item.num -= _topup_108
                    db.set_item_detail(
                        session.player_id,
                        _detail_108.SerializeToString(),
                        108,
                        None,
                    )
                    pack.items.add().CopyFrom(_detail_108)
            if _have_102 + _topup_108 >= cost:
                _detail_102.main_item.base_item.num = (
                    _have_102 + _topup_108 - cost
                )
                db.set_item_detail(
                    session.player_id,
                    _detail_102.SerializeToString(),
                    currency_id,
                    None,
                )
                pack.items.add().CopyFrom(_detail_102)
                _charged = True

        if not _charged:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            _log_buy_exp(
                session, req, cost, _have_102, _have_108, _topup_108, rsp.status
            )
            session.send(MsgId.ActivityBattlePassBuyExpRsp, rsp, packet_id)  # 2131,2132
            return

        # BattlePass.battle_pass.battle_pass_level_ups 各级 exp 均为 1000,
        # 与 Config.BP_EXP_PER_LEVEL 一致; 战令经验持久化到 player_kv
        lv, total, cur = db.bp_add_exp(
            session.player_id, req.activity_battle_pass_id, add_exp
        )
        rsp.battle_pass_lv = lv
        rsp.total_exp = total
        rsp.current_exp = cur

        _log_buy_exp(
            session, req, cost, _have_102, _have_108, _topup_108, rsp.status
        )
        session.send(MsgId.ActivityBattlePassBuyExpRsp, rsp, packet_id)  # 2131,2132
        session.send(MsgId.PackNotice, pack, 0)
