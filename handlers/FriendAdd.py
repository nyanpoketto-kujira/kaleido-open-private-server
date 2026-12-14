from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    FriendAddReq,
    FriendAddRsp,
    FriendHandleNotice,
    StatusCode,
    FriendHandleType,
)

import utils.db as db
from server.scene_data import get_session
from utils import achieve_track


@packet_handler(MsgId.FriendAddReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FriendAddReq()
        req.ParseFromString(data)

        rsp = FriendAddRsp()
        rsp.status = StatusCode.StatusCode_OK

        # a7b2175: tidak bisa menambah diri sendiri sebagai teman.
        if req.player_id == session.player_id:
            rsp.status = StatusCode.StatusCode_FRIEND_EXIST
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        # (owner, friend): stat = pandangan target terhadapku, stat_in =
        # pandanganku terhadap target. Kode lama hanya memeriksa stat
        # ("satu sisi saja", lih. upstream 72e3de6).
        stat = db.get_friend_info(req.player_id, session.player_id, "friend_status")[0]
        stat_in = db.get_friend_info(session.player_id, req.player_id, "friend_status")[0]

        # Blacklist di arah mana pun menghalangi (v15 OverField-Mod: cek
        # blacklist di kedua arah saat add).
        if stat == 3 or stat_in == 3:
            rsp.status = StatusCode.StatusCode_FRIEND_BLACK
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        # 72e3de6 "apply silang langsung jadi teman": target sudah lebih dulu
        # mengajukan pertemanan kepadaku -> langsung berteman dua arah,
        # tanpa menunggu accept manual.
        if stat_in == 1:
            db.set_friend_info(
                req.player_id, session.player_id, "friend_status", 2
            )
            db.set_friend_info(
                session.player_id, req.player_id, "friend_status", 2
            )
            # 成就: 交1名新朋友
            achieve_track.report(session, "new_friend")
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            notice = FriendHandleNotice()
            notice.status = StatusCode.StatusCode_OK
            notice.type = FriendHandleType.FriendHandleType_ADD
            notice.target_player_id = req.player_id
            session.send(MsgId.FriendHandleNotice, notice, 0)
            for s in get_session():
                if s.player_id == req.player_id:
                    notice.target_player_id = session.player_id
                    s.send(MsgId.FriendHandleNotice, notice, 0)
                    break
            return

        # Sudah berteman dari arahku (state setengah) juga berarti EXIST.
        if stat_in == 2:
            rsp.status = StatusCode.StatusCode_FRIEND_EXIST
            session.send(MsgId.FriendAddRsp, rsp, packet_id)
            return

        if stat != None:
            match stat:
                case 0:  # 曾经是好友
                    pass
                case 1:  # 已发过申请
                    rsp.status = StatusCode.StatusCode_FRIEND_APPLY_EXIST
                    session.send(MsgId.FriendAddRsp, rsp, packet_id)
                    return
                case 2:  # 好友,正常也不可能
                    rsp.status = StatusCode.StatusCode_FRIEND_EXIST
                    session.send(MsgId.FriendAddRsp, rsp, packet_id)
                    return
                case 3:  # 黑名单
                    rsp.status = StatusCode.StatusCode_FRIEND_BLACK
                    session.send(MsgId.FriendAddRsp, rsp, packet_id)
                    return

        db.init_friend(req.player_id, session.player_id)  # 初始化好友关系
        db.set_friend_info(
            req.player_id, session.player_id, "friend_status", 1
        )  # 设置目标玩家为 被申请状态
        session.send(MsgId.FriendAddRsp, rsp, packet_id)

        for s in get_session():
            if s.player_id == req.player_id:
                rsp = FriendHandleNotice()
                rsp.status = StatusCode.StatusCode_OK
                rsp.type = FriendHandleType.FriendHandleType_APPLY
                rsp.target_player_id = session.player_id
                s.send(MsgId.FriendHandleNotice, rsp, 0)
                return
