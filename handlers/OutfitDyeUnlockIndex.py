from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    OutfitDyeUnlockIndexReq,
    OutfitDyeUnlockIndexRsp,
    StatusCode,
    ItemDetail,
    PackNotice,
)

import utils.db as db
from utils import item_mgr
from utils.pb_create import make_item

import logging

logger = logging.getLogger(__name__)

"""
# 解锁时装染色方案槽位 1645 1646
解锁状态持久化在时装 ItemDetail.main_item.outfit.dye_schemes[index].is_un_lock
(OutFitDyeSave 对 dye_schemes 按下标访问, 这里保持同样的下标语义)
"""


@packet_handler(MsgId.OutfitDyeUnlockIndexReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutfitDyeUnlockIndexReq()
        req.ParseFromString(data)

        rsp = OutfitDyeUnlockIndexRsp()

        if req.index >= Config.MAX_DYE_SCHEME_NUM:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.OutfitDyeUnlockIndexRsp, rsp, packet_id)
            return

        if not req.outfit_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.OutfitDyeUnlockIndexRsp, rsp, packet_id)
            return
        item_b = db.get_item_detail(session.player_id, req.outfit_id)
        if not item_b:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            session.send(MsgId.OutfitDyeUnlockIndexRsp, rsp, packet_id)
            return

        outfit = ItemDetail()
        outfit.ParseFromString(item_b)
        schemes = outfit.main_item.outfit.dye_schemes
        while len(schemes) <= req.index:
            scheme = schemes.add()
            scheme.scheme_index = len(schemes) - 1
        schemes[req.index].is_un_lock = True
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        # 使用菱石补齐星石 (top-up 1:1, pola rhombite/ShopBuy): bila
        # Starstone (102) kurang dari harga, tutup kekurangan dari
        # Rhombite (108) SEBELUM penagihan apa pun. Seluruh baca–potong
        # dalam satu player_lock agar atomik: consume_items memakai lock
        # yang sama dan tidak reentrant, jadi penagihan dilakukan manual
        # di sini, bukan lewat consume_items. Gagal = tanpa potongan apa pun.
        _have_102 = 0
        _have_108 = 0
        _topup_108 = 0
        _charged = False
        with item_mgr.player_lock(session.player_id):
            _detail_102 = ItemDetail()
            _raw_102 = db.get_item_detail(session.player_id, 102)
            if _raw_102:
                _detail_102.ParseFromString(_raw_102)
            else:
                make_item(102, 0, session.player_id, _detail_102)
            _have_102 = _detail_102.main_item.base_item.num
            _detail_108 = ItemDetail()
            _raw_108 = db.get_item_detail(session.player_id, 108)
            if _raw_108:
                _detail_108.ParseFromString(_raw_108)
            else:
                make_item(108, 0, session.player_id, _detail_108)
            _have_108 = _detail_108.main_item.base_item.num
            if _have_102 < 100 and _have_108 >= 100 - _have_102:
                _topup_108 = 100 - _have_102
                _detail_108.main_item.base_item.num -= _topup_108
                db.set_item_detail(
                    session.player_id,
                    _detail_108.SerializeToString(),
                    108,
                )
                pack.items.add().CopyFrom(_detail_108)
            if _have_102 + _topup_108 >= 100:
                _detail_102.main_item.base_item.num = _have_102 + _topup_108 - 100
                db.set_item_detail(
                    session.player_id,
                    _detail_102.SerializeToString(),
                    102,
                )
                pack.items.add().CopyFrom(_detail_102)
                _charged = True
        if not _charged:
            logger.warning(
                "OutfitDyeUnlockIndex consume_items failed player=%s item_id=%s need=%s have=%s",
                session.player_id,
                102,
                100,
                _have_102,
            )
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.OutfitDyeUnlockIndexRsp, rsp, packet_id)  # 1645,1646
            return
        db.set_item_detail(session.player_id, outfit.SerializeToString(), req.outfit_id)
        pack.items.add().CopyFrom(outfit)

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.OutfitDyeUnlockIndexRsp, rsp, packet_id)  # 1645,1646
        session.send(MsgId.PackNotice, pack, 0)
