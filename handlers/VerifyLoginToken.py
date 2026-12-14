import logging
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    VerifyLoginTokenReq,
    VerifyLoginTokenRsp,
    StatusCode,
    PlayerOfflineRsp,
    PlayerOfflineReason,
)
import utils.db as db
from server.scene_data import _session_list as session_list, lock_session
from config import Config


logger = logging.getLogger(__name__)


@packet_handler(MsgId.VerifyLoginTokenReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        try:
            with open("/home/nyanpo/fgbytes.log", "a") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} VerifyLoginToken entry\n")
        except Exception:
            pass
        req = VerifyLoginTokenReq()
        req.ParseFromString(data)

        rsp = VerifyLoginTokenRsp()
        rsp.status = StatusCode.StatusCode_OK
        if not req.sdk_uid:
            req.sdk_uid = "9000000"
        _uid = db.get_user_id(req.sdk_uid)
        user_id = int(_uid)
        if Config.VERIFY_TOKEN and not db.verify_sdk_user_info(
            user_id, req.login_token
        ):
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)
            return

        player_id = db.get_player_id(user_id)
        # Pemetaan guest Android -> akun utama nyanpo (permintaan nyanpo
        # 12 Des 13:36): sesi guest (player_id rentang 2xxxxxx dari mock
        # QG) diarahkan ke player 1000001 supaya spawn memakai karakter
        # utama. Konsekuensi: sesi guest = sesi akun utama (save menulis
        # ke 1000001; login PC bersamaan akan saling takeover).
        # Reversibel: hapus blok ini.
        if False and 2000000 <= player_id < 3000000:  # GuestMap MATI sementara (tes diagnostik 12 Des 16:18, scene 100)
            logger.info(
                "GuestMap sdk_uid=%s guest_player=%s -> 1000001",
                req.sdk_uid, player_id,
            )
            try:
                with open("/home/nyanpo/fgbytes.log", "a") as f:
                    f.write(
                        f"{time.strftime('%Y-%m-%d %H:%M:%S')} "
                        f"GuestMap sdk_uid={req.sdk_uid} "
                        f"guest_player={player_id} -> 1000001\n"
                    )
            except Exception:
                pass
            player_id = 1000001
        # Account linking Android -> akun PC (12 Des): mapping sdk_uid
        # (uid mock QG dari login HP/guest) ke player_id akun PC, dibaca
        # ulang tiap login dari resources/android_uid_map.json supaya
        # nambah orang tidak perlu restart.
        try:
            import json as _json
            with open("resources/android_uid_map.json") as _f:
                _uid_map = _json.load(_f)
            _mapped = _uid_map.get(str(req.sdk_uid))
            if _mapped:
                logger.info("UidMap sdk_uid=%s -> player=%s", req.sdk_uid, _mapped)
                player_id = int(_mapped)
        except Exception:
            pass
        with lock_session:
            for i in session_list:
                if i.player_id == player_id:
                    rsp1 = PlayerOfflineRsp()
                    rsp1.status = StatusCode.StatusCode_OK
                    rsp1.reason = PlayerOfflineReason.PlayerOfflineReason_ANOTHER_LOGIN
                    if i.running == True and i.logged_in == True:
                        i.send(MsgId.PlayerOfflineRsp, rsp1, 0)
                        # close() (bukan running=False saja): menutup
                        # soket + menandai retired, supaya sesi lama tidak
                        # setengah terbuka dan masih bisa memproses paket.
                        i.close()
                        session_list.remove(i)
                        break

        session.verified = True
        session.player_id = player_id
        rsp.user_id = user_id
        rsp.account_type = req.account_type
        rsp.sdk_uid = req.sdk_uid
        rsp.is_server_open = True
        rsp.time_left = 4294967295
        rsp.device_uuid = req.device_uuid

        session.send(MsgId.VerifyLoginTokenRsp, rsp, packet_id)  # 1001,1002
