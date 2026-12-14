import logging
import time

from utils import refresh

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ActivityQuestDataNotice,
    ActivityQuestRewardReq,
    ActivityQuestRewardRsp,
    ItemDetail,
    StatusCode,
    PackNotice,
)
import utils.db as db
from utils.res_loader import res
from utils import achieve_track, item_mgr
from utils.activity_state import active_instances

logger = logging.getLogger(__name__)

"""
# 活动任务领奖 1991 1992(官方抓包 pack0/pack6.0 实证)
- is_progress=False: param = 活动第几天(days)，批量领取该天已完成且未领奖的条件。
- is_progress=True: param=进度档位 index, 奖励取
  activity_quest_reward(经 activity_quest.activity_quest_reward_i_d)的
  activity_quest_reward_item[{index, condition_item_i_d/num,
  reward_item_i_d/num}], condition_item 为进度代币(如 6001), 仅校验持有量不扣除。
- 普通任务响应不填reward_id；按活动与成就ID去重，同一天可分多次领取。
"""


def _quest_row(activity_id):
    if (
        "ActivityQuest" in res
        and "activity_quest" in res["ActivityQuest"]
        and "datas" in res["ActivityQuest"]["activity_quest"]
    ):
        for row in res["ActivityQuest"]["activity_quest"]["datas"]:
            if row.get("i_d") == activity_id:
                return row
    return None


def _progress_reward_row(reward_id):
    if (
        "ActivityQuest" in res
        and "activity_quest_reward" in res["ActivityQuest"]
        and "datas" in res["ActivityQuest"]["activity_quest_reward"]
    ):
        for row in res["ActivityQuest"]["activity_quest_reward"]["datas"]:
            if row.get("i_d") == reward_id:
                return row
    return None


def _log_quest_reward(session, req, status):
    """Satu baris log per percobaan klaim ActivityQuest (1991)."""
    logger.info(
        "ActivityQuestReward player=%s activity_id=%s param=%s is_progress=%s status=%s",
        session.player_id,
        req.activity_id,
        req.param,
        req.is_progress,
        status,
    )


def _push_quest_notice(session, activity_id):
    """Dorong ulang ActivityQuestDataNotice untuk satu activity kind-0
    setelah klaim (sukses maupun 207), agar panel client berubah dalam
    sesi tanpa relog.

    Isi notice dibangun dengan logika yang sama persis dengan cabang
    kind==0 di send_login_notices (utils/activity_state.py); hanya
    activity yang diklaim yang dibangun ulang, bukan semua notice.
    Bila activity tidak aktif saat ini, tidak ada yang dikirim
    (klaimnya sendiri tetap sukses).
    """
    for aid, kind, template, start, end in active_instances():
        if aid != activity_id or kind != 0:
            continue
        notice = ActivityQuestDataNotice(status=StatusCode.StatusCode_OK)
        info = notice.info.add()
        info.activity_id, info.open_time, info.close_time = aid, start, end
        now = int(time.time())
        info.open_day = max(1, (now - start // 1000) // 86400 + 1) if start else 1
        for key in db.get_claimed(session.player_id, "activity_quest"):
            parts = key.split(":")
            if len(parts) == 3 and parts[0] == str(aid):
                if parts[1] == "progress":
                    tier = int(parts[2])
                    if 0 <= tier < 32:
                        info.progress_reward |= 1 << tier
                else:
                    info.reward_achieve.append(int(parts[2]))
        session.send(MsgId.ActivityQuestDataNotice, notice, 0)
        return


@packet_handler(MsgId.ActivityQuestRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ActivityQuestRewardReq()
        req.ParseFromString(data)

        rsp = ActivityQuestRewardRsp()
        rsp.param = req.param
        rsp.is_progress = req.is_progress

        row = _quest_row(req.activity_id)
        if row is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_quest_reward(session, req, rsp.status)
            session.send(MsgId.ActivityQuestRewardRsp, rsp, packet_id)  # 1991,1992
            return

        rewards = None
        claimed_achieves = []
        # Apakah ada achieve hari itu yang sudah selesai (terlepas dari
        # sudah/belum diklaim) -- dipakai untuk membedakan "tidak ada
        # yang baru" dari "sudah diklaim" di akhir handler.
        any_completed = False
        if req.is_progress:
            # 进度档位奖励(activity_quest_reward)
            reward_row = _progress_reward_row(row.get("activity_quest_reward_i_d"))
            if reward_row is not None:
                for it in reward_row.get("activity_quest_reward_item", ()):
                    if it.get("index") != req.param:
                        continue
                    # 进度条件: 持有 condition_item_i_d 达 condition_item_num(不扣除)
                    cond_item = it.get("condition_item_i_d", 0)
                    cond_num = it.get("condition_item_num", 0)
                    if cond_item and cond_num:
                        raw = db.get_item_detail(session.player_id, cond_item)
                        have = 0
                        if raw:
                            detail = ItemDetail()
                            detail.ParseFromString(raw)
                            have = detail.main_item.base_item.num
                        if have < cond_num:
                            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                            _log_quest_reward(session, req, rsp.status)
                            session.send(
                                MsgId.ActivityQuestRewardRsp, rsp, packet_id
                            )  # 1991,1992
                            return
                    if it.get("reward_item_i_d") and it.get("reward_item_num", 0) > 0:
                        rewards = [(it["reward_item_i_d"], it["reward_item_num"])]
                    break
        else:
            # param 是活动第几天，一次领取该天全部已完成、未领取的任务。
            items = row.get("activity_quest_achieve_items", ())
            totals = {}
            if any(item.get("days") == req.param for item in items):
                rewards = []
                for item in items:
                    aid = item.get("achieve_i_d")
                    if item.get("days") != req.param or not aid:
                        continue
                    target = achieve_track.target_of(aid)
                    if (
                        target is None
                        or achieve_track.progress(session.player_id, aid) < target
                    ):
                        continue
                    any_completed = True
                    if not db.try_claim(
                        session.player_id,
                        "activity_quest",
                        f"{req.activity_id}:achieve:{aid}",
                    ):
                        continue
                    claimed_achieves.append(aid)
                    for reward in item.get("activity_quest_item") or ():
                        item_id = reward.get("item_i_d")
                        count = reward.get("item_num", 0)
                        if item_id and count > 0:
                            totals[item_id] = totals.get(item_id, 0) + count
                rewards = list(totals.items())

        if rewards is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_quest_reward(session, req, rsp.status)
            session.send(MsgId.ActivityQuestRewardRsp, rsp, packet_id)  # 1991,1992
            return

        rsp.status = StatusCode.StatusCode_OK
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        if req.is_progress and not db.try_claim(
            session.player_id,
            "activity_quest",
            f"{req.activity_id}:progress:{req.param}",
        ):
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            _log_quest_reward(session, req, rsp.status)
            session.send(MsgId.ActivityQuestRewardRsp, rsp, packet_id)  # 1991,1992
            # REPEAT = tier sudah diklaim, tapi panel client masih basi:
            # notice 1990 selama ini hanya dikirim saat login. Dorong
            # ulang notice agar tombol Claim hilang tanpa relog. Grant
            # TIDAK diulang: try_claim sudah False, rewards tetap kosong,
            # status tetap 207.
            _push_quest_notice(session, req.activity_id)
            return
        if not req.is_progress and not claimed_achieves:
            if not any_completed:
                # Tidak ada achieve hari itu yang selesai: bukan duplikat,
                # melainkan belum ada yang bisa diklaim. Kembalikan FAIL
                # agar client tidak menampilkan "Repeat Rewards" yang
                # menyesatkan.
                rsp.status = StatusCode.StatusCode_FAIL
            else:
                # Semua achieve hari itu yang selesai sudah diklaim:
                # duplikat yang benar.
                rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            _log_quest_reward(session, req, rsp.status)
            session.send(MsgId.ActivityQuestRewardRsp, rsp, packet_id)
            if rsp.status == StatusCode.StatusCode_REPEAT_GET_REWARD:
                # REPEAT = achieve sudah diklaim, tapi panel client masih
                # basi: notice 1990 selama ini hanya dikirim saat login.
                # Dorong ulang notice agar tombol Claim hilang tanpa
                # relog. Grant TIDAK diulang.
                _push_quest_notice(session, req.activity_id)
            return
        with achieve_track.batch(session):
            item_mgr.grant_items(
                session.player_id,
                rewards,
                rsp_items=rsp.rewards,
                pack_notice=pack,
                session=session,
            )
            _log_quest_reward(session, req, rsp.status)
            session.send(MsgId.ActivityQuestRewardRsp, rsp, packet_id)
            if pack.items:
                session.send(MsgId.PackNotice, pack, 0)
        _push_quest_notice(session, req.activity_id)
