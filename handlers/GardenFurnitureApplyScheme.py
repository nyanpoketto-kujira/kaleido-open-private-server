import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GardenFurnitureApplySchemeReq,
    GardenFurnitureApplySchemeRsp,
    GardenFurnitureBatchUpdateNotice,
    FurnitureDetailsInfo,
    PackNotice,
    StatusCode,
)
import utils.db as db
from utils import item_mgr
import utils.garden_state as garden_state
from server.scene_data import get_session

logger = logging.getLogger(__name__)

"""
# 应用家具布置方案 2617 2618 -> 2614
"""


@packet_handler(MsgId.GardenFurnitureApplySchemeReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GardenFurnitureApplySchemeReq()
        req.ParseFromString(data)

        rsp = GardenFurnitureApplySchemeRsp()
        rsp.scheme_id = req.scheme_id

        scheme = garden_state.get_scheme(session.player_id, req.scheme_id)
        if scheme is None:
            # 方案不存在(内存态, 重启后丢失)
            logger.info(
                "GardenApplyScheme ditolak(scheme tidak ada): player=%s scene=%s channel=%s scheme_id=%s",
                session.player_id,
                session.scene_id,
                session.channel_id,
                req.scheme_id,
            )
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(
                MsgId.GardenFurnitureApplySchemeRsp, rsp, packet_id
            )  # 2617,2618
            return

        rsp.status = StatusCode.StatusCode_OK

        # Tiap furniture dalam scheme mengonsumsi 1 item dari tas (sama seperti
        # pasang satu furniture, PlaceFurniture). Validasi dulu, eksekusi
        # belakangan (validate-then-execute): kebutuhan dihitung dari snapshot
        # scheme, ketersediaan diproyeksikan = isi tas sekarang + yang akan
        # di-refund langkah clear di bawah. Kurang satu pun -> tolak SELURUH
        # apply tanpa perubahan apa pun (furniture lama tetap terpasang, tas
        # tidak berubah). Tanpa ini, clear (refund) + apply berulang mencetak
        # item.
        _need = {}
        for _fid, _blob in scheme["furnitures"]:
            _d = FurnitureDetailsInfo()
            _d.ParseFromString(_blob)
            if _d.furniture_item_id:
                _need[_d.furniture_item_id] = _need.get(_d.furniture_item_id, 0) + 1
        _refund = {}
        for _row in db.get_furniture(session.scene_id, session.channel_id):
            if _row[2] == session.player_id:
                _d = FurnitureDetailsInfo()
                _d.ParseFromString(_row[-1])
                if _d.furniture_item_id:
                    _refund[_d.furniture_item_id] = _refund.get(_d.furniture_item_id, 0) + 1
        _kurang = {}
        for _item, _n in _need.items():
            _ada = item_mgr.get_num(session.player_id, _item) + _refund.get(_item, 0)
            if _n > _ada:
                _kurang[_item] = _n - _ada
        if _kurang:
            logger.info(
                "GardenApplyScheme ditolak(item tidak cukup): player=%s scene=%s channel=%s scheme_id=%s butuh=%s kurang=%s",
                session.player_id,
                session.scene_id,
                session.channel_id,
                req.scheme_id,
                _need,
                _kurang,
            )
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.GardenFurnitureApplySchemeRsp, rsp, packet_id)  # 2617,2618
            return

        # 清空当前场景内自己放置的家具(归还家具道具到背包:
        # 放置时每件已从背包消耗 1 个, 否则家具永久丢失)
        _deleted_ids = []
        for row in db.get_furniture(session.scene_id, session.channel_id):
            if row[2] == session.player_id:
                details = FurnitureDetailsInfo()
                details.ParseFromString(row[-1])
                db.del_furniture(
                    session.scene_id, session.channel_id, session.player_id, row[3]
                )
                if details.furniture_item_id:
                    item_mgr.grant_items(
                        session.player_id,
                        [(details.furniture_item_id, 1)],
                        session=session,
                    )
                _deleted_ids.append(row[3])

        # Konsumsi item scheme (1 per furniture). Refund clear di atas sudah
        # masuk tas, jadi furniture yang dipasang ulang dari scheme bersifat
        # netral; sisanya diambil dari tas. consume_items memvalidasi ulang
        # di bawah player_lock (all-or-nothing). Bila gagal (balapan dengan
        # handler lain), batalkan apply saja — taman sudah kosong tapi semua
        # item sudah kembali ke tas, jadi tidak ada item hilang maupun tercetak.
        _pack = PackNotice()
        _pack.status = StatusCode.StatusCode_OK
        if _need and not item_mgr.consume_items(
            session.player_id,
            [(item_id, n) for item_id, n in _need.items()],
            pack_notice=_pack,
            session=session,
        ):
            logger.warning(
                "GardenApplyScheme batal(konsumsi gagal pasca-refund): player=%s scene=%s channel=%s scheme_id=%s butuh=%s dihapus=%s",
                session.player_id,
                session.scene_id,
                session.channel_id,
                req.scheme_id,
                _need,
                _deleted_ids,
            )
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.GardenFurnitureApplySchemeRsp, rsp, packet_id)  # 2617,2618
            return
        if _pack.items:
            session.send(MsgId.PackNotice, _pack, 0)

        # 写回方案快照
        notice = GardenFurnitureBatchUpdateNotice()
        notice.status = StatusCode.StatusCode_OK
        notice.player_id = session.player_id
        _added_ids = []
        for furniture_id, blob in scheme["furnitures"]:
            db.set_furniture(
                session.scene_id,
                session.channel_id,
                session.player_id,
                furniture_id,
                blob,
            )
            notice.new_furniture_list.add().ParseFromString(blob)
            _added_ids.append(furniture_id)
        notice.furniture_point_num = len(scheme["furnitures"])
        _sisa = {item: item_mgr.get_num(session.player_id, item) for item in _need}
        logger.info(
            "GardenApplyScheme player=%s scene=%s channel=%s scheme_id=%s dihapus=%s ditambah=%s dipotong=%s sisa=%s",
            session.player_id,
            session.scene_id,
            session.channel_id,
            req.scheme_id,
            _deleted_ids,
            _added_ids,
            _need,
            _sisa,
        )

        session.send(MsgId.GardenFurnitureApplySchemeRsp, rsp, packet_id)  # 2617,2618

        # 通知同场景频道玩家家具批量更新
        for s in get_session():
            if s.scene_id == session.scene_id and s.channel_id == session.channel_id:
                s.send(MsgId.GardenFurnitureBatchUpdateNotice, notice, 0)  # 2614
