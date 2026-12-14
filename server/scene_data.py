import logging
import queue
import threading
from collections import defaultdict
from typing import Any, Dict, Optional, List

logger = logging.getLogger(__name__)

_scene: Dict[int, Dict[int, Dict[int, Any]]] = defaultdict(lambda: defaultdict(dict))
_action: List = []
_scene_action: Dict[int, Dict[int, List]] = defaultdict(lambda: defaultdict(list))
_chat_msg: List = []
_session_list: List = []
_rec_list: List = []
# Set pendamping _rec_list: uji keanggotaan O(1) di up_recorder.
# _rec_list tetap menjadi sumber iterasi (urutan penyisipan) bagi notice_sync;
# keduanya selalu diubah bersama di bawah lock_rec_list.
_rec_set: set = set()
# Replay late-join (Fase 2 P1, pola OpenField PeerSnapshots/KeptActionStatus):
# _scene BUKAN lagi antrean sekali-pakai -- ia MENAHAN PlayerRecorderData
# terakhir tiap pemain per (scene, channel) sebagai snapshot. notice_sync
# TIDAK BOLEH lagi mengosongkannya tiap tick; yang dikonsumsi tiap tick
# hanyalah _rec_dirty (pemain yang record-nya berubah sejak tick lalu).
# Entri usang dibersihkan saat LEAVE/ENTER lewat remove_recorder() /
# remove_player_records() (dipanggil notice_sync dari 1208 yang lewat).
_rec_dirty: set = set()
# Pose/aksi persisten terakhir per (scene, channel, pemain):
# (action_status_bytes, push_type). Ditulis handler 1919 nanti via
# up_kept_action_status(); di-replay sebagai 1922 ke pemain baru.
# Kunci: (scene_id, channel_id) -> {player_id: (bytes, int)}.
_kept_action: dict = defaultdict(lambda: defaultdict(dict))

# 动作广播按 (scene_id, channel_id) 分片。每个分片只有一个消费者，
# 因此同一频道内的动作顺序稳定，不同频道可以并行处理。
_action_queues: List[queue.Queue] = []
_action_workers: List[threading.Thread] = []
_action_consumer = None
_action_worker_count = 0
_action_dispatch_lock = threading.Lock()
_action_dispatch_stopping = False
_ACTION_STOP = object()

lock_scene = threading.Lock()
lock_action = threading.Lock()
lock_scene_action = threading.Lock()
lock_chat_msg = threading.Lock()
lock_session = threading.Lock()
lock_rec_list = threading.Lock()
lock_kept_action = threading.Lock()


def get_session():
    session_tmp = []
    with lock_session:
        for session in _session_list:
            if session.logged_in and session.running:
                session_tmp.append(session)
        return session_tmp


def get_recorder(scene_id: int, channel_id: int) -> Optional[Any]:
    with lock_scene:
        sc = _scene.get(scene_id)
        if not sc:
            return {}
        ch = sc.get(channel_id)
        if not ch:
            return {}
        return dict(ch)


def up_recorder(scene_id: int, channel_id: int, player_id: int, rec_data: Any) -> None:
    with lock_scene:
        with lock_rec_list:
            _scene[scene_id][channel_id][player_id] = rec_data
            rec = (scene_id, channel_id)
            if rec not in _rec_set:
                _rec_set.add(rec)
                _rec_list.append(rec)
            _rec_dirty.add((scene_id, channel_id, player_id))


def take_dirty_records():
    """Ambil + kosongkan _rec_dirty; kembalikan [(scene, channel, pid, record)].

    Hanya pemain yang record-nya berubah sejak tick lalu yang dikembalikan,
    tapi _scene tetap menahan snapshot terakhir semua pemain (dipakai replay
    late-join via get_recorder). Entri yang record-nya sudah dibersihkan
    (pemain pergi) dilewati diam-diam.
    """
    with lock_scene:
        with lock_rec_list:
            dirty = list(_rec_dirty)
            _rec_dirty.clear()
            out = []
            for scene_id, channel_id, player_id in dirty:
                ch = _scene.get(scene_id)
                if not ch:
                    continue
                players = ch.get(channel_id)
                if not players or player_id not in players:
                    continue
                out.append((scene_id, channel_id, player_id, players[player_id]))
            return out


def remove_recorder(scene_id: int, channel_id: int, player_id: int) -> None:
    """Hapus snapshot recorder + status aksi satu pemain dari satu channel."""
    with lock_scene:
        with lock_rec_list:
            players = _scene.get(scene_id, {}).get(channel_id)
            if players is not None and player_id in players:
                del players[player_id]
                _rec_dirty.discard((scene_id, channel_id, player_id))
                if not players:
                    rec = (scene_id, channel_id)
                    _rec_set.discard(rec)
                    if rec in _rec_list:
                        _rec_list.remove(rec)
    with lock_kept_action:
        bucket = _kept_action.get(scene_id, {}).get(channel_id)
        if bucket is not None and player_id in bucket:
            del bucket[player_id]


def remove_player_records(player_id: int, keep_scene=None, keep_channel=None) -> None:
    """Hapus recorder + status aksi pemain dari SEMUA channel, kecuali satu
    (scene, channel) yang dipertahankan (channel baru saat ENTER). Dipakai
    saat pemain pindah channel/login ulang supaya snapshot lamanya tidak
    di-replay sebagai hantu di channel lama (pola OpenField Join by-pid).
    """
    with lock_scene:
        with lock_rec_list:
            for scene_id, channels in list(_scene.items()):
                for channel_id, players in list(channels.items()):
                    if (scene_id, channel_id) == (keep_scene, keep_channel):
                        continue
                    if player_id in players:
                        del players[player_id]
                        _rec_dirty.discard((scene_id, channel_id, player_id))
                        if not players:
                            rec = (scene_id, channel_id)
                            _rec_set.discard(rec)
                            if rec in _rec_list:
                                _rec_list.remove(rec)
    with lock_kept_action:
        for scene_id, channels in list(_kept_action.items()):
            for channel_id, bucket in list(channels.items()):
                if (scene_id, channel_id) == (keep_scene, keep_channel):
                    continue
                bucket.pop(player_id, None)


def up_kept_action_status(scene_id: int, channel_id: int, player_id: int,
                          action_status_bytes: bytes, push_type: int) -> None:
    """Simpan pose/aksi persisten (1919 AddKeepingStatus) untuk replay 1922.

    action_status_bytes = ScenePlayerActionStatus yang di-SerializeToString.
    Bytes kosong / None = hapus (dipakai saat RemovingStatus / id==0 /
    push transient, pola OpenField: hanya AddKeepingStatus yang disimpan).
    """
    if not action_status_bytes:
        clear_kept_action_status(scene_id, channel_id, player_id)
        return
    with lock_kept_action:
        _kept_action[scene_id][channel_id][player_id] = (
            bytes(action_status_bytes), int(push_type),
        )


def clear_kept_action_status(scene_id: int, channel_id: int, player_id: int) -> None:
    """Hapus pose persisten satu pemain dari satu channel."""
    with lock_kept_action:
        bucket = _kept_action.get(scene_id, {}).get(channel_id)
        if bucket is not None:
            bucket.pop(player_id, None)


def get_kept_action_statuses(scene_id: int, channel_id: int,
                             exclude_player_id=None):
    """Salinan {player_id: (action_status_bytes, push_type)} untuk replay 1922."""
    with lock_kept_action:
        bucket = _kept_action.get(scene_id, {}).get(channel_id)
        if not bucket:
            return {}
        return {
            pid: kept
            for pid, kept in bucket.items()
            if pid != exclude_player_id
        }


def up_action(scene_id: int, channel_id: int, msg) -> None:
    with _action_dispatch_lock:
        if _action_queues and not _action_dispatch_stopping:
            _action_queues[_action_shard(scene_id, channel_id)].put(
                (scene_id, channel_id, msg)
            )
        else:
            # worker 尚未启动时保留旧队列语义，启动时会转移这些消息。
            with lock_action:
                _action.append([scene_id, channel_id, msg])


def _action_shard(scene_id: int, channel_id: int) -> int:
    """返回动作键对应的固定分片。不要使用进程随机化的 hash。"""
    return ((int(scene_id) * 2654435761) ^ int(channel_id)) % _action_worker_count


def start_action_workers(consumer, worker_count: int) -> None:
    """启动动作广播分片 worker，并转移启动前积压的动作。"""
    global _action_consumer, _action_worker_count, _action_dispatch_stopping
    worker_count = max(1, int(worker_count))
    with _action_dispatch_lock:
        if _action_workers:
            return
        _action_consumer = consumer
        _action_worker_count = worker_count
        _action_dispatch_stopping = False
        _action_queues[:] = [queue.Queue() for _ in range(worker_count)]
        with lock_action:
            pending = list(_action)
            _action.clear()
        for item in pending:
            _action_queues[_action_shard(item[0], item[1])].put(tuple(item))
        for index in range(worker_count):
            worker = threading.Thread(
                target=_action_worker,
                args=(index,),
                daemon=True,
                name=f"action-sync-{index}",
            )
            _action_workers.append(worker)
            worker.start()


def _action_worker(index: int) -> None:
    action_queue = _action_queues[index]
    while True:
        item = action_queue.get()
        try:
            if item is _ACTION_STOP:
                return
            with _action_dispatch_lock:
                consumer = _action_consumer
            if consumer is not None:
                consumer(*item)
        except Exception:
            logger.exception("Action sync worker failed for item %r", item)
        finally:
            action_queue.task_done()


def stop_action_workers(drain: bool = False) -> None:
    """停止动作 worker。关闭流程默认丢弃尚未发送的广播。"""
    global _action_dispatch_stopping, _action_consumer, _action_worker_count
    with _action_dispatch_lock:
        if not _action_workers:
            return
        _action_dispatch_stopping = True
        workers = list(_action_workers)
        queues = list(_action_queues)
    if drain:
        for action_queue in queues:
            action_queue.join()
    else:
        for action_queue in queues:
            while True:
                try:
                    action_queue.get_nowait()
                except queue.Empty:
                    break
                action_queue.task_done()
    with _action_dispatch_lock:
        for action_queue in queues:
            action_queue.put(_ACTION_STOP)
    for worker in workers:
        worker.join(timeout=2.0)
    alive = any(worker.is_alive() for worker in workers)
    with _action_dispatch_lock:
        if alive:
            return
        _action_workers.clear()
        _action_queues.clear()
        _action_consumer = None
        _action_worker_count = 0


def get_scene_sessions(scene_id: int, channel_id: int) -> List[Any]:
    """获取指定场景频道的在线会话快照，避免广播线程持有全局会话锁发送数据。"""
    with lock_session:
        return [
            session
            for session in _session_list
            if session.running
            and session.logged_in
            and session.scene_id == scene_id
            and session.channel_id == channel_id
        ]


def up_scene_action(scene_id: int, channel_id: int, action: Any) -> None:
    with lock_scene_action:
        _scene_action[scene_id][channel_id].append(action)


def up_chat_msg(chat_channel_id: int, scene_id: int, channel_id: int, notice) -> None:
    with lock_chat_msg:
        _chat_msg.append([chat_channel_id, scene_id, channel_id, notice])


def get_scene_id(player_id: int) -> Optional[int]:
    return 9999
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return scene_id
    return 9999


def get_channel_id(player_id: int) -> Optional[int]:
    return 1
    with lock_scene:
        for scene_id, channels in _scene.items():
            for channel_id, players in channels.items():
                if player_id in players:
                    return channel_id
    return 9999


def get_scene_player(scene_id, channel_id):
    players = []
    with lock_session:
        for session in _session_list:
            if session.running == False or session.logged_in == False:
                continue
            if session.scene_id == scene_id and session.channel_id == channel_id:
                # 获取所有同场景玩家
                players.append(session.scene_player)
        return players
