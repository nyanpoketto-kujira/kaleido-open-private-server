import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    Achieve,
    ChangeHeadReq,
    ChangeHeadRsp,
    EBagItemTag,
    ItemDetail,
    StatusCode,
)

import utils.db as db
from utils.res_loader import res

logger = logging.getLogger(__name__)


def _log_change_head(session, req, allowed_by, status):
    """Satu baris log per attempt — sebelumnya ChangeHead tanpa logging
    sama sekali, sehingga penolakan avatar buta total di console."""
    logger.info(
        "ChangeHead player=%s head=%s allowed_by=%s status=%s",
        session.player_id,
        req.head,
        allowed_by,
        status,
    )


_head_map_cache = None
_show_heads_cache = None
_achieve_target_cache = None


def _head_map():
    """{head_i_d: entry Head.json} — data statis, dibangun sekali."""
    global _head_map_cache
    if _head_map_cache is None:
        _head_map_cache = {
            h.get("head_i_d"): h
            for h in res.get("Head", {}).get("head", {}).get("datas", [])
            if h.get("head_i_d") is not None
        }
    return _head_map_cache


def _show_heads():
    """Head yang ditandai is_show — allowlist tampilan (perilaku lama)."""
    global _show_heads_cache
    if _show_heads_cache is None:
        _show_heads_cache = {
            h.get("head_i_d")
            for h in res.get("Head", {}).get("head", {}).get("datas", [])
            if h.get("is_show")
        }
    return _show_heads_cache


def _achieve_target(achieve_id):
    """count_param dari Achieve.json (default 1) — target penyelesaian."""
    global _achieve_target_cache
    if _achieve_target_cache is None:
        _achieve_target_cache = {
            d.get("i_d"): (d.get("count_param") or 1)
            for d in res.get("Achieve", {}).get("achieve", {}).get("datas", [])
            if d.get("i_d") is not None
        }
    return _achieve_target_cache.get(achieve_id, 1)


def _owned_heads(player_id):
    """Head yang dimiliki pemain — logika yang sama dengan UnlockHeadList:
    item tag-20 (EBagItemTag_Head) yang dimiliki."""
    owned = set()
    item = ItemDetail()
    for i in db.get_item_detail(player_id):
        item.ParseFromString(i)
        if item.main_item.item_tag == EBagItemTag.EBagItemTag_Head:
            owned.add(item.main_item.item_id)
    return owned


def _achieve_completed(player_id, achieve_id):
    """True bila achievement selesai (count >= count_param)."""
    if not achieve_id:
        return False
    blob = db.get_achieve(player_id, achieve_id)
    if not blob:
        return False
    a = Achieve()
    try:
        a.ParseFromString(blob)
    except Exception:
        return False
    return a.count >= _achieve_target(achieve_id)


@packet_handler(MsgId.ChangeHeadReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeHeadReq()
        req.ParseFromString(data)

        rsp = ChangeHeadRsp()

        # Gate berbasis kepemilikan (dulu: hanya is_show) — 167 dari 207
        # head adalah hasil achievement: sah dimiliki tapi tidak is_show,
        # sehingga selalu ditolak CFG_NOT_FOUND. Terima bila dimiliki
        # (item atau achievement selesai); is_show tetap jadi allowlist
        # tambahan (perilaku lama — mis. avatar default 41101).
        allowed_by = None
        if req.head in _owned_heads(session.player_id):
            allowed_by = "item"
        elif req.head in _show_heads():
            allowed_by = "is_show"
        else:
            entry = _head_map().get(req.head)
            cond_id = entry.get("achieve_condition_i_d") if entry else None
            if cond_id and _achieve_completed(session.player_id, cond_id):
                allowed_by = "achieve"

        if allowed_by is None:
            _log_change_head(
                session, req, "none", StatusCode.StatusCode_CFG_NOT_FOUND
            )
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ChangeHeadRsp, rsp, packet_id)
            return

        _log_change_head(session, req, allowed_by, StatusCode.StatusCode_OK)
        rsp.status = StatusCode.StatusCode_OK
        rsp.head = req.head

        session.avatar_id = req.head
        db.set_players_info(session.player_id, "head", session.avatar_id)

        session.send(MsgId.ChangeHeadRsp, rsp, packet_id)  # 更换头像 1528 1529
