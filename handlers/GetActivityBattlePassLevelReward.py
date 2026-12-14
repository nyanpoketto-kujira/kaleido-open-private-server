import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GetActivityBattlePassLevelRewardReq,
    GetActivityBattlePassLevelRewardRsp,
    StatusCode,
    PackNotice,
    Character,
    ChatUnLockExpressionNotice,
    EBagItemTag,
)
from utils.res_loader import res
import utils.db as db
from utils.activity_state import template_id

logger = logging.getLogger(__name__)


def _log_bp_level_reward(session, req, status, bp_found):
    """Satu baris log per percobaan klaim hadiah level battle pass."""
    logger.info(
        "GetActivityBattlePassLevelReward player=%s bp_id=%s level=%s "
        "free=%s bp_found=%s status=%s",
        session.player_id,
        req.activity_battle_pass_id,
        req.level,
        req.is_get_free_reward,
        bp_found,
        status,
    )


def _find_battle_pass(bp_id):
    """BattlePass.battle_pass 按 i_d 查找; 客户端可能传活动 id,
    此时经 Activity.activity(i_d → activity_i_d) 映射到战令 i_d"""
    datas = res.get("BattlePass", {}).get("battle_pass", {}).get("datas")
    if datas is None:
        return None
    for e in datas:
        if e.get("i_d") == template_id(bp_id):
            return e
    for a in res.get("Activity", {}).get("activity", {}).get("datas", ()) or ():
        if a.get("i_d") == bp_id and a.get("activity_i_d"):
            for e in datas:
                if e.get("i_d") == a["activity_i_d"]:
                    return e
    return None


def _log_bp_claim_all(
    session, req, status, bp_found, bp_level, levels,
    granted_free, granted_paid, paid_unlocked,
):
    """Satu baris log per percobaan Claim All (level=0) hadiah level
    battle pass."""
    logger.info(
        "GetActivityBattlePassLevelRewardClaimAll player=%s bp_id=%s "
        "bp_level=%s levels=%s granted_free=%s granted_paid=%s "
        "paid_unlocked=%s status=%s",
        session.player_id,
        req.activity_battle_pass_id,
        bp_level,
        levels,
        granted_free,
        granted_paid,
        paid_unlocked,
        status,
    )


def _bp_paid_unlocked(session):
    """Apakah pemain sudah membuka jalur paid (MASTER) battle pass.

    Satu-satunya state unlock di server adalah Character.is_unlock_payment
    (di-set oleh pembelian character pass, ShopBuy._unlock_character_bp,
    dan handler 1483). Template battle_pass tidak punya tautan data ke
    karakter (shop_i_d-nya produk IAP fiat, mis. 100180), jadi "karakter
    untuk BP ini" tidak bisa di-resolve dari data — dipakai aturan: paid
    terbuka bila SATU SAJA karakter yang dimiliki sudah unlock. Ini lebih
    ketat dari jalur per-level yang hari ini tidak mengecek unlock sama
    sekali.
    """
    for blob in db.get_characters(session.player_id) or ():
        chr = Character()
        try:
            chr.ParseFromString(blob)
        except Exception:
            continue
        if chr.is_unlock_payment:
            return True
    return False


def _maybe_send_emote_unlock(session, item_id):
    """Kirim ChatUnLockExpressionNotice bila item hadiah adalah chat emote.

    Emote diberikan sebagai item tas, tapi klien baru membuka emote di
    picker chat bila menerima notice ini (msg 1940) — tanpa notice, emote
    tetap bergembok walau itemnya dimiliki. Best-effort: tidak pernah
    menggagalkan klaim.
    """
    if not item_id:
        return
    row = next(
        (
            e
            for e in res["Item"]["item"]["datas"]
            if isinstance(e, dict) and e.get("i_d") == item_id
        ),
        None,
    )
    if row is None:
        return
    if row.get("new_bag_item_tag") != EBagItemTag.EBagItemTag_Expression:
        return
    if not any(
        isinstance(e, dict) and e.get("i_d") == item_id
        for e in res.get("Chat", {}).get("chat_emotion", {}).get("datas", [])
    ):
        return
    notice = ChatUnLockExpressionNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.expression_id.append(item_id)
    session.send(MsgId.ChatUnLockExpressionNotice, notice, 0)


@packet_handler(MsgId.GetActivityBattlePassLevelRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetActivityBattlePassLevelRewardReq()
        req.ParseFromString(data)

        rsp = GetActivityBattlePassLevelRewardRsp()
        rsp.status = StatusCode.StatusCode_OK

        # BattlePass.battle_pass.battle_pass_level_ups[level].battle_pass_reward
        # 每级固定两条 [{item_i_d,item_num}x2]: 第1条为免费奖励, 第2条为付费奖励
        bp = _find_battle_pass(req.activity_battle_pass_id)
        if req.level == 0:
            # Claim All: client mengirim level=0 (bukan level literal).
            self._handle_claim_all(session, req, packet_id, bp)
            return
        level_up = None
        if bp:
            for l in bp.get("battle_pass_level_ups", ()):
                if l.get("level") == req.level:
                    level_up = l
                    break
        if not level_up:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_bp_level_reward(session, req, rsp.status, bp is not None)
            session.send(
                MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
            )  # 2133,2134
            return

        reward_cfgs = level_up.get("battle_pass_reward", ())
        idx = 0 if req.is_get_free_reward else 1
        reward_list = []
        if idx < len(reward_cfgs):
            r = reward_cfgs[idx]
            if r.get("item_i_d"):
                reward_list.append((r["item_i_d"], r.get("item_num", 1)))

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        if not db.try_claim(
            session.player_id,
            "bp_level_reward",
            f"{req.activity_battle_pass_id}:{req.level}:{req.is_get_free_reward}",
        ):
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            _log_bp_level_reward(session, req, rsp.status, True)
            session.send(
                MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
            )  # 2133,2134
            return
        db.grant_rewards(session.player_id, reward_list, rsp.rewards, pack)
        _maybe_send_emote_unlock(session, reward_list[0][0] if reward_list else 0)

        _log_bp_level_reward(session, req, rsp.status, True)

        session.send(
            MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
        )  # 2133,2134
        session.send(MsgId.PackNotice, pack, 0)

    def _handle_claim_all(self, session, req, packet_id, bp):
        """Claim All (level=0): klaim semua hadiah level yang sudah dicapai
        dan belum diklaim, dalam SATU request.

        - Iterasi level template 1..level battle pass pemain
          (db.bp_get_exp); level di atas level pemain TIDAK digrant (client
          hanya menampilkan tombol klaim untuk level yang sudah dicapai).
        - Free digrant untuk setiap level yang belum diklaim; paid digrant
          hanya bila pass sudah unlock (_bp_paid_unlocked).
        - Flag is_get_free_reward diabaikan: client hanya mengirim satu
          request level=0 free=True untuk Claim All, jadi satu request ini
          mengklaim kedua jalur sekaligus. Request Claim All berikutnya
          mengembalikan REPEAT_GET_REWARD bila tidak ada lagi yang bisa
          diklaim.
        - Jalur grant SAMA dengan klaim per-level: kunci klaim
          "{bp_id}:{level}:{True/False}" via db.try_claim (atomik, cegah
          double-grant) + db.grant_rewards ke rsp.rewards / PackNotice.
        """
        rsp = GetActivityBattlePassLevelRewardRsp()
        rsp.status = StatusCode.StatusCode_OK

        if bp is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_bp_claim_all(
                session, req, rsp.status, False, 0, "-", 0, 0, False
            )
            session.send(
                MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
            )  # 2133,2134
            return

        bp_level = db.bp_get_exp(
            session.player_id, req.activity_battle_pass_id
        )[0]
        paid_unlocked = _bp_paid_unlocked(session)

        pack = PackNotice()
        pack.status = StatusCode.StatusCode_OK
        granted_free = 0
        granted_paid = 0
        for level_up in bp.get("battle_pass_level_ups", ()):
            level = level_up.get("level")
            if not level or level > bp_level:
                continue
            reward_cfgs = level_up.get("battle_pass_reward", ())
            for is_free, idx in ((True, 0), (False, 1)):
                if not is_free and not paid_unlocked:
                    continue
                if idx >= len(reward_cfgs):
                    continue
                r = reward_cfgs[idx]
                if not r.get("item_i_d"):
                    continue
                if not db.try_claim(
                    session.player_id,
                    "bp_level_reward",
                    f"{req.activity_battle_pass_id}:{level}:{is_free}",
                ):
                    continue
                db.grant_rewards(
                    session.player_id,
                    [(r["item_i_d"], r.get("item_num", 1))],
                    rsp.rewards,
                    pack,
                )
                _maybe_send_emote_unlock(session, r["item_i_d"])
                if is_free:
                    granted_free += 1
                else:
                    granted_paid += 1

        if granted_free + granted_paid == 0:
            # Tidak ada yang bisa diklaim (semua sudah diklaim / belum ada
            # level yang dicapai / paid terkunci sementara free sudah
            # diklaim) — sama seperti jalur per-level saat try_claim gagal.
            rsp.status = StatusCode.StatusCode_REPEAT_GET_REWARD
            _log_bp_claim_all(
                session,
                req,
                rsp.status,
                True,
                bp_level,
                f"1-{bp_level}" if bp_level >= 1 else "-",
                granted_free,
                granted_paid,
                paid_unlocked,
            )
            session.send(
                MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
            )  # 2133,2134
            return

        _log_bp_claim_all(
            session,
            req,
            rsp.status,
            True,
            bp_level,
            f"1-{bp_level}" if bp_level >= 1 else "-",
            granted_free,
            granted_paid,
            paid_unlocked,
        )
        session.send(
            MsgId.GetActivityBattlePassLevelRewardRsp, rsp, packet_id
        )  # 2133,2134
        session.send(MsgId.PackNotice, pack, 0)
