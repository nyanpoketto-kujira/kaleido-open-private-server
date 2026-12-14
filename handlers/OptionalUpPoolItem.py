from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import pickle

from proto.net_pb2 import (
    OptionalUpPoolItemReq,
    OptionalUpPoolItemRsp,
    StatusCode,
)

import utils.db as db
from utils.res_loader import res


@packet_handler(MsgId.OptionalUpPoolItemReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = OptionalUpPoolItemReq()
        req.ParseFromString(data)

        rsp = OptionalUpPoolItemRsp()
        rsp.status = StatusCode.StatusCode_OK

        # 自选UP物品: 持久化到 kv, 重登不丢
        db.set_kv(
            session.player_id,
            "gacha_optional_up",
            str(req.gacha_id),
            pickle.dumps({"item_id": req.item_id, "pool_id": req.poo_id}),
        )
        rsp.info.gacha_id = req.gacha_id
        rsp.info.gacha_times = db.get_total_gacha_num(session.player_id, req.gacha_id)
        # Cap comes from the banner's max_times (same rule as Gacha._gt_cap),
        # not a hardcoded 70: banner 1000 caps at 50.
        _gt_cap = next(
            (
                int(e.get("max_times") or 70)
                for e in res["Gacha"]["info"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == req.gacha_id
            ),
            70,
        )
        rsp.info.guarantee = max(
            0, _gt_cap - db.get_gacha_guarantee(session.player_id, req.gacha_id)
        )
        rsp.info.optional_up_item = req.item_id
        rsp.info.choose_pool_id = req.poo_id

        session.send(MsgId.OptionalUpPoolItemRsp, rsp, packet_id)  # 2207,2208
