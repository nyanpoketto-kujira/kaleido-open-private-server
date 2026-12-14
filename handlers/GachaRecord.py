from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import json
import os

from proto.net_pb2 import GachaRecordReq, GachaRecordRsp, StatusCode
import utils.db as db


@packet_handler(MsgId.GachaRecordReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        # Parse request
        req = GachaRecordReq()
        req.ParseFromString(data)

        # Create response message
        rsp = GachaRecordRsp()

        rsp.status = StatusCode.StatusCode_OK
        rsp.gacha_id = req.gacha_id

        # Pagination riwayat (ukuran halaman 5 — sama dengan pembagi
        # total_page di bawah dan gachaPageSize OpenField). Client lama
        # mengirim page=0: samakan dengan halaman 1 (OpenField juga
        # memetakan 0 -> 1). Halaman di luar jangkauan mengembalikan daftar
        # kosong, bukan mengulang / melompati catatan.
        total = db.get_total_gacha_num(session.player_id, req.gacha_id)
        total_page = -(-total // 5)
        page = int(req.page) or 1
        if page < 1:
            page = 1
        rsp.page = page
        rsp.total_page = total_page

        if total_page and page > total_page:
            records = []
        else:
            records = db.get_gacha_records(
                session.player_id,
                req.gacha_id,
                page,
            )

        for item_id, gacha_time in records:
            rec = rsp.records.add()
            rec.gacha_id = req.gacha_id
            rec.item_id = item_id
            rec.gacha_time = gacha_time

        session.send(MsgId.GachaRecordRsp, rsp, packet_id)
