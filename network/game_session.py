import logging
import struct
import socket
import time
from collections import deque
from threading import Lock, RLock, Event, Thread
from google.protobuf.message import Message
from network.msg_id import MsgId

from cramjam import snappy
from config import Config
from proto.net_pb2 import (
    ScenePlayer,
    PosColor,
    PacketHead,
    PlayerOfflineRsp,
    PlayerOfflineReason,
    StatusCode,
)
from network.packet_factory import PacketFactory

logger = logging.getLogger(__name__)

# 预编译常量
_HEADER_STRUCT = struct.Struct(">H")
_UNAUTH_CMDS = frozenset((1001, 1007, 2201, 2203))
_NOSEQ_CMDS = frozenset((1002, 1004, 1006, 1008))
_COMPRESS_THRESHOLD = Config.COMPRESS_THRESHOLD

id_to_name = {
    v: k
    for k, v in vars(MsgId).items()
    if not k.startswith("__") and isinstance(v, int)
}


class SendTask:
    __slots__ = ("msg_id", "data", "packet_id", "is_bin")

    def __init__(self, msg_id, data, packet_id, is_bin):
        self.msg_id = msg_id
        self.data = data
        self.packet_id = packet_id
        self.is_bin = is_bin


class GameSession:

    __slots__ = (
        "socket",
        "address",
        "_recv_buf",
        "_recv_len",
        "_recv_mv",
        "_send_queue",
        "_send_lock",
        "_send_event",
        "_send_thread",
        "_seq_id",
        # 预分配的临时 buffer
        "_write_head_buf",
        # 玩家状态
        "player_id",
        "player_name",
        "scene_id",
        "channel_id",
        "chat_channel_id",
        "avatar_id",
        "badge_id",
        "scene_player",
        "temp_pack",
        "pos",
        "drop_items",
        "drop_lock",
        "color_data",
        "fishing",
        "dungeon",
        "quests",
        "running",
        "retired",
        "verified",
        "logged_in",
        "remote",
    )

    HEADER_LENGTH = 2
    _RECV_BUF_SIZE = 65536
    _SEND_BATCH_LIMIT = 50  # 每次最多从队列取多少包

    def __init__(self, client_socket: socket.socket, address):
        self.socket = client_socket
        self.address = address

        # TCP优化
        client_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 524288)
        client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)

        self._recv_buf = bytearray(self._RECV_BUF_SIZE)
        self._recv_mv = memoryview(self._recv_buf)
        self._recv_len = 0

        self._send_queue: deque[SendTask] = deque()
        self._send_lock = Lock()
        self._send_event = Event()

        self._write_head_buf = bytearray(128)

        self._seq_id = 1

        self.player_id = 0
        self.player_name = ""
        self.scene_id = 1
        self.channel_id = 1
        self.chat_channel_id = 1
        self.avatar_id = 41101
        self.badge_id = 0
        self.scene_player = ScenePlayer()
        self.temp_pack = []
        self.pos = {}
        self.drop_items = {}
        self.drop_lock = RLock()
        self.color_data = [
            None,
            None,
            PosColor(),
        ]  # SwirlNoiseGenHelper,noise_texture_id,color
        self.fishing = False
        self.dungeon = [
            0,
            0,
            0,
            -1,
        ]  # dungeon_id, start_time, use_time, double_team_iter
        self.quests = {}

        self.running = True
        # Fase 2 P1: retired = sesi kalah takeover / sudah ditutup dan
        # tidak boleh bangkit lagi (pola retired-flag OverField-Mod).
        # Sekali True, tidak pernah kembali False; close() juga
        # menandainya.
        self.retired = False
        self.verified = False
        self.logged_in = False
        self.remote = False

    def run(self):
        self._send_thread = Thread(
            target=self._send_loop, daemon=True, name=f"sender-{self.address}"
        )
        self._send_thread.start()

        recv_mv = self._recv_mv
        sock = self.socket

        try:
            while self.running and not self.retired:
                # 直接读入 view 切片
                n = sock.recv_into(recv_mv[self._recv_len :])
                if n == 0:
                    break
                self._recv_len += n
                self._process_buffer()
        except OSError:
            pass
        except Exception as e:
            logger.exception(f"Session error: {e}")
        finally:
            self.close()

    def _process_buffer(self):
        # Fase 2 P1: sesi retired menolak traffic masuk (pola OpenField
        # "markSessionRejected" — tandai dulu, baru tutup). Paket yang
        # telat dari klien lama dibuang; loop run() lalu keluar dan
        # close() di finally menutup soket.
        if self.retired:
            return
        buf = self._recv_buf
        pos = 0
        end = self._recv_len

        while pos + 2 <= end:
            hlen = _HEADER_STRUCT.unpack_from(buf, pos)[0]
            hend = pos + 2 + hlen
            if hend > end:
                break

            head = PacketHead()
            head.ParseFromString(bytes(self._recv_mv[pos + 2 : hend]))

            msg_id = head.msg_id
            # 阻止未授权访问
            if not self.verified and msg_id not in _UNAUTH_CMDS:
                self.close()
                return

            pend = hend + head.body_len
            if pend > end:
                break

            body = bytes(self._recv_mv[hend:pend])
            if head.flag == 1:
                body = snappy.decompress_raw(body)

            PacketFactory.process_packet(msg_id, body, head.packet_id, self)
            pos = pend

        if pos > 0:
            rem = end - pos
            if rem > 0:
                self._recv_buf[:rem] = self._recv_buf[pos:end]
            self._recv_len = rem

    def send(self, msg_id: int, message: Message, packet_id: int, is_bin: bool = False):
        if not self.running:
            return

        # 防止message被修改导致并发问题
        data_bytes = message if is_bin else message.SerializeToString()

        # 构造任务对象
        task = SendTask(msg_id, data_bytes, packet_id, is_bin)

        # 入队
        with self._send_lock:
            self._send_queue.append(task)
            # 队列之前为空时才设置事件, 减少syscall
            if len(self._send_queue) == 1:
                self._send_event.set()

    def _send_loop(self):
        sock = self.socket
        queue = self._send_queue
        lock = self._send_lock
        event = self._send_event

        # 减少内存碎片
        out_buf = bytearray(65536)

        # 避免频繁创建销毁
        head_proto = PacketHead()

        while self.running:
            event.wait()
            tasks = []
            with lock:
                # 一次性取空,减少锁竞争
                while queue and len(tasks) < self._SEND_BATCH_LIMIT:
                    tasks.append(queue.popleft())

                if not queue:
                    event.clear()
                else:
                    pass

            if not tasks:
                continue

            current_offset = 0

            for task in tasks:
                body = task.data
                body_len = len(body)

                flag = 0
                if body_len > _COMPRESS_THRESHOLD:
                    flag = 1
                    body = snappy.compress_raw(body)
                    body_len = len(body)

                head_proto.Clear()
                head_proto.msg_id = task.msg_id
                if task.packet_id:
                    head_proto.packet_id = task.packet_id
                head_proto.flag = flag
                head_proto.body_len = body_len

                if task.msg_id in _NOSEQ_CMDS:
                    head_proto.seq_id = 0
                else:
                    head_proto.seq_id = self._seq_id
                    self._seq_id += 1

                h_data = head_proto.SerializeToString()
                h_len = len(h_data)

                total_pkt_len = 2 + h_len + body_len

                required_size = current_offset + total_pkt_len
                if required_size > len(out_buf):
                    new_size = max(len(out_buf) * 2, required_size + 8192)
                    new_buf = bytearray(new_size)
                    new_buf[:current_offset] = out_buf[:current_offset]
                    out_buf = new_buf

                _HEADER_STRUCT.pack_into(out_buf, current_offset, h_len)

                out_buf[current_offset + 2 : current_offset + 2 + h_len] = h_data

                body_start = current_offset + 2 + h_len
                out_buf[body_start : body_start + body_len] = body

                current_offset += total_pkt_len

            # 批量发送 IO
            if current_offset > 0:
                try:
                    # memoryview 避免切片复制
                    sock.sendall(memoryview(out_buf)[:current_offset])
                except OSError:
                    self.close()
                    break
                except Exception as e:
                    logger.error(f"Send loop error: {e}")
                    self.close()
                    break

    def close(self):
        if not self.running:
            return
        self.running = False
        self.retired = True
        self._send_event.set()
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.socket.close()
        except OSError:
            pass

# Fase 2 P1 — session takeover (kick sesi lama saat login ulang).
#
# Pola: OpenField engine.go:1183-1210 (takeover sesi lama: tandai reject,
# kirim 1010 PlayerOfflineRsp reason ANOTHER_LOGIN, flush lalu tutup,
# unregister) + scene.go:132-180 (Join menyapu SEMUA channel dan membuang
# session lain dengan player_id yang sama) + pola retired-flag
# OverField-Mod (sesi kalah takeover tidak boleh bangkit lagi).
#
# Celah yang ditutup: VerifyLoginToken hanya men-kick sesi lama bila
# `running and logged_in`; sesi yang sudah verify tapi belum login
# (logged_in baru di-set di PlayerMainData, SETELAH PlayerLogin) lolos,
# dan dua verify bersamaan bisa lolos berdua karena player_id baru
# di-set setelah lock dilepas. Sweep di sini berdasarkan player_id saja
# — tanpa syarat logged_in — sehingga tidak ada jalan yang membiarkan
# 2 sesi aktif untuk 1 player_id.
_TAKEOVER_FLUSH_GRACE_S = 0.1


def takeover_previous_sessions(session, session_list, lock):
    """Kick semua sesi lain dengan player_id yang sama dengan `session`.

    Dipanggil di awal PlayerLogin (1003, SYNC — jalan di thread recv
    sesi sendiri), SEBELUM cek MAX_ONLINE dan SEBELUM kerja DB login.
    `session` harus sudah punya player_id (di-set VerifyLoginToken 1001).

    Dua fase agar lock tidak ditahan saat I/O soket:
      1. Di bawah `lock` (atomik): kumpulkan semua sesi lain dengan
         player_id sama, hapus dari `session_list`, tandai retired.
         Atomic di bawah satu lock inilah yang membuat dua login
         bersamaan untuk player_id sama berakhir dengan TEPAT 1 sesi:
         sweep yang jalan belakangan menemukan sweep yang duluan (yang
         duluan sudah punya player_id) dan men-kick-nya — yang terakhir
         menang, dan kick tidak pernah menyentuh sesi baru karena
         pengecualian identitas (`s is not session`).
      2. Di luar `lock`: kirim PlayerOfflineRsp (1010, ANOTHER_LOGIN)
         ke tiap korban yang masih running, beri jeda singkat agar
         notice sempat ter-flush lewat send thread, lalu close().

    Join-cleanup ala OpenField scene.go Join: sapuan mencakup SEMUA
    sesi dengan player_id sama di seluruh registry (bukan hanya satu
    scene/channel) dan membuang juga entri mati (running=False) yang
    masih tercantum — jadi relog cepat tanpa logout bersih tidak
    meninggalkan duplikat untuk SceneDataNotice.

    player_id 0 (belum verify) TIDAK pernah di-sweep: semua koneksi
    baru punya player_id 0, menyapu 0 akan men-kick koneksi lain yang
    tidak bersalah. Sesi remote (RemoteSession, cermin pemain server
    lain — id-nya hasil _trans_id dan bisa bertabrakan numerik dengan
    id lokal) juga TIDAK pernah di-kick: takeover hanya untuk sesi
    lokal.

    Return: jumlah sesi lama yang di-kick (0 bila tidak ada); -1 bila
    sesi ini sendiri sudah kalah takeover dari login bersamaan lain
    (atau sudah mati) — pemanggil HARUS membatalkan login.
    """
    player_id = session.player_id
    if not player_id:
        return 0
    with lock:
        # Keputusan menang/kalah HARUS di dalam lock yang sama dengan
        # sweep: bila sesi ini sendiri sudah di-retire login bersamaan
        # lain (atau soketnya sudah mati), kalah — return -1 agar
        # pemanggil langsung membatalkan login. Tanpa cek ini di dalam
        # lock, dua handle yang sama-sama lolos guard luar bisa saling
        # kick dan keduanya mati (0 penyintas, bukan tepat 1).
        if getattr(session, "retired", False) or not getattr(
            session, "running", True
        ):
            return -1
        victims = [
            s
            for s in session_list
            if s is not session
            and not getattr(s, "remote", False)
            and s.player_id == player_id
        ]
        for old in victims:
            try:
                session_list.remove(old)
            except ValueError:
                pass  # sudah dihapus jalur lain; retired tetap ditandai
            old.retired = True
    if not victims:
        return 0
    for old in victims:
        try:
            if old.running:
                rsp = PlayerOfflineRsp()
                rsp.status = StatusCode.StatusCode_OK
                rsp.reason = (
                    PlayerOfflineReason.PlayerOfflineReason_ANOTHER_LOGIN
                )
                old.send(MsgId.PlayerOfflineRsp, rsp, 0)
        except Exception:
            logger.exception(
                "session takeover player=%s failed to notify old session",
                player_id,
            )
    # Beri send thread korban waktu mem-flush notice sebelum soket
    # di-shutdown close() (tanpa jeda, shutdown bisa berpacu dengan
    # sendall dan notice hilang). Hanya di jalur takeover (jarang).
    time.sleep(_TAKEOVER_FLUSH_GRACE_S)
    for old in victims:
        try:
            old.close()
        except Exception:
            logger.exception(
                "session takeover player=%s failed to close old session",
                player_id,
            )
    logger.info(
        "session takeover player=%s kicked=%s",
        player_id,
        len(victims),
    )
    return len(victims)

