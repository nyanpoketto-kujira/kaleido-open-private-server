import logging

from config import Config
import itertools
import threading
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    PlaceCampFireReq,
    PlaceCampFireRsp,
    PlaceCampFireNotice,
    RemoveCampFireNotice,
    ItemDetail,
    PackNotice,
    StatusCode,
)
from server.scene_data import get_session

import utils.db as db
from utils import item_mgr
from utils.pb_create import make_item
from utils.res_loader import res
from proto.net_pb2 import CampFire

logger = logging.getLogger(__name__)

camp_fire_lock = threading.Lock()
_id_iter = itertools.count(1)


def _key(scene, channel, fid):
    return f"{scene}:{channel}:{fid}"


# --- action campfire -> item yang dipotong (dari data, bukan tebakan) ---
# Action.json: hanya action 1050/1051/1052 yang anim_prefab-nya "放篝火".
# Expression.json, ekspresi 1050, expression_group_info:
#   action 1050 <- item 2050 x1; 1051 <- 2051 x1; 1052 <- 2052 x1.
# Dipakai bila res belum termuat saat builder dipanggil.
_CAMPFIRE_ACTION_ITEMS_FALLBACK = {1050: (2050, 1), 1051: (2051, 1), 1052: (2052, 1)}

_campfire_action_items_cache = None


def _campfire_action_items():
    """{action_id: (item_id, count)} untuk penempatan campfire.

    Dibangun dari res (Action.json + Expression.json) saat pertama dipakai;
    fallback ke tabel literal di atas (turunan data yang sama) bila res
    belum termuat / datanya kosong.
    """
    global _campfire_action_items_cache
    if _campfire_action_items_cache is not None:
        return _campfire_action_items_cache
    mapping = {}
    try:
        actions = res.get("Action", {}).get("action_info", {}).get("datas", ())
        campfire_actions = {
            e.get("i_d")
            for e in actions
            if "放篝火" in (e.get("anim_prefab") or "")
        }
        exprs = res.get("Expression", {}).get("expression", {}).get("datas", ())
        for e in exprs:
            for g in e.get("expression_group_info") or ():
                aid = g.get("action_i_d")
                if aid in campfire_actions and g.get("need_item_i_d"):
                    mapping[aid] = (
                        g["need_item_i_d"],
                        int(g.get("need_item_count") or 1),
                    )
    except Exception:
        mapping = {}
    if not mapping:
        mapping = dict(_CAMPFIRE_ACTION_ITEMS_FALLBACK)
    _campfire_action_items_cache = mapping
    return mapping


def _load_scene(scene, channel):
    """Muat campfire aktif di (scene, channel); kembalikan (fires, expired_ids).

    Api yang sudah lewat TTL dihapus dari KV dan id-nya dikembalikan agar
    pemanggil bisa menyiarkan RemoveCampFireNotice — client yang hanya
    me-append isi PlaceCampFireNotice tidak akan menghapus api itu sendiri.
    """
    now_ms = int(time.time() * 1000)
    out = {}
    expired = []
    for k in db.get_kv_keys(0, Config.CAMPFIRE_NAMESPACE):
        if not k.startswith(f"{scene}:{channel}:"):
            continue
        raw = db.get_kv(0, Config.CAMPFIRE_NAMESPACE, k)
        if not raw:
            continue
        cf = CampFire()
        cf.ParseFromString(raw)
        if cf.place_time + Config.CAMPFIRE_TTL_MS < now_ms:
            db.del_kv(0, Config.CAMPFIRE_NAMESPACE, k)
            expired.append(cf.id)
            continue
        out[cf.id] = cf
    return out, expired


def _broadcast_removals(scene, channel, expired_ids):
    """Siaran RemoveCampFireNotice ke semua sesi di (scene, channel).

    Dipanggil DI LUAR camp_fire_lock, setelah _load_scene memangkas api
    kedaluwarsa — agar client menghapus api itu walau pemain diam di scene
    dan tidak pernah memicu sync lagi. Tanpa id kedaluwarsa, tidak mengirim
    apa-apa. 1 baris log per pemangkasan.
    """
    if not expired_ids:
        return
    notice = RemoveCampFireNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.camp_fire_id.extend(expired_ids)
    for s in get_session():
        if s.scene_id == scene and s.channel_id == channel:
            s.send(MsgId.RemoveCampFireNotice, notice, 0)  # 1926
    logger.info(
        "CampFireExpire scene_id=%s channel_id=%s ids=%s",
        scene,
        channel,
        expired_ids,
    )


def _next_id(existing):
    """场景内自增(取现有最大+1), 跨重启不冲突"""
    return max(existing.keys(), default=0) + 1


def _log_place(session, action_id, item_id, have, status, fire_id, count):
    """Satu baris log per percobaan penempatan, termasuk early-return
    (BAD_REQ / ITEM_NOT_ENOUGH) — sebelumnya kegagalan tidak meninggalkan
    jejak sama sekali."""
    logger.info(
        "PlaceCampFire player=%s scene_id=%s channel_id=%s action_id=%s "
        "item_id=%s have=%s status=%s id=%s count=%s",
        session.player_id,
        session.scene_id,
        session.channel_id,
        action_id,
        item_id,
        have,
        status,
        fire_id,
        count,
    )


def sync_campfires_to(session):
    """Kirim daftar campfire aktif di (scene, channel) sesi ke sesi itu.

    Dipanggil saat login / pindah scene agar pemain yang masuk belakangan
    tetap melihat campfire yang sudah dipasang (sebelumnya campfire hanya
    disiarkan pada detik penempatan). Notice selalu dikirim walau daftar
    kosong, agar client bisa membersihkan state scene/channel lama.
    Memanggil _load_scene juga memangkas api yang sudah lewat TTL; api yang
    terpangkas disiarkan sebagai RemoveCampFireNotice ke semua sesi di
    scene+channel itu (lihat _broadcast_removals).
    """
    with camp_fire_lock:
        fires, expired = _load_scene(session.scene_id, session.channel_id)
    _broadcast_removals(session.scene_id, session.channel_id, expired)
    notice = PlaceCampFireNotice()
    notice.status = StatusCode.StatusCode_OK
    for cf in fires.values():
        notice.camp_fires.add().CopyFrom(cf)
    session.send(MsgId.PlaceCampFireNotice, notice, 0)  # 1916
    logger.info(
        "CampFireSync player=%s scene_id=%s channel_id=%s count=%s",
        session.player_id,
        session.scene_id,
        session.channel_id,
        len(fires),
    )


@packet_handler(MsgId.PlaceCampFireReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = PlaceCampFireReq()
        req.ParseFromString(data)

        rsp = PlaceCampFireRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.camp_fire.pos.CopyFrom(req.pos)
        rsp.camp_fire.rot.CopyFrom(req.rot)
        rsp.camp_fire.player_id = session.player_id
        rsp.camp_fire.place_time = int(time.time() * 1000)
        rsp.camp_fire.action_id = req.action_id

        # (a) Tagih 1 item campfire milik pemasang SEBELUM menempatkan.
        # action_id -> item dari Expression.json (ekspresi 1050):
        #   1050 <- 2050, 1051 <- 2051, 1052 <- 2052 (masing-masing x1).
        # Potong dari tas utama (db items); item di Temporary Backpack tidak
        # dipotong — jalur temp-pack sudah ditolak guard ItemUse yang live.
        # Baca-potong dalam satu player_lock agar atomik: consume_items memakai
        # lock yang sama dan tidak reentrant, jadi potong manual di sini
        # (pola PlayerVitalityBuy/OutFitDyeSave). Gagal = tanpa potongan
        # apa pun dan tanpa penempatan.
        item_id, need = _campfire_action_items().get(req.action_id, (0, 0))
        if not item_id:
            rsp.status = StatusCode.StatusCode_BAD_REQ
            _log_place(session, req.action_id, 0, 0, rsp.status, 0, 0)
            session.send(MsgId.PlaceCampFireRsp, rsp, packet_id)
            return
        _charged = False
        _have = 0
        _pack_notice = None
        with item_mgr.player_lock(session.player_id):
            detail = ItemDetail()
            raw = db.get_item_detail(session.player_id, item_id)
            if raw:
                detail.ParseFromString(raw)
            else:
                make_item(item_id, 0, session.player_id, detail)
            _have = detail.main_item.base_item.num
            if _have >= need:
                detail.main_item.base_item.num -= need
                db.set_item_detail(
                    session.player_id, detail.SerializeToString(), item_id, None
                )
                _charged = True
                _pack_notice = PackNotice()
                _pack_notice.status = StatusCode.StatusCode_OK
                _pack_notice.items.add().CopyFrom(detail)
        if not _charged:
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            _log_place(session, req.action_id, item_id, _have, rsp.status, 0, 0)
            session.send(MsgId.PlaceCampFireRsp, rsp, packet_id)
            return

        with camp_fire_lock:
            fires, expired = _load_scene(session.scene_id, session.channel_id)
            rsp.camp_fire.id = _next_id(fires)
            fires[rsp.camp_fire.id] = rsp.camp_fire
            db.set_kv(
                0,
                Config.CAMPFIRE_NAMESPACE,
                _key(session.scene_id, session.channel_id, rsp.camp_fire.id),
                rsp.camp_fire.SerializeToString(),
            )

        session.send(MsgId.PlaceCampFireRsp, rsp, packet_id)  # 1913,1914

        notice = PlaceCampFireNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.camp_fires.add().CopyFrom(rsp.camp_fire)
        for s in get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.PlaceCampFireNotice, notice, 0)  # 1916
        _broadcast_removals(session.scene_id, session.channel_id, expired)
        if _pack_notice is not None:
            session.send(MsgId.PackNotice, _pack_notice, 0)
        _log_place(
            session,
            req.action_id,
            item_id,
            _have,
            rsp.status,
            rsp.camp_fire.id,
            len(fires),
        )
