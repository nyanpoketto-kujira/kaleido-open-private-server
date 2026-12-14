import logging

from utils import item_mgr

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    TakeOutFurnitureReq,
    TakeOutFurnitureRsp,
    FurnitureDetailsInfo,
    ItemDetail,
    SceneGardenFurnitureRemoveNotice,
    StatusCode,
)
import utils.db as db
from server import scene_data

logger = logging.getLogger(__name__)

"""
# 收回家具 1697 1698
# Retrieve SELALU mengembalikan furniture ke tas (refund unconditional):
# field is_put_in_package (proto kita, field 2) TIDAK PERNAH dikirim client
# official — proto client (player.proto:1369-1371) hanya punya furnitureId = 1 —
# jadi syarat lama `if req.is_put_in_package` selalu False di produksi dan
# setiap Retrieve menghapus row tanpa refund (item hilang permanen).
# Field proto TETAP ada (jangan ubah proto); flag hanya dicatat di log dan
# diabaikan sebagai syarat refund.
# Refund mengisi notice.update_items via grant_items(rsp_items=...) — pola yang
# sama dipakai handler lain untuk field update_items (mis.
# GetCharacterAchievementBadgeAward rsp.update_items) — plus PackNotice otomatis
# dari grant_items(session=...) seperti jalur refund RemoveAll.
# 广播 SceneGardenFurnitureRemoveNotice 给同场景频道玩家
"""


@packet_handler(MsgId.TakeOutFurnitureReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = TakeOutFurnitureReq()
        req.ParseFromString(data)

        rsp = TakeOutFurnitureRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.furniture_id = req.furniture_id

        row = db.get_furniture(
            session.scene_id, session.channel_id, session.player_id, req.furniture_id
        )
        if not row:
            logger.info(
                "TakeOutFurniture ditolak(tidak ada): player=%s scene=%s channel=%s furniture_id=%s",
                session.player_id,
                session.scene_id,
                session.channel_id,
                req.furniture_id,
            )
            rsp.status = StatusCode.StatusCode_FURNITURE_NOT_EXIST
            session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)
            return

        details = FurnitureDetailsInfo()
        details.ParseFromString(row[-1])

        db.del_furniture(
            session.scene_id, session.channel_id, session.player_id, req.furniture_id
        )

        # 归还家具道具: SELALU refund bila row punya furniture_item_id.
        # is_put_in_package diabaikan (lihat header): client official tidak
        # pernah mengirimnya. Bila item id kosong/0: hapus row saja tanpa
        # grant (jangan grant item id 0).
        notice = SceneGardenFurnitureRemoveNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.furniture_id = req.furniture_id
        notice.item_id = details.furniture_item_id
        refunded = False
        if details.furniture_item_id:
            item_mgr.grant_items(
                session.player_id,
                [(details.furniture_item_id, 1)],
                session=session,
                rsp_items=notice.update_items,
            )
            refunded = True

        logger.info(
            "TakeOutFurniture: player=%s scene=%s channel=%s furniture_id=%s item_id=%s refund=%s flag_is_put_in_package=%s",
            session.player_id,
            session.scene_id,
            session.channel_id,
            req.furniture_id,
            details.furniture_item_id,
            refunded,
            req.is_put_in_package,
        )

        session.send(MsgId.TakeOutFurnitureRsp, rsp, packet_id)

        # 场景广播移除
        for s in scene_data.get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.SceneGardenFurnitureRemoveNotice, notice, 0)
