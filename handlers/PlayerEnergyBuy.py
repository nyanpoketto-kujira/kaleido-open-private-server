import logging

from config import Config
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    PlayerEnergyBuyReq,
    PlayerEnergyBuyRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils.pb_create import make_item
from utils import refresh
from utils import achieve_track

logger = logging.getLogger(__name__)


def _log_energy_buy(session, times, currency_id, cost, have_102, have_108, topup_108, status):
    """Satu baris log per percobaan beli Energy, termasuk early-return
    (FULL / ITEM_NOT_ENOUGH) — sebelumnya kegagalan tidak meninggalkan
    jejak sama sekali."""
    logger.info(
        "PlayerEnergyBuy player=%s times=%s currency_id=%s cost=%s "
        "have_102=%s have_108=%s topup_108=%s status=%s",
        session.player_id,
        times,
        currency_id,
        cost,
        have_102,
        have_108,
        topup_108,
        status,
    )


@packet_handler(MsgId.PlayerEnergyBuyReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlayerEnergyBuyReq()
        req.ParseFromString(data)

        rsp = PlayerEnergyBuyRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 当日购买次数持久化(kv ns=buy, 按天 key 自然过期)
        day = str(refresh.day_index())
        buy_key = f"energy:{day}"
        times = int(db.get_kv(session.player_id, "buy", buy_key, 0) or 0)

        # 精力上限按玩家等级查 Level.player_level.player_energy(50级=800)
        energy_max = Config.ENERGY_MAX_FALLBACK
        row = db.get_players_info(session.player_id, "level")
        if row:
            level = row[0]
            for e in res.get("Level", {}).get("player_level", {}).get("datas") or ():
                if e.get("i_d") == level:
                    energy_max = e.get("player_energy", Config.ENERGY_MAX_FALLBACK)
                    break

        # 档位先读 (纯读配置, 无副作用): 满精力分支的日志也需要 currency/cost
        currency_id, cost, add = Config.PLAYER_ENERGY_BUY_FALLBACK_TIER
        for e in res.get("GlobalConfig", {}).get("config", {}).get("datas") or ():
            if e.get("key") == "Player_Energy_Buy_Times":
                values = e.get("values") or ()
                if values:
                    parts = values[min(times, len(values) - 1)].split(":")
                    if len(parts) == 3:
                        currency_id, cost, add = (
                            int(parts[0]),
                            int(parts[1]),
                            int(parts[2]),
                        )
                break

        # 先读精力, 已满时不扣星石直接失败(无精力已满专用错误码, 用 FAIL)
        if item_mgr.get_num(session.player_id, Config.ENERGY_ITEM_ID) >= energy_max:
            rsp.status = StatusCode.StatusCode_FAIL
            rsp.energy_buy_num = times
            _log_energy_buy(
                session,
                times,
                currency_id,
                cost,
                item_mgr.get_num(session.player_id, 102),
                item_mgr.get_num(session.player_id, 108),
                0,
                rsp.status,
            )
            session.send(MsgId.PlayerEnergyBuyRsp, rsp, packet_id)  # 1053,1054
            return

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        # 使用菱石补齐星石 (top-up 1:1, pola ShopBuy): bila Starstone (102)
        # kurang dari harga, tutup kekurangan dari Rhombite (108) SEBELUM
        # penagihan apa pun. Seluruh baca–potong dalam satu player_lock agar
        # atomik: consume_items memakai lock yang sama dan tidak reentrant,
        # jadi penagihan 102 dilakukan manual di sini (seperti ShopBuy),
        # bukan lewat consume_items. Gagal = tanpa potongan apa pun.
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
            _detail_108 = ItemDetail()
            _raw_108 = db.get_item_detail(session.player_id, 108)
            if _raw_108:
                _detail_108.ParseFromString(_raw_108)
            else:
                make_item(108, 0, session.player_id, _detail_108)
            _have_108 = _detail_108.main_item.base_item.num
            if currency_id == 102 and _have_102 < cost:
                _short = cost - _have_102
                if _have_108 >= _short:
                    _topup_108 = _short
                    _detail_108.main_item.base_item.num -= _topup_108
                    db.set_item_detail(
                        session.player_id,
                        _detail_108.SerializeToString(),
                        108,
                        None,
                    )
                    rsp1.items.add().CopyFrom(_detail_108)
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
                rsp1.items.add().CopyFrom(_detail_102)
                _charged = True

        if not _charged:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            rsp.energy_buy_num = times
            _log_energy_buy(
                session,
                times,
                currency_id,
                cost,
                _have_102,
                _have_108,
                _topup_108,
                rsp.status,
            )
            session.send(MsgId.PlayerEnergyBuyRsp, rsp, packet_id)  # 1053,1054
            return

        # 增加精力(按等级上限封顶, 封顶发放走 player_lock 后直读 db)
        with item_mgr.player_lock(session.player_id):
            item = ItemDetail()
            item_b = db.get_item_detail(session.player_id, Config.ENERGY_ITEM_ID)
            if item_b:
                item.ParseFromString(item_b)
            else:
                make_item(Config.ENERGY_ITEM_ID, 0, session.player_id, item)
            item.main_item.base_item.num = min(
                item.main_item.base_item.num + add, energy_max
            )
            db.set_item_detail(
                session.player_id, item.SerializeToString(), Config.ENERGY_ITEM_ID, None
            )
        rsp.items.add().CopyFrom(item)
        rsp1.items.add().CopyFrom(item)

        rsp.energy_buy_num = db.incr_kv(session.player_id, "buy", buy_key, 1)

        achieve_track.report(session, "energy_restore")

        _log_energy_buy(
            session,
            times,
            currency_id,
            cost,
            _have_102,
            _have_108,
            _topup_108,
            rsp.status,
        )
        session.send(MsgId.PlayerEnergyBuyRsp, rsp, packet_id)  # 购买精力 1053 1054
        session.send(MsgId.PackNotice, rsp1, 0)
