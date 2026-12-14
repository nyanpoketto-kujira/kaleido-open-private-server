from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    FriendDelReq,
    FriendDelRsp,
    FriendHandleNotice,
    StatusCode,
    FriendHandleType,
)

import utils.db as db
from server.scene_data import get_session


@packet_handler(MsgId.FriendDelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendDelReq()
        req.ParseFromString(data)

        rsp = FriendDelRsp()
        rsp.status = StatusCode.StatusCode_OK

        stat = db.get_friend_info(req.player_id, session.player_id, "friend_status")[0]
        # Hapus dua arah: picu juga bila hanya satu sisi yang masih 2
        # (state setengah — mis. accept lama yang hanya menulis satu arah).
        stat_rev = db.get_friend_info(session.player_id, req.player_id, "friend_status")[0]

        if stat == 2 or stat_rev == 2:
            rsp1 = FriendHandleNotice()
            rsp1.status = StatusCode.StatusCode_OK
            # 互删
            db.set_friend_info(
                req.player_id, session.player_id, "friend_status", 0
            )
            db.set_friend_info(
                session.player_id, req.player_id, "friend_status", 0
            )

            rsp1.type = FriendHandleType.FriendHandleType_DEL
            # FIX: dulu `==` (perbandingan), notice terkirim dengan
            # target_player_id=0 sehingga klien tidak menghapus siapa-siapa.
            rsp1.target_player_id = req.player_id
            session.send(MsgId.FriendHandleNotice, rsp1, 0)
            for s in get_session():
                if s.player_id == req.player_id:
                    rsp1.target_player_id = session.player_id
                    s.send(MsgId.FriendHandleNotice, rsp1, 0)
                    break

        session.send(MsgId.FriendDelRsp, rsp, packet_id)
