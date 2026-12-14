import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    FurnitureDetailsInfo,
    InterActionPushType,
    SceneInterActionPlayStatusReq,
    SceneInterActionPlayStatusNotice,
    SceneInterActionPlayStatusRsp,
    StatusCode,
)
from server import scene_data as _sd
import utils.db as db

logger = logging.getLogger(__name__)


def _broadcast_interaction(session, req):
    """交互状态同步给同场景频道玩家，包含本人回显。"""

    notice = SceneInterActionPlayStatusNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.action_status.CopyFrom(req.action_status)
    notice.push_type = req.push_type
    notice.player_id = session.player_id
    for s in _sd.get_session():
        if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
            s.send(MsgId.SceneInterActionPlayStatusNotice, notice, 0)


def _update_kept_action_status(session, req):
    """Catat pose/aksi persisten untuk replay 1922 late-join (store di
    scene_data, pola OpenField life_pet_social.go:711-713): hanya
    AddKeepingStatus (2) dengan action id != 0 yang disimpan; RemovingStatus
    (3), push transient (0/1), atau id == 0 menghapus pose yang tersimpan,
    supaya pose basi tidak bocor ke snapshot pemain yang baru join."""
    if (
        req.push_type == InterActionPushType.AddKeepingStatus
        and req.action_status.id != 0
    ):
        _sd.up_kept_action_status(
            session.scene_id,
            session.channel_id,
            session.player_id,
            req.action_status.SerializeToString(),
            req.push_type,
        )
    else:
        _sd.clear_kept_action_status(
            session.scene_id, session.channel_id, session.player_id
        )


@packet_handler(MsgId.SceneInterActionPlayStatusReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneInterActionPlayStatusReq()
        req.ParseFromString(data)

        # Hook kept-status 1922: catat/hapus pose persisten sebelum branch
        # lain, supaya replay late-join punya data (tanpa ini store 1922
        # kosong di produksi).
        _update_kept_action_status(session, req)

        rsp = SceneInterActionPlayStatusRsp()
        rsp.status = StatusCode.StatusCode_OK
        if req.action_status.id not in [7001] or req.push_type in [
            0,
            1,
        ]:
            logger.info(
                "交互状态透传: player=%s channel=%s id=%s push=%s",
                session.player_id,
                session.channel_id,
                req.action_status.id,
                req.push_type,
            )
            session.send(MsgId.SceneInterActionPlayStatusRsp, rsp, packet_id)
            _broadcast_interaction(session, req)
            return
        match req.action_status.id:
            case 7001:  # 放置家具
                if req.push_type == InterActionPushType.AddKeepingStatus:
                    # 拾取家具时不再删除数据库行: 拖动取消/退出装饰模式/
                    # 掉线时家具仍保留在原位, 避免永久丢失.
                    # 放回时 RemovingStatus 会用相同 furniture_id 覆盖写回,
                    # 收回时 TakeOutFurniture 仍能找到该行并正确归还.
                    furniture = db.get_furniture(
                        session.scene_id,
                        session.channel_id,
                        session.player_id,
                        req.action_status.value1,
                    )
                    if furniture:
                        logger.info(
                            "家具拾取(保留原位数据): player=%s scene=%s channel=%s furniture_id=%s",
                            session.player_id,
                            session.scene_id,
                            session.channel_id,
                            req.action_status.value1,
                        )
                    else:
                        logger.info(
                            "家具拾取删除(tidak ditemukan): player=%s scene=%s channel=%s furniture_id=%s",
                            session.player_id,
                            session.scene_id,
                            session.channel_id,
                            req.action_status.value1,
                        )
                if req.push_type == InterActionPushType.RemovingStatus:
                    if req.action_status.value2:
                        tmp = FurnitureDetailsInfo()
                        tmp.furniture_id = req.action_status.value1
                        tmp.furniture_item_id = req.action_status.value2
                        tmp.pos.x = req.action_status.value3
                        tmp.pos.y = req.action_status.value4
                        tmp.pos.z = req.action_status.value5
                        tmp.rotation.y = req.action_status.value6
                        db.set_furniture(
                            session.scene_id,
                            session.channel_id,
                            session.player_id,
                            tmp.furniture_id,
                            tmp.SerializeToString(),
                        )
                        logger.info(
                            "家具放回: player=%s scene=%s channel=%s furniture_id=%s furniture_item_id=%s",
                            session.player_id,
                            session.scene_id,
                            session.channel_id,
                            tmp.furniture_id,
                            tmp.furniture_item_id,
                        )

        session.send(MsgId.SceneInterActionPlayStatusRsp, rsp, packet_id)
        _broadcast_interaction(session, req)
