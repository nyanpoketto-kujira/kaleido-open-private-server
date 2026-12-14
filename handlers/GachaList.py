from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import pickle
from datetime import datetime

from proto.net_pb2 import GachaListReq, GachaListRsp, StatusCode
from utils.res_loader import res
from config import Config
import utils.db as db


@packet_handler(MsgId.GachaListReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        rsp = GachaListRsp()
        rsp.status = StatusCode.StatusCode_OK
        rows = {row["i_d"]: row for row in res["Gacha"]["info"]["datas"]}
        pool_ids = {
            e.get("i_d")
            for e in res["Gacha"]["pool"]["datas"]
            if isinstance(e, dict)
        }
        now = datetime.now()
        for gacha_id in Config.GACHA_VISIBLE_IDS:
            data = rows.get(gacha_id)
            if not data:
                continue
            # Skip banners with no pool: a pull there always fails CFG_NOT_FOUND.
            if gacha_id not in pool_ids:
                continue
            # Skip expired banners (no window = always open).
            closing = data.get("closing_time")
            if closing:
                try:
                    if now > datetime.strptime(closing, "%Y-%m-%d %H:%M:%S"):
                        continue
                except ValueError:
                    pass
            tmp = rsp.gachas.add()
            tmp.gacha_id = data["i_d"]
            tmp.gacha_times = db.get_total_gacha_num(session.player_id, data["i_d"])
            if data.get("big_guarantee_pool_i_d"):
                cap = int(data.get("max_times", 0) or 70)
                tmp.guarantee = max(
                    0, cap - db.get_gacha_guarantee(session.player_id, data["i_d"])
                )
            # 自选UP物品(OptionalUpPoolItem 持久化)
            raw = db.get_kv(session.player_id, "gacha_optional_up", str(data["i_d"]))
            if raw:
                # KV korup / bukan dict tidak boleh menjatuhkan daftar
                # banner: abaikan pilihan UP itu (seperti _guaranteed_pick
                # di Gacha.py yang fallback ke random pick).
                try:
                    up = pickle.loads(raw)
                except Exception:
                    up = None
                if isinstance(up, dict):
                    try:
                        tmp.optional_up_item = int(up.get("item_id") or 0)
                        tmp.choose_pool_id = int(up.get("pool_id") or 0)
                    except (TypeError, ValueError):
                        pass
        session.send(MsgId.GachaListRsp, rsp, packet_id)  # 1443,1444
