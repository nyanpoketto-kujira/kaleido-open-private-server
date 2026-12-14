import time
import threading
import logging
import os
import traceback

from config import Config
from proto.net_pb2 import (
    ServerSceneSyncDataNotice,
    StatusCode,
    PlayerOfflineRsp,
    PlayerOfflineReason,
    SceneActionType,
    ChatChannelType,
    PlayerSceneSyncDataNotice,
    PackNotice,
    SceneWeatherChangeNotice,
    SceneInterActionPlayStatusNotice,
    ScenePlayerActionStatus,
)
from network.msg_id import MsgId
from network.remote_link import rsend
from server.scene_data import (
    _chat_msg as chat_msg,
    lock_chat_msg,
    _scene_action as scene_action,
    lock_scene_action,
    _session_list as session_list,
    lock_session,
    get_scene_sessions,
    get_recorder,
    get_kept_action_statuses,
    take_dirty_records,
    remove_recorder,
    remove_player_records,
    start_action_workers,
    stop_action_workers,
    up_scene_action,
)
import utils.db as db
from utils import weather, item_mgr as items_util, mail_rewards
from utils.res_loader import res

logger = logging.getLogger(__name__)

max_tps = Config.SERVER_MAX_TPS
game_time_seconds = float(Config.INITIAL_GAME_TIME_SECONDS)
tod_time = game_time_seconds
_rel_time = 0.0
_last_send_time = 0.0
_last_stamina_sync_time = 0

SPEED_MULTIPLIER = 86400.0 / weather.config_int(
    "Tod_Diurnal_Cycle", Config.GAME_DAY_REAL_SECONDS
)
SEND_INTERVAL_REAL = Config.SCENE_STATE_SYNC_INTERVAL
STAMINA_INTERVAL = Config.STAMINA_SYNC_INTERVAL

# Batas bawah player_id pemain dari server lain (remote_link menerjemahkan
# id remote ke >= nilai ini; pemain lokal < nilai ini). Dipakai supaya
# replay/broadcast tidak membuang record pemain remote yang tidak punya
# sesi lokal, mengikuti pemisahan yang sama di drain 1206 lama.
_REMOTE_PLAYER_ID_MIN = 1010000

# (player_id, scene_id, channel_id) yang SUDAH menerima replay late-join.
# Dipangkas tiap tick ke tuple sesi aktif saat ini, jadi pindah channel /
# relog otomatis memicu replay lagi untuk channel barunya.
_replay_seen = set()

sync_stop = False


def set_time_of_day(seconds):
    """设置当前游戏日时间，与同步循环共用时钟和锁；86400表示次日零点。"""
    global game_time_seconds, tod_time, _rel_time, _last_send_time
    with lock_session:
        previous_weather = weather.weather_at(int(game_time_seconds // 3600))
        game_time_seconds = (game_time_seconds // 86400) * 86400 + seconds
        tod_time = game_time_seconds % 86400.0
        _rel_time = time.time()
        _last_send_time = 0.0
        current_weather = weather.weather_at(int(game_time_seconds // 3600))
        if previous_weather != current_weather:
            notice = SceneWeatherChangeNotice(
                status=StatusCode.StatusCode_OK, weather_type=current_weather
            )
            for session in session_list:
                if session.logged_in:
                    session.send(MsgId.SceneWeatherChangeNotice, notice, 0)


def init():
    global _rel_time, _last_stamina_sync_time
    _rel_time = time.time()
    _last_stamina_sync_time = _rel_time
    start_action_workers(_dispatch_action, Config.ACTION_SYNC_WORKERS)
    threading.Thread(target=start_loop, daemon=False).start()


def _is_self_enter_leave(notice, player_id: int) -> bool:
    """True bila notice HANYA berisi ENTER/LEAVE untuk pemain itu sendiri.

    ENTER/LEAVE adalah kabar untuk pemain LAIN: subjeknya sudah tahu ia
    login/pindah channel, dan datanya sudah ia terima lewat SceneDataNotice
    + Rsp. Mengirimkannya kembali ke subjek membuat klien men-spawn salinan
    dirinya sendiri (pemain ganda + kepala melayang tanpa badan — 4 Des
    21:35-21:44, nyanpo melihat dirinya 2x, Kuroka melihat pitonpyon 2x).
    Lebih parah lagi, LEAVE-nya tidak pernah sampai ke subjek sendiri
    (pengiriman memakai channel SAAT INI, saat itu ia sudah pindah), jadi
    hantu hasil self-ENTER tidak pernah dibersihkan. Notice lain (ganti
    outfit/musik/tim/dll.) tetap dikirim ke subjek seperti biasa.
    """
    if not notice.data:
        return False
    for d in notice.data:
        if d.player_id != player_id:
            return False
        if not d.server_data:
            return False
        for sd in d.server_data:
            if sd.action_type not in (
                SceneActionType.SceneActionType_ENTER,
                SceneActionType.SceneActionType_LEAVE,
            ):
                return False
    return True


def _build_1206_bytes(records) -> bytes:
    """Satu PlayerSceneSyncDataNotice (1206) dari {player_id: record}.

    Dipakai bersama oleh broadcast tick dan replay late-join supaya formatnya
    identik (serialize sekali, kirim bytes).
    """
    rsp = PlayerSceneSyncDataNotice()
    rsp.status = StatusCode.StatusCode_OK
    for player_id, record in records.items():
        tmp = rsp.data.add()
        tmp.player_id = player_id
        tmp.data.add().CopyFrom(record)
    return rsp.SerializeToString()


def replay_late_join(session) -> int:
    """Replay snapshot channel ke SATU pemain yang baru join (unicast).

    Dipanggil loop notice_sync saat (player, scene, channel) baru terlihat,
    dan bisa juga dipanggil handler ChangeSceneChannel/PlayerLogin tepat
    setelah mengirim SceneDataNotice (1016) bila mau replay tanpa menunggu
    tick berikutnya (saat ini belum di-hook: file itu di luar cakupan agen H).

    Yang dikirim, hanya ke joiner (bukan broadcast):
      1. 1206 PlayerSceneSyncDataNotice berisi PlayerRecorderData terakhir
         tiap PEER di channel yang sama (posisi/pose/animasi) -- dari
         _scene yang kini dipertahankan (get_recorder), pola OpenField
         PeerSnapshots. Diri sendiri dikeluarkan.
      2. 1922 SceneInterActionPlayStatusNotice per peer yang punya pose
         persisten tersimpan (kept action status, pola OpenField
         KeptActionStatus) -- juga unicast ke joiner saja.
    Anti-duplikat: peer diambil dari irisan recorder x sesi live channel
    saat ini (pemain yang sudah LEAVE / pindah channel tidak ikut, karena
    cleanup 1208 sudah menghapus snapshot-nya); tiap player_id muncul
    maksimal sekali karena sumbernya dict per-player.
    Mengembalikan jumlah pesan yang dikirim (0/1 untuk 1206 + N untuk 1922).
    """
    if not session.logged_in or not session.running:
        return 0
    scene_id, channel_id = session.scene_id, session.channel_id
    try:
        live_ids = {
            s.player_id
            for s in get_scene_sessions(scene_id, channel_id)
        }
        records = get_recorder(scene_id, channel_id)
        peer_records = {
            pid: rec
            for pid, rec in records.items()
            if pid != session.player_id
            and (pid in live_ids or pid >= _REMOTE_PLAYER_ID_MIN)
        }
        sent = 0
        if peer_records:
            session.send(
                MsgId.PlayerSceneSyncDataNotice,
                _build_1206_bytes(peer_records),
                0,
                is_bin=True,
            )
            sent += 1
        kept = get_kept_action_statuses(
            scene_id, channel_id, exclude_player_id=session.player_id
        )
        poses = 0
        for pid, (blob, push_type) in kept.items():
            if pid not in peer_records and pid not in live_ids \
                    and pid < _REMOTE_PLAYER_ID_MIN:
                continue  # peer sudah tidak di channel: jangan replay hantu
            try:
                status = ScenePlayerActionStatus()
                status.ParseFromString(blob)
            except Exception:
                logger.warning(
                    "LateJoinReplay bad kept status player=%s channel=%s",
                    pid, channel_id,
                )
                continue
            if not status.id:
                continue
            notice = SceneInterActionPlayStatusNotice()
            notice.status = StatusCode.StatusCode_OK
            notice.action_status.CopyFrom(status)
            notice.push_type = push_type
            notice.player_id = pid
            session.send(MsgId.SceneInterActionPlayStatusNotice, notice, 0)
            poses += 1
        sent += poses
        if sent:
            logger.info(
                "LateJoinReplay player=%s scene=%s channel=%s peers1206=%s poses1922=%s",
                session.player_id, scene_id, channel_id,
                len(peer_records), poses,
            )
        return sent
    except Exception:
        logger.exception(
            "LateJoinReplay failed player=%s scene=%s channel=%s",
            session.player_id, scene_id, channel_id,
        )
        return 0


def _dispatch_action(scene_id, channel_id, notice):
    """发送一个场景频道内的动作，并转发给对端服务器。"""
    if notice.from_player_id < 1010000:
        rsend(MsgId.SendActionNotice, notice, [scene_id, channel_id])
    for session in get_scene_sessions(scene_id, channel_id):
        session.send(MsgId.SendActionNotice, notice, 0)


def start_loop():
    status_code = 0
    try:
        notice_sync_loop()
    except Exception as e:
        traceback.print_exc()
        logger.error("A fatal error occurred in notice_sync_loop! Clear and exit.")
        status_code = 1
    finally:
        stop_action_workers()
        db.exit()
        os._exit(status_code)


def notice_sync_loop():
    global tod_time, game_time_seconds, _rel_time, _last_send_time, _last_stamina_sync_time
    # 允许测试或嵌入式调用直接进入同步循环，和 init() 保持相同的启动语义。
    start_action_workers(_dispatch_action, Config.ACTION_SYNC_WORKERS)
    while True:
        start_t = time.time()

        # 只在维护会话列表和读取时钟时持有会话锁。广播和数据库操作都使用快照，
        # 这样动作 worker 可以同时获取其他场景的会话。
        # active_sessions/sessions_by_channel hanya berisi sesi yang sudah
        # login (sama seperti sebelumnya) -- TOD/chat/1206/stamina tidak
        # dikirim ke sesi yang belum login.
        with lock_session:
            stopping = sync_stop
            if stopping:
                shutdown_sessions = list(session_list)
                departed_sessions = []
                active_sessions = []
                sessions_by_channel = {}
            else:
                departed_sessions = [
                    session
                    for session in session_list
                    if not session.running and session.logged_in
                ]
                session_list[:] = [
                    session
                    for session in session_list
                    if getattr(session, "running", False)
                ]
                active_sessions = [
                    s for s in session_list if s.logged_in and s.running
                ]
                sessions_by_channel = {}
                for s in active_sessions:
                    sessions_by_channel.setdefault(
                        (s.scene_id, s.channel_id), []
                    ).append(s)

        if stopping:
            logger.info("Save player data...")
            # 先排空动作队列，避免正常关闭时丢失已经接收的动作。
            stop_action_workers(drain=True)
            rsp = PlayerOfflineRsp()
            rsp.status = StatusCode.StatusCode_OK
            rsp.reason = PlayerOfflineReason.PlayerOfflineReason_SERVER_SHUTDOWN
            for session in shutdown_sessions:
                if session.running and session.logged_in:
                    session.send(MsgId.PlayerOfflineRsp, rsp, 0)
            for session in shutdown_sessions:
                if session.logged_in:
                    db.set_players_info(
                        session.player_id, "last_login_time", int(start_t * 1000)
                    )
            return

        # 清理掉线玩家和产生离开事件，这些操作不再阻塞其他场景的广播。
        for session in departed_sessions:
            mail_rewards.recover_drops(session)
            db.set_players_info(
                session.player_id, "last_login_time", int(start_t * 1000)
            )
            logger.info(f"Player logout: {session.player_name}({session.player_id})")
            notice = ServerSceneSyncDataNotice()
            notice.status = StatusCode.StatusCode_OK
            d = notice.data.add()
            d.player_id = session.player_id
            sd = d.server_data.add()
            sd.action_type = SceneActionType.SceneActionType_LEAVE
            up_scene_action(session.scene_id, session.channel_id, notice)

        with lock_session:
            elapsed_real = start_t - _rel_time
            if elapsed_real > 0:
                previous_weather = weather.weather_at(int(game_time_seconds // 3600))
                game_time_seconds += elapsed_real * SPEED_MULTIPLIER
                tod_time = game_time_seconds % 86400.0
                _rel_time = start_t
                current_weather = weather.weather_at(int(game_time_seconds // 3600))
                if previous_weather != current_weather:
                    notice = SceneWeatherChangeNotice(
                        status=StatusCode.StatusCode_OK, weather_type=current_weather
                    )
            current_tod_time = int(tod_time)
        if elapsed_real > 0 and previous_weather != current_weather:
            for session in active_sessions:
                if session.logged_in:
                    session.send(MsgId.SceneWeatherChangeNotice, notice, 0)

        with lock_session:
            if start_t - _last_send_time >= SEND_INTERVAL_REAL:
                time_sync = True
                _last_send_time = start_t
            else:
                time_sync = False

        with lock_scene_action:
            pending_scene_actions = {
                (scene_id, channel_id): list(channel)
                for scene_id, scene_t in scene_action.items()
                for channel_id, channel in scene_t.items()
                if channel
            }
            scene_action.clear()
        for session in active_sessions:
            if time_sync:
                rsp = ServerSceneSyncDataNotice()
                rsp.status = StatusCode.StatusCode_OK
                tmp = rsp.data.add().server_data.add()
                tmp.action_type = SceneActionType.SceneActionType_TOD_UPDATE
                tmp.tod_time = current_tod_time
                session.send(MsgId.ServerSceneSyncDataNotice, rsp, 0)
            for action_notice in pending_scene_actions.get(
                (session.scene_id, session.channel_id), ()
            ):
                # ENTER/LEAVE untuk diri sendiri jangan dikirim kembali ke
                # subjeknya (lihat _is_self_enter_leave) — klien bisa
                # men-spawn salinan diri sendiri.
                if _is_self_enter_leave(action_notice, session.player_id):
                    continue
                session.send(MsgId.ServerSceneSyncDataNotice, action_notice, 0)
        # Bersihkan snapshot recorder + pose persisten yang sudah tidak
        # berlaku: LEAVE menghapus pemain itu dari channel-nya, ENTER
        # menghapus sisa snapshot-nya di channel LAIN (pindah channel /
        # login ulang). Tanpa ini snapshot yang dipertahankan untuk replay
        # akan menghantui channel lama. Dijalankan sekali per notice
        # (bukan per sesi) dan terlepas dari filter _is_self_enter_leave.
        for (scene_id, channel_id), notices in pending_scene_actions.items():
            for action_notice in notices:
                for _d in action_notice.data:
                    for _sd in _d.server_data:
                        if _sd.action_type == SceneActionType.SceneActionType_LEAVE:
                            remove_recorder(scene_id, channel_id, _d.player_id)
                        elif _sd.action_type == SceneActionType.SceneActionType_ENTER:
                            remove_player_records(
                                _d.player_id,
                                keep_scene=scene_id,
                                keep_channel=channel_id,
                            )
        for (scene_id, channel_id), notices in pending_scene_actions.items():
            for action_notice in notices:
                if any(data.player_id < 1010000 for data in action_notice.data):
                    rsend(
                        MsgId.ServerSceneSyncDataNotice,
                        action_notice,
                        [scene_id, channel_id],
                    )

        with lock_chat_msg:
            pending_chat = list(chat_msg)
            chat_msg.clear()
        for session in active_sessions:
            for msg in pending_chat:
                if msg[3].msg.player_id == session.player_id:
                    continue
                match msg[3].type:
                    case ChatChannelType.ChatChannel_Default:
                        if session.scene_id == msg[1] and session.channel_id == msg[2]:
                            session.send(MsgId.ChatMsgNotice, msg[3], 0)
                    case ChatChannelType.ChatChannel_ChatRoom:
                        if session.chat_channel_id == msg[0]:
                            session.send(MsgId.ChatMsgNotice, msg[3], 0)
        for msg in pending_chat:
            if msg[3].msg.player_id < 1010000:
                rsend(MsgId.ChatMsgNotice, msg[3], [msg[0], msg[1], msg[2]])

        # Drain 1206 DIRTY-ONLY: _scene kini MENAHAN snapshot terakhir tiap
        # pemain (sumber replay late-join); yang dikonsumsi di sini hanyalah
        # pemain yang record-nya berubah sejak tick lalu (take_dirty_records).
        # Broadcast tetap hanya berisi pemain yang bergerak -- sama seperti
        # sebelum perbaikan -- tapi snapshot-nya tidak lagi hilang tiap tick.
        _dirty = take_dirty_records()
        pending_records = {}
        for _sid, _ch, _pid, _rec in _dirty:
            pending_records.setdefault((_sid, _ch), {})[_pid] = _rec
        for (scene_id, channel_id), records in pending_records.items():
            # Jangan siarkan posisi pemain yang sudah tidak di channel ini
            # (pergi/pindah di tengah tick); pemain remote (>=1010000) tidak
            # punya sesi lokal jadi selalu dipertahankan.
            _live_ids = {
                s.player_id
                for s in sessions_by_channel.get((scene_id, channel_id), ())
            }
            records = {
                pid: rec
                for pid, rec in records.items()
                if pid in _live_ids or pid >= _REMOTE_PLAYER_ID_MIN
            }
            if not records:
                continue
            rsp = PlayerSceneSyncDataNotice()
            rsp.status = StatusCode.StatusCode_OK
            remote_records = []
            for player_id, record in records.items():
                if player_id < 1010000:
                    tmp = rsp.data.add()
                    tmp.player_id = player_id
                    tmp.data.add().CopyFrom(record)
                else:
                    remote_records.append((player_id, record))
            rsend(1206, rsp, [scene_id, channel_id])
            for player_id, record in remote_records:
                tmp = rsp.data.add()
                tmp.player_id = player_id
                tmp.data.add().CopyFrom(record)
            # Serialize SEKALI per channel per tick (Fase 1) -- jangan kirim
            # objek protobuf per sesi seperti upstream.
            rsp_bytes = rsp.SerializeToString()
            for session in sessions_by_channel.get((scene_id, channel_id), ()):
                session.send(
                    MsgId.PlayerSceneSyncDataNotice,
                    rsp_bytes,
                    0,
                    is_bin=True,
                )

        # Deteksi late-join: (player, scene, channel) yang belum pernah
        # menerima replay di channel-nya saat ini. Dipangkas ke sesi aktif
        # tiap tick, jadi pindah channel / relog memicu replay lagi.
        # Replay unicast ke joiner saja; kegagalan satu pemain tidak boleh
        # membunuh loop (replay_late_join sudah try/except sendiri).
        _current_tuples = {
            (s.player_id, s.scene_id, s.channel_id)
            for s in active_sessions
        }
        _replay_seen.intersection_update(_current_tuples)
        for _pid, _sid, _ch in sorted(_current_tuples - _replay_seen):
            _replay_seen.add((_pid, _sid, _ch))
            for _s in active_sessions:
                if _s.player_id == _pid and _s.scene_id == _sid \
                        and _s.channel_id == _ch:
                    replay_late_join(_s)
                    break

        if start_t - _last_stamina_sync_time > STAMINA_INTERVAL:
            threading.Thread(
                target=_stamina_sync, args=(list(active_sessions),)
            ).start()
            _last_stamina_sync_time = start_t
        use_time = time.time() - start_t
        wait_time = 1.0 / max_tps - use_time
        if Config.PERF_LOG:
            logger.debug(
                "notice_sync tick: %.2f ms, sessions=%d",
                use_time * 1000.0,
                len(session_list),
            )
        if use_time > 0.5:
            logger.debug(f"notice sync time: {use_time}")
        if wait_time < 0:
            continue
        if wait_time > 0:
            time.sleep(wait_time)


# 体力恢复节奏 = GlobalConfig.Player_Recover_Vitality_Second(600秒/点);
_vit_tick = False


_stamina_caps_cache = {}


def _stamina_caps(level):
    """按玩家等级查 Level.player_level 的体力/精力上限, 表缺失兜底 150/800"""
    # Level 表是静态的 (res_loader.init() 后不变) -- cache per level,
    # menggantikan linear scan tiap pemain tiap stamina tick.
    cached = _stamina_caps_cache.get(level)
    if cached is not None:
        return cached
    for e in res["Level"]["player_level"]["datas"]:
        if e["i_d"] == level:
            caps = (
                e.get("player_vitality", Config.VITALITY_MAX_FALLBACK),
                e.get("player_energy", Config.ENERGY_MAX_FALLBACK),
            )
            _stamina_caps_cache[level] = caps
            return caps
    caps = (Config.VITALITY_MAX_FALLBACK, Config.ENERGY_MAX_FALLBACK)
    _stamina_caps_cache[level] = caps
    return caps


def _stamina_sync(session_list):
    global _vit_tick
    _vit_tick = not _vit_tick

    for session in session_list:
        if session.running and session.logged_in:
            row = db.get_players_info(session.player_id, "level")
            vit_cap, energy_cap = _stamina_caps(row[0] if row else 0)
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            # 与领奖/扣费共用该玩家的物品读改写锁(按玩家粒度, 不影响其他玩家)
            with items_util.player_lock(session.player_id):
                for item_id, add, cap in (
                    (10, 1 if _vit_tick else 0, vit_cap),  # 体力
                    (11, 5, energy_cap),  # 精力
                ):
                    item_b = db.get_item_detail(session.player_id, item_id)
                    if not item_b:
                        continue  # 从未持有则不自然恢复
                    item = pack.items.add()
                    item.ParseFromString(item_b)
                    num = item.main_item.base_item.num
                    new_num = min(num + add, cap) if num < cap else num
                    if new_num != num:
                        item.main_item.base_item.num = new_num
                        db.set_item_detail(
                            session.player_id, item.SerializeToString(), item_id
                        )
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
