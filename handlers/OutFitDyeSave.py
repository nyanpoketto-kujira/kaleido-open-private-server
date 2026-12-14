from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    OutFitDyeSaveReq,
    OutFitDyeSaveRsp,
    ItemDetail,
    PackNotice,
    StatusCode,
)

import utils.db as db


@packet_handler(MsgId.OutFitDyeSaveReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OutFitDyeSaveReq()
        req.ParseFromString(data)

        rsp = OutFitDyeSaveRsp()
        pack = None

        if req.is_save_dye_result:
            pack = PackNotice()
            pack.status = StatusCode.StatusCode_OK
            # DYE 1x: menyimpan hasil dye GRATIS (upstream b71e311).
            # Biaya save 100 starstone (Fashion_Customize_Color_Price
            # + top-up rhombite) DIHAPUS: dye sudah dibayar saat roll
            # (OutfitDye, 1x per dye); save hanya menulis warna ke
            # scheme. BISA DIVETO nyanpo sebelum restart.
        rsp.status = StatusCode.StatusCode_OK

        if req.is_save_dye_result:
            rsp.scheme_index = req.scheme_index
            rsp.pos_color.CopyFrom(session.color_data[2])
            rsp.is_save_dye_result = True
            outfit = ItemDetail()
            outfit.ParseFromString(db.get_item_detail(session.player_id, req.outfit_id))
            find = False
            for color in outfit.main_item.outfit.dye_schemes[req.scheme_index].colors:
                if color.pos == req.pos:
                    color.red = session.color_data[2].red
                    color.green = session.color_data[2].green
                    color.blue = session.color_data[2].blue
                    find = True
                    break
            if not find:
                color = outfit.main_item.outfit.dye_schemes[
                    req.scheme_index
                ].colors.add()
                color.CopyFrom(session.color_data[2])
                color.pos = req.pos
            db.set_item_detail(
                session.player_id, outfit.SerializeToString(), req.outfit_id
            )
            rsp.items.add().CopyFrom(outfit)
        session.send(MsgId.OutFitDyeSaveRsp, rsp, packet_id)
        if pack is not None:
            pack.items.add().CopyFrom(outfit)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
