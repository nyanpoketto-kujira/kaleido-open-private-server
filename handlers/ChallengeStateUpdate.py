import logging

from utils import achieve_track as _at

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChallengeStateUpdateReq,
    ChallengeStateUpdateRsp,
    StatusCode,
    BattleState,
)

import utils.db as db
from utils.res_loader import res
from utils import item_mgr
from handlers.GamePlayReward import create_gameplay_reward_chest

logger = logging.getLogger(__name__)


@packet_handler(MsgId.ChallengeStateUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChallengeStateUpdateReq()
        req.ParseFromString(data)

        logger.info(
            "ChallengeStateUpdate player=%s scene=%s challenge_id=%s state=%s use_time=%s",
            session.player_id, session.scene_id, req.challenge_id, req.battle_state, req.use_time,
        )

        rsp = ChallengeStateUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK
        if req.battle_state == BattleState.Finish:
            challenge_b = db.get_challenge(
                session.player_id, session.scene_id, req.challenge_id
            )
            if challenge_b:
                rsp.challenge_data.ParseFromString(challenge_b)
                # Upstream 58bbfe7: hanya timpa best-time bila req valid
                # (use_time > 0) dan belum pernah Finish, atau best lama
                # 0, atau req lebih cepat dari best lama.
                if req.use_time > 0 and (
                    rsp.challenge_data.state != BattleState.Finish
                    or rsp.challenge_data.use_time == 0
                    or req.use_time < rsp.challenge_data.use_time
                ):
                    rsp.challenge_data.use_time = req.use_time
            else:
                rsp.challenge_data.challenge_id = req.challenge_id
                rsp.challenge_data.use_time = req.use_time
            rsp.challenge_data.state = BattleState.Finish
            star = 0
            asset = ""
            challenge_scene = None
            for i in res["Challenge"]["challenge"]["datas"]:
                if i["i_d"] == req.challenge_id:
                    asset = i.get("asset_full_name", "")
                    challenge_scene = i.get("scene_i_d")
                    star_rewards = {3: 1000, 2: 600, 1: 300}
                    # Upstream 58bbfe7: 协议用时为毫秒，配置的星级门槛为秒。
                    # use_time (ms) vs star_timerN (detik) -> kalikan
                    # threshold dengan 1000. Tanpa ini star hampir selalu
                    # 0 (mis. 90000 ms <= 60 salah) dan gold tak pernah
                    # dibuat. use_time 0 (tak valid) -> star tetap 0.
                    # (Peti tidak lagi mensyaratkan star>=1 sejak
                    # keputusan nyanpo 2026-12-05 — lihat gate peti di bawah.)
                    rsp.challenge_data.star = 0
                    if 0 < rsp.challenge_data.use_time <= i["star_timer3"] * 1000:
                        rsp.challenge_data.star = 3
                    elif 0 < rsp.challenge_data.use_time <= i["star_timer2"] * 1000:
                        rsp.challenge_data.star = 2
                    elif 0 < rsp.challenge_data.use_time <= i["star_timer1"] * 1000:
                        rsp.challenge_data.star = 1
                    star = rsp.challenge_data.star
                    break
            if star:
                item_mgr.grant_items(
                    session.player_id,
                    [(101, star_rewards[star])],
                    session=session,
                )
            # Peti hadiah mini-game: first-clear SAJA, tanpa syarat bintang.
            # Keputusan nyanpo 2026-12-05 (ikut aturan resmi dump client):
            # dump menjanjikan peti saat TAMAT tanpa syarat star>=1; gate
            # star>=1 lama adalah kebijakan server, bukan aturan resmi.
            # Gold tetap mengikuti star (finisher 0-bintang: peti ya,
            # gold tidak). Anti-farming tetap: satu peti per
            # (scene, challenge) first-clear.
            # challenge_b dimuat di awal cabang Finish, sebelum
            # set_challenge di akhir, jadi `not challenge_b` = first-clear.
            # Pemetaan "Ball Launch" (dump Challenge.json): Type 3
            # EChallengeType_AttackBallon — ID 400001/400002
            # (ChallengeAttackBalloon_1001/1002, TextID 4, NewChallengeType 3).
            if not challenge_b:
                created = create_gameplay_reward_chest(
                    session.player_id, 1001  # reward_id default -> box 3001
                )
                if created is not None:
                    box_id, idx = created
                    rsp.dynamic_treasure_box_base_info.box_id = box_id
                    rsp.dynamic_treasure_box_base_info.index = idx
                    logger.info(
                        "ChallengeFinishGameplayChest player=%s challenge_id=%s "
                        "star=%s box_id=%s index=%s",
                        session.player_id, req.challenge_id, star, box_id, idx,
                    )
            if challenge_b:
                logger.info(
                    "ChallengeFinishNoChest player=%s challenge_id=%s star=%s first_clear=%s",
                    session.player_id, req.challenge_id, star, not challenge_b,
                )
            # 成就: 完成竞速挑战101(TimeSpeed/TimeStar/TimeRun 竞速族) /
            # 完成世界挑战102(其余玩法), 按当前世界/场景计数

            racing = any(k in asset for k in ("TimeSpeed", "TimeStar", "TimeRun"))
            _at.report(
                session,
                "race_done" if racing else "world_challenge_done",
                match=challenge_scene,
            )
            db.set_challenge(
                session.player_id,
                session.scene_id,
                req.challenge_id,
                rsp.challenge_data.SerializeToString(),
            )
        else:
            rsp.challenge_data.challenge_id = req.challenge_id
            rsp.challenge_data.state = req.battle_state

        session.send(MsgId.ChallengeStateUpdateRsp, rsp, packet_id)
