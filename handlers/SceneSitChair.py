import logging
import threading

from server.scene_data import get_session as _gs

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import SceneSitChairReq, SceneSitChairRsp, StatusCode

logger = logging.getLogger(__name__)

# Okupansi kursi (Fase 2 P1, port upstream 9a96c41 "修复座位占用").
# Upstream menyimpan state di session.seated_chair + server.scene_data
# (lock_chair/chair_occupied/release_chair); kedua file itu di luar daftar
# file agen ini, jadi state disimpan di modul ini saja:
#   _seats: (scene_id, channel_id, chair_id, seat_id) -> player_id
#   _player_seat: player_id -> (scene_id, channel_id, chair_id, seat_id)
# Semua mutasi di bawah satu RLock karena handler jalan di thread pool
# (packet executor 32 worker, config.py).
_lock = threading.RLock()
_seats = {}
_player_seat = {}


def _occupant_online(seat, exclude_player_id):
    """True bila seat masih diduduki pemain lain yang masih online di
    (scene, channel) yang sama. Entri basi (penghuni sudah pindah channel /
    disconnect — release eksplisit di ChangeSceneChannel/DungeonEnter
    belum ada di sini karena file itu di luar daftar agen ini) dibersihkan
    di sini supaya kursi kembali bebas."""
    occupant = _seats.get(seat)
    if occupant is None or occupant == exclude_player_id:
        return False
    for other in _gs():
        if (
            other.player_id == occupant
            and other.scene_id == seat[0]
            and other.channel_id == seat[1]
        ):
            return True
    # Penghuni tidak lagi di (scene, channel) ini: entri basi, bebaskan.
    del _seats[seat]
    if _player_seat.get(occupant) == seat:
        del _player_seat[occupant]
    logger.info(
        "SceneSitChair STALE seat=%s occupant=%s freed",
        seat,
        occupant,
    )
    return False


@packet_handler(MsgId.SceneSitChairReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = SceneSitChairReq()
        req.ParseFromString(data)

        with _lock:
            self._sit(session, req, packet_id)

    def _sit(self, session, req, packet_id):
        rsp = SceneSitChairRsp()

        rsp.status = StatusCode.StatusCode_OK
        rsp.player_id = session.player_id
        rsp.chair_id = req.chair_id
        rsp.seat_id = req.seat_id
        rsp.is_sit = req.is_sit

        seat = (session.scene_id, session.channel_id, req.chair_id, req.seat_id)
        if req.is_sit:
            if _occupant_online(seat, session.player_id):
                logger.info(
                    "SceneSitChair REJECT player=%s seat=%s occupant=%s",
                    session.player_id,
                    seat,
                    _seats.get(seat),
                )
                rsp.status = StatusCode.StatusCode_ChairSeatTaken
                session.send(MsgId.SceneSitChairRsp, rsp, packet_id)
                return
            # Pindah kursi: bebaskan kursi lama pemain ini dulu.
            old_seat = _player_seat.get(session.player_id)
            if old_seat is not None and old_seat != seat:
                _seats.pop(old_seat, None)
            _seats[seat] = session.player_id
            _player_seat[session.player_id] = seat
        else:
            # Bangun: bebaskan okupansi pemain ini. Cocok persis dengan kursi
            # yang diminta (ala upstream); bila tidak cocok, tetap bebaskan
            # kursi yang tercatat atas nama pemain ini supaya tidak nyangkut.
            old_seat = _player_seat.get(session.player_id)
            if old_seat is not None:
                if old_seat != seat:
                    logger.info(
                        "SceneSitChair STAND_MISMATCH player=%s req_seat=%s held_seat=%s",
                        session.player_id,
                        seat,
                        old_seat,
                    )
                _seats.pop(old_seat, None)
                del _player_seat[session.player_id]

        session.send(MsgId.SceneSitChairRsp, rsp, packet_id)

        for other in _gs():
            if (
                other.player_id != session.player_id
                and other.scene_id == session.scene_id
                and other.channel_id == session.channel_id
            ):
                other.send(MsgId.SceneSitChairRsp, rsp, 0)
