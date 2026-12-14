"""动作/表情解锁的统一入口。

持久化沿用 kv(ns=actions, k=ids), 值为 "action_id:expire_ms,..." (毫秒到期时间);
解锁后向该玩家在线会话推送 AchieveActionUnLockNotice(2010), 离线玩家在登录时补推。
"""

import threading
import time

from config import Config
from network.msg_id import MsgId
from proto.net_pb2 import AchieveActionUnLockNotice, StatusCode
from server.scene_data import get_session
import utils.db as db
from utils.res_loader import res

KV_NS = "actions"
KV_KEY = "ids"

# 动作解锁的读-改-写由多个 handler(GIL 之外的线程池)和控制台命令并发触发
_lock = threading.RLock()


def now_ms():
    return int(time.time() * 1000)


def default_expire_ms():
    return int((time.time() + Config.ACTION_VALID_SECONDS) * 1000)


def _parse(raw):
    """读取未过期的 {action_id: expire_ms}, 容忍历史数据中的坏项。"""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "ignore")
    actions = {}
    now = now_ms()
    for entry in (raw or "").split(","):
        aid, sep, exp = entry.partition(":")
        if not sep:
            continue
        try:
            action_id, expire_ms = int(aid), int(exp)
        except ValueError:
            continue
        if expire_ms > now:  # 顺带清理过期项
            actions[action_id] = expire_ms
    return actions


def load(player_id):
    """返回玩家当前有效的解锁字典 {action_id: expire_ms}。"""
    return _parse(db.get_kv(player_id, KV_NS, KV_KEY, b""))


def is_learned(player_id, action_id):
    try:
        return int(action_id) in load(player_id)
    except (TypeError, ValueError):
        return False


def all_action_ids():
    """Action.action_info 中配置的全部动作 id。"""
    return tuple(
        int(a["i_d"])
        for a in res.get("Action", {}).get("action_info", {}).get("datas", [])
        if isinstance(a, dict) and str(a.get("i_d", "")).lstrip("+-").isdigit()
    )


def unlock(player_id, action_ids, expire_ms=None):
    """持久化解锁, 返回 {action_id: expire_ms} 供通知使用。

    已有解锁只延长不缩短; expire_ms 默认 Config.ACTION_VALID_SECONDS 之后。
    """
    if expire_ms is None:
        expire_ms = default_expire_ms()
    expire_ms = int(expire_ms)
    ids = sorted({int(a) for a in action_ids})

    with _lock:
        actions = load(player_id)
        result = {}
        for action_id in ids:
            old_expire = actions.get(action_id, 0)
            if expire_ms > old_expire:
                actions[action_id] = expire_ms
            result[action_id] = actions[action_id]
        db.set_kv(
            player_id,
            KV_NS,
            KV_KEY,
            ",".join(f"{a}:{e}" for a, e in sorted(actions.items())).encode(),
        )
    return result


def make_notice(actions):
    notice = AchieveActionUnLockNotice()
    notice.status = StatusCode.StatusCode_OK
    for action_id, expire_ms in actions.items():
        notice.study_action[int(action_id)] = int(expire_ms)
    return notice


def send_notice(player_id, actions, sessions=None):
    """把解锁状态推送给该玩家的在线会话, 返回实际推送的会话数。"""
    if not actions:
        return 0
    notice = make_notice(actions)
    if sessions is None:
        sessions = [s for s in get_session() if s.player_id == player_id]
    count = 0
    for session in sessions:
        session.send(MsgId.AchieveActionUnLockNotice, notice, 0)  # 2010
        count += 1
    return count


def sync_on_login(session):
    """登录后补推仍在有效期内的解锁(离线期间被授予的动作)。"""
    return send_notice(session.player_id, load(session.player_id), [session])
