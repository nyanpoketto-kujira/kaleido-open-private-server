import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GamePlayRewardReq, GamePlayRewardRsp, StatusCode
import utils.db as db
from utils.res_loader import res

"""
# 玩法领奖 1451 1452(官方抓包 6/6 样本实锤)
回包仅 status + dynamic_treasure_box_info{box_id, index} —— 不发任何
items, 奖励全部装进生成的动态宝箱, 由客户端 TreasureBoxOpenReq
(loc_type=DYNAMIC, treasure_box_index=index) 开箱领取。
box_id = reward_id + 2000(TreasureBox.game_treasure_box: 1001→3001,
1002→3002), 不在表内回 CFG_NOT_FOUND。index 与遭遇战/旗帜战宝箱共用
同一递增序号(kv ns=dyn_box, 官方登录会话 idx 1,2,3... 连续)。
"""

# Pembuatan peti di sisi server (mini-game finish, 2026-12-01).
# 1451 TIDAK PERNAH dikirim client global (H-A1 terkonfirmasi: 0 baris
# log GamePlayReward sejak logging ronde 4 live di restart ke-6, dan
# tidak ada kunci dyn_box baru bernilai 3001/3002). Satu-satunya sinyal
# server-side bahwa mini-game selesai adalah ChallengeStateUpdate
# Finish (1321). Logika pembuatan peti diekstrak ke
# create_gameplay_reward_chest() agar dipakai BERSAMA oleh 1451 dan
# 1321: cabang Finish 1321 memanggil helper ini lalu mengisi
# ChallengeStateUpdateRsp.dynamic_treasure_box_base_info (field 3,
# sudah ada di proto — tanpa perubahan proto). Helper ini TIDAK
# mengirim apa pun; pemanggil yang memberi tahu client. Hook 1321
# TIDAK ada di file ini (lihat impl-gameplayreward-chest-20261201.md).

logger = logging.getLogger(__name__)


def create_gameplay_reward_chest(player_id, reward_id):
    """Buat satu peti hadiah gameplay di dyn_box — SATU-SATUNYA penulis
    dyn_box untuk box 3001/3002 (selain itu hanya FlagBattle 300000).

    Pola persis handler 1451: box_id = reward_id + 2000, wajib dikenal
    TreasureBox.game_treasure_box (hanya 3001/3002); index dari
    incr_kv(dyn_box, seq) — berbagi nomor urut dengan peti flag-battle.
    Return (box_id, idx) bila berhasil, None bila reward_id tak dikenal
    (TANPA penulisan dyn_box). Peti yang dibuat otomatis muncul juga di
    SceneDataNotice berikutnya (pb_create replay semua kunci dyn_box).
    """
    box_id = reward_id + 2000
    known = any(
        e.get("i_d") == box_id
        for e in res.get("TreasureBox", {})
        .get("game_treasure_box", {})
        .get("datas", ())
    )
    if not known:
        return None
    idx = db.incr_kv(player_id, "dyn_box", "seq")
    db.set_kv(player_id, "dyn_box", idx, box_id)
    return box_id, idx


def _log_game_play_reward(session, req, box_id, known, idx, status):
    """Satu baris log per percobaan klaim hadiah gameplay (1451)."""
    logger.info(
        "GamePlayReward player=%s reward_id=%s box_id=%s known=%s index=%s status=%s",
        session.player_id,
        req.reward_id,
        box_id,
        known,
        idx,
        status,
    )


@packet_handler(MsgId.GamePlayRewardReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GamePlayRewardReq()
        req.ParseFromString(data)

        rsp = GamePlayRewardRsp()

        created = create_gameplay_reward_chest(session.player_id, req.reward_id)
        if created is None:
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            _log_game_play_reward(
                session, req, req.reward_id + 2000, False, 0, rsp.status
            )
            session.send(MsgId.GamePlayRewardRsp, rsp, packet_id)  # 1451,1452
            return

        box_id, idx = created
        rsp.status = StatusCode.StatusCode_OK
        rsp.dynamic_treasure_box_info.box_id = box_id
        rsp.dynamic_treasure_box_info.index = idx

        _log_game_play_reward(session, req, box_id, True, idx, rsp.status)
        session.send(MsgId.GamePlayRewardRsp, rsp, packet_id)  # 1451,1452
