import logging

from utils import achieve_track as _at

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    RiddleStateUpdateReq,
    RiddleStateUpdateRsp,
    StatusCode,
    PackNotice,
)

import utils.db as db
from utils.res_loader import res
from utils.reward_resolver import resolve_reward
from utils import item_mgr
from handlers.GamePlayReward import create_gameplay_reward_chest

"""
# 谜题状态更新 1323 1324
Riddle.riddle: 100 个场景解谜(翻鼓/铃铛/绣球等, 文案见 string_riddle),
reward_pool_i_d 首通奖励 / repeat_reward_pool_i_d 重复奖励(均为 Reward.reward_pool)。
完成状态持久化于 kv(ns=riddle), 首次通关发首通池, 之后发重复池。
Peti hadiah解谜: first-clear SAJA dibuatkan peti dinamis (box 3001,
pola sama seperti ChallengeStateUpdate ke-15) — lihat catatan di handle().
"""

logger = logging.getLogger(__name__)


@packet_handler(MsgId.RiddleStateUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = RiddleStateUpdateReq()
        req.ParseFromString(data)

        rsp = RiddleStateUpdateRsp()
        rsp.status = StatusCode.StatusCode_BAD_REQ

        # 谜题配置校验
        cfg = next(
            (
                e
                for e in res["Riddle"]["riddle"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == req.riddle_id
            ),
            None,
        )
        if cfg is None:
            logger.info(
                "RiddleStateUpdate player=%s riddle_id=%s state=%s is_win=%s status=%s",
                session.player_id,
                req.riddle_id,
                req.battle_state,
                req.is_win,
                rsp.status,
            )
            session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)
            return

        rsp.status = StatusCode.StatusCode_OK
        riddle_data = rsp.riddle_data
        riddle_data.riddle_id = req.riddle_id
        riddle_data.state = req.battle_state
        riddle_data.is_win = req.is_win

        # 成就: 空间修复者105(按世界/场景) / 聪明过人118(解谜总数)
        # (在回包前计数, 保证 AchieveNotice 先于 Rsp 到达客户端)
        if req.is_win:
            _at.report(session, "riddle_done")

        # Peti hadiah解谜 — first-clear SAJA (anti-farming, pola sama
        # seperti ChallengeStateUpdate ke-15).
        # BUG LAMA (ditemukan 7 Des 2026, Ball Launch 300002): handler ini
        # TIDAK PERNAH membuat peti dinamis — rsp hanya membawa box_id
        # fallback 1001 dari riddle_treasure_box (i_d 1001/1002/2001/2002
        # tidak pernah cocok dengan riddle_id) + index 0 (tidak pernah
        # diisi), tanpa satu pun penulisan dyn_box. Client lalu mencoba
        # membuka dynamic index 0 -> TREASURE_BOX_NOT_EXIST (841).
        # Bukti: kv riddle Kuroka 300002=1 dan 400001=1 (menang TERCATAT,
        # hadiah pool 192x10 masuk) tapi dyn_box tidak pernah bertambah +
        # dua baris NOT_EXIST index 0 (30 Nov 11:14, 6 Des 10:43).
        # "Ball Launch" adalah RIDDLE (StringRiddle ID 3, TemariTransfer
        # 300001-300003), BUKAN Challenge AttackBalloon 400001/400002 —
        # jadi fix peti Challenge ke-15 (1321) tidak pernah menyentuhnya.
        # Repeat win: tanpa peti (rsp kosong = tanpa peti), pool repeat
        # tetap diberikan di bawah seperti biasa.
        first = req.is_win and not db.get_kv(
            session.player_id, "riddle", str(req.riddle_id)
        )
        chest = None
        if first:
            chest = create_gameplay_reward_chest(
                session.player_id, 1001  # reward_id default -> box 3001
            )
            if chest is not None:
                box_id, idx = chest
                rsp.dynamic_treasure_box_base_info.box_id = box_id
                rsp.dynamic_treasure_box_base_info.index = idx
                logger.info(
                    "RiddleFinishGameplayChest player=%s riddle_id=%s box_id=%s index=%s",
                    session.player_id,
                    req.riddle_id,
                    box_id,
                    idx,
                )
        logger.info(
            "RiddleStateUpdate player=%s riddle_id=%s state=%s is_win=%s first=%s chest=%s",
            session.player_id,
            req.riddle_id,
            req.battle_state,
            req.is_win,
            first,
            chest,
        )

        session.send(MsgId.RiddleStateUpdateRsp, rsp, packet_id)

        if not req.is_win:
            return

        # 通关奖励: 首通 reward_pool_i_d, 重复 repeat_reward_pool_i_d
        pool_id = (
            cfg.get("reward_pool_i_d") if first else cfg.get("repeat_reward_pool_i_d")
        )
        db.set_kv(session.player_id, "riddle", str(req.riddle_id), 1)
        if not pool_id:
            return

        row = db.get_players_info(session.player_id, "level")
        reward_list = resolve_reward(pool_id, row[0] if row else 0)
        if not reward_list:
            return
        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        item_mgr.grant_items(
            session.player_id,
            reward_list,
            pack_notice=pack,
            session=session,
        )
        session.send(MsgId.PackNotice, pack, 0)
