import logging
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    SendActionReq,
    SendActionRsp,
    SendActionNotice,
    SendMultipleActionNotice,
    StatusCode,
)
from server.scene_data import get_session, up_action

from utils import action_mgr
from utils import player_action_state
from utils.res_loader import res
from utils import achieve_track

logger = logging.getLogger(__name__)


def _is_learned(player_id, action_id) -> bool:
    """该动作是否在有效期内被学习过(kv ns=actions)"""
    return action_mgr.is_learned(player_id, action_id)


@packet_handler(MsgId.SendActionReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SendActionReq()
        req.ParseFromString(data)

        # 动作须在 Action.action_info 配置内: 校验先于广播,
        # 非法动作不得污染同频道(原实现先广播后校验)
        _actions = {
            a["i_d"]
            for a in res.get("Action", {}).get("action_info", {}).get("datas", [])
        }
        rsp = SendActionRsp()
        if req.action_id and _actions and req.action_id not in _actions:
            logger.info(
                "SendAction CFG player=%s action_id=%s",
                session.player_id,
                req.action_id,
            )
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.SendActionRsp, rsp, packet_id)
            return

        # Catat action yang sedang berjalan (per pemain) supaya handler tool
        # bisa menolak pemakaian tool selama action — server tidak punya
        # pesan "action selesai" dari client, jadi state kedaluwarsa
        # otomatis lewat TTL, lihat utils/player_action_state.py.
        # action_id 0 = batalkan action (bersihkan state).
        if req.action_id:
            player_action_state.mark_action_started(
                session.player_id, req.action_id
            )
        else:
            player_action_state.clear_action(session.player_id)
        logger.info(
            "SendAction player=%s action_id=%s",
            session.player_id,
            req.action_id,
        )

        tmp = SendActionNotice()
        tmp.status = StatusCode.StatusCode_OK
        tmp.action_id = req.action_id
        tmp.from_player_id = session.player_id
        tmp.from_player_name = session.player_name
        # 已通过 ActionStudy 学习且未过期的动作标记为 is_study
        tmp.is_study = _is_learned(session.player_id, req.action_id)

        # 双人动作邀请: 按 starter 动作匹配 Expression.multiplayer_expression;
        # 不匹配 = 单人动作, 行为不变。multiple_need_count 须在 up_action
        # 入队前填好, 否则 notice_sync 消费端可能先序列化旧值。
        _multi_row = next(
            (
                e
                for e in res.get("Expression", {})
                .get("multiplayer_expression", {})
                .get("datas", [])
                if isinstance(e, dict)
                and e.get("starter_play_action_i_d") == req.action_id
            ),
            None,
        )
        if _multi_row is not None:
            tmp.multiple_need_count = int(_multi_row.get("player_number", 2))

        rsp.status = StatusCode.StatusCode_OK
        session.send(MsgId.SendActionRsp, rsp, packet_id)
        achieve_track.report(session, "social_action", match=req.action_id)
        up_action(
            session.scene_id,
            session.channel_id,
            tmp,
        )

        # 双人动作邀请 (1976): 不能走 up_action, 该队列的消费端
        # (notice_sync) 硬编码按 SendActionNotice 发送, 见 MPBeaconAction.py;
        # 直接向同场景同频道、距离内的其他玩家发送。
        if _multi_row is not None:
            _invite = SendMultipleActionNotice()
            _invite.status = StatusCode.StatusCode_OK
            _invite.action_id = req.action_id
            _invite.from_player_id = session.player_id
            _invite.end_time = int(time.time() * 1000) + 30000

            def _dist2(a, b):
                return (a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2

            _max_dist = float(_multi_row.get("requester_play_distance", 0) or 0)
            for _other in get_session():
                if _other is session:
                    continue
                if (
                    _other.scene_id != session.scene_id
                    or _other.channel_id != session.channel_id
                ):
                    continue
                if _max_dist > 0 and _dist2(_other.pos, session.pos) > _max_dist**2:
                    continue
                _other.send(MsgId.SendMultipleActionNotice, _invite, 0)  # 1976
