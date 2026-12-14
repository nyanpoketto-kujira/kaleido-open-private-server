import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId


from proto.net_pb2 import (
    GetAchieveOneGroupRsp,
    GetAchieveOneGroupReq,
    Achieve,
    StatusCode,
)
import utils.db as db
from utils import achieve_track
from utils.res_loader import res

logger = logging.getLogger(__name__)


def _log_list(session, req, rsp):
    """Satu baris log per tarikan grup achievement (1761)."""
    logger.info(
        "GetAchieveOneGroup player=%s group_id=%s is_reward=%s rewarded=%s",
        session.player_id,
        req.group_id,
        rsp.is_reward,
        list(rsp.current_group_achieve_info.rewarded_achieve_id_lst),
    )


@packet_handler(MsgId.GetAchieveOneGroupReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetAchieveOneGroupReq()
        req.ParseFromString(data)

        rsp = GetAchieveOneGroupRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.current_group_achieve_info.group_id = req.group_id
        # 组奖励领取状态(与 GetAchieveGroupAward 同存储)
        rsp.is_reward = req.group_id in {
            int(k) for k in db.get_claimed(session.player_id, "achieve_group")
        }
        group = next(
            (
                row
                for row in res["AchieveQuest"]["achieve_quest_group"]["datas"]
                if row.get("i_d") == req.group_id
            ),
            None,
        )
        if group:
            achieve_ids = [
                info["achieve_condition_i_d"]
                for info in group.get("achieve_quest_group_info") or ()
                if isinstance(info, dict) and info.get("achieve_condition_i_d")
            ]
            achieve_track.sync_scoped_progress(session, achieve_ids)
            # State klaim per-achievement (claimed_rewards system=
            # 'achieve_one', ditulis GetOneAchieveAward 1759). Field
            # rewarded_achieve_id_lst ada di proto sejak awal tapi
            # tidak pernah diisi handler ini, sehingga client tidak
            # pernah tahu achievement mana yang sudah diklaim dan
            # tombol Claim muncul lagi di setiap tarikan list.
            # Hanya id grup ini yang dikirim (field ini hidup di
            # dalam OneGroupAchieveInfo per-grup); urutan mengikuti
            # urutan config grup. Parsing toleran str/int seperti
            # GetAchieveGroupList.py (key TEXT di claimed_rewards).
            claimed_one = {
                int(k)
                for k in db.get_claimed(session.player_id, "achieve_one")
                if isinstance(k, int)
                or (isinstance(k, str) and k.strip().lstrip("+-").isdigit())
            }
            rsp.current_group_achieve_info.rewarded_achieve_id_lst.extend(
                aid for aid in achieve_ids if aid in claimed_one
            )
            for achieve_id in achieve_ids:
                achieve = db.get_achieve(session.player_id, achieve_id)
                if not achieve:
                    continue
                tmp = Achieve()
                tmp.ParseFromString(achieve)
                if tmp.count <= 0:
                    continue
                lst = rsp.current_group_achieve_info.achieve_lst.add()
                lst.ParseFromString(achieve)

        _log_list(session, req, rsp)
        session.send(MsgId.GetAchieveOneGroupRsp, rsp, packet_id)  # 1761,1762, 成就
