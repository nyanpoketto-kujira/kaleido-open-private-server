import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import SceneSitVehicleReq, SceneSitVehicleRsp, StatusCode

from utils import player_action_state

logger = logging.getLogger(__name__)


@packet_handler(MsgId.SceneSitVehicleReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneSitVehicleReq()
        req.ParseFromString(data)

        # 参考 SceneSitChair
        rsp = SceneSitVehicleRsp()
        # Naik kendaraan adalah pemakaian tool: tolak bila pemain sedang
        # memainkan action (mis. Skipping Jump lalu tool Vehicle — mobil
        # muncul padahal action masih jalan). State dicatat SendAction dan
        # kedaluwarsa otomatis lewat TTL, lihat
        # utils/player_action_state.py. Turun dari kendaraan (is_sit=False)
        # selalu diizinkan supaya pemain tidak terjebak di dalam kendaraan.
        if req.is_sit:
            action_id = player_action_state.get_action_id(session.player_id)
            if action_id:
                logger.info(
                    "SceneSitVehicle REJECT player=%s chair_id=%s action_id=%s",
                    session.player_id,
                    req.chair_id,
                    action_id,
                )
                rsp.status = StatusCode.StatusCode_FAIL
                rsp.player_id = session.player_id
                rsp.chair_id = req.chair_id
                rsp.seat_id = req.seat_id
                rsp.is_sit = False
                session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)  # 2765,2766
                return
        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.chair_id = req.chair_id
        rsp.seat_id = req.seat_id
        rsp.is_sit = req.is_sit
        session.send(MsgId.SceneSitVehicleRsp, rsp, packet_id)  # 2765,2766
