from config import Config
import logging
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    TreasureBoxOpenReq,
    TreasureBoxOpenRsp,
    TreasureBoxData,
    TreasureBoxState_Open,
    ItemDetail,
    StatusCode,
    TreasureBoxLocType_DUNGEON,
    DungeonOpenFinalBoxNotice,
)

import utils.db as db
from utils import achieve_track, dungeon_state
from utils import treasure_box as tb_idx
from utils.dungeon_reward import (
    material_dungeon,
    make_dungeon_rewards,
    reward_multiplier,
)
from utils.pb_create import (
    _make_box_extra,
    make_treasure_box_item,
    make_collection_box_reward,
)
from utils.res_loader import res

logger = logging.getLogger(__name__)


@packet_handler(MsgId.TreasureBoxOpenReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        with (
            dungeon_state.player_lock(session.player_id),
            tb_idx.player_box_lock(session.player_id),
        ):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = TreasureBoxOpenReq()
        req.ParseFromString(data)

        rsp = TreasureBoxOpenRsp()
        rsp.status = StatusCode.StatusCode_OK

        resolved = tb_idx.resolve(
            session, req.box_type, req.treasure_box_index, req.loc_type
        )
        if resolved is None:
            # 诊断日志：确认玩家场景是否过期（9999 花园无宝箱）。
            logger.warning(
                "TreasureBoxOpen NOT_EXIST player=%s scene_id=%s box_type=%s index=%s loc_type=%s",
                session.player_id,
                getattr(session, "scene_id", None),
                req.box_type,
                req.treasure_box_index,
                req.loc_type,
            )
            rsp.status = StatusCode.StatusCode_TREASURE_BOX_NOT_EXIST
            session.send(MsgId.TreasureBoxOpenRsp, rsp, packet_id)
            return
        store_key, cfg_id = resolved

        # 一次性不可刷新收集宝箱: collection_treasure_box.refresh_time==[0]
        # (特殊奖励: 时装/染剂/伞等, 计入场景探索度, 开启后永久关闭)
        box_cfg = None
        for e in res["TreasureBox"]["collection_treasure_box"]["datas"]:
            if isinstance(e, dict) and e.get("i_d") == cfg_id:
                box_cfg = e
                break
        treasure_cfg = None
        for e in res["TreasureBox"]["treasure_box"]["datas"]:
            if isinstance(e, dict) and e.get("i_d") == cfg_id:
                treasure_cfg = e
                break
        one_time = bool(box_cfg) and tuple(box_cfg.get("refresh_time") or ()) == (0,)
        is_dynamic = req.box_type == 1
        is_dungeon = req.loc_type == TreasureBoxLocType_DUNGEON
        material_cfg = (
            material_dungeon(session, req.loc_type) if not is_dynamic else None
        )
        refresh_interval = tb_idx.refresh_interval(cfg_id, is_dungeon=is_dungeon)
        refreshable = not is_dynamic and refresh_interval > 0

        tb = TreasureBoxData()
        tb_b, used_legacy = tb_idx.load_record(
            session.player_id, store_key, req.treasure_box_index
        )
        # d2b4849 (isolasi record chest): record lama yang tersimpan per
        # nomor mentah tidak boleh dipakai silang map — buang bila box_id
        # tersimpan tidak cocok dengan cfg_id hasil resolve(). (Backup
        # player.db 4 Des: 24/24 record punya box_id != 0, jadi aturan
        # ketat upstream aman di sini.)
        if tb_b:
            _saved = TreasureBoxData()
            _saved.ParseFromString(tb_b)
            if _saved.box_id != cfg_id:
                logger.warning(
                    "TreasureBoxOpen stale record player=%s store_key=%s saved_box=%s cfg_id=%s",
                    session.player_id,
                    store_key,
                    _saved.box_id,
                    cfg_id,
                )
                tb_b = None
                used_legacy = False
        refresh = False
        opened_now = not tb_b
        tutorial = (
            not is_dungeon
            and getattr(session, "scene_id", 0) == Config.TUTORIAL_SCENE_ID
        )
        time_t = int(time.time())
        if tb_b:
            tb.ParseFromString(tb_b)
            stored_refresh_time = tb.next_refresh_time
            tb.next_refresh_time = tb_idx.normalize_refresh_time(tb.next_refresh_time)
            changed = tb.next_refresh_time != stored_refresh_time
            if tb.state != TreasureBoxState_Open:
                tb.state = TreasureBoxState_Open
                changed = True
            if refreshable and tb.next_refresh_time <= 0:
                if not tb.rewards:
                    refresh = True
                    opened_now = True
                else:
                    # 保留旧记录中的待领取奖励, 并从本次开启时开始计时。
                    tb.next_refresh_time = time_t + refresh_interval
                    changed = True
            elif refreshable and tb.next_refresh_time <= time_t:
                refresh = True
                opened_now = True
            if not refresh:
                for item in tb.rewards:
                    rsp.items.add().CopyFrom(item)
                if changed or used_legacy:
                    db.set_treasure_box(
                        session.player_id, store_key, tb.SerializeToString()
                    )
        if not tb_b or refresh:
            tb = TreasureBoxData()
            tb.index = req.treasure_box_index
            tb.box_id = cfg_id
            tb.state = TreasureBoxState_Open
            if refreshable:
                tb.next_refresh_time = time_t + refresh_interval
            reward_failed = False
            if material_cfg:
                multiple = reward_multiplier(session.player_id, material_cfg["i_d"])
                try:
                    box_items = make_dungeon_rewards(
                        session.player_id, material_cfg, multiple
                    )
                except Exception as exc:  # noqa: BLE001 - 奖励生成失败不应该让整个开箱崩溃
                    # 副本材料箱没有单一货币兜底(奖励来自副本展示池),
                    # 失败时干净返回 FAIL, 不写记录, 玩家可重试。
                    reward_failed = True
                    logger.warning(
                        "TreasureBoxOpen dungeon reward roll failed player=%s box_id=%s scene_id=%s err=%r",
                        session.player_id,
                        cfg_id,
                        getattr(session, "scene_id", None),
                        exc,
                    )
                    box_items = []
                db.set_kv(
                    session.player_id, "dungeon_box_multiple", store_key, multiple
                )
            elif tutorial:
                box_items = _make_box_extra(
                    *Config.TUTORIAL_BOX_REWARDS.get(
                        cfg_id,
                        (Config.TUTORIAL_BOX_COIN_ID, Config.TUTORIAL_BOX_COIN_NUM),
                    ),
                    session.player_id,
                )
            elif one_time and not is_dungeon:
                box_items = make_collection_box_reward(
                    session.player_id,
                    cfg_id,
                    reward_type=(
                        treasure_cfg.get("new_treasure_box_reward_type")
                        if treasure_cfg
                        else None
                    ),
                )
            else:
                try:
                    box_items = make_treasure_box_item(
                        session.player_id,
                        db.get_players_info(session.player_id, "world_level")[0],
                        scene_id=getattr(session, "scene_id", None),
                        box_id=cfg_id,
                    )
                except Exception as exc:  # noqa: BLE001 - 奖励生成失败不应该让整个开箱崩溃
                    # 随机装备 roll 失败时只发基础货币, 保证箱子至少有奖励;
                    # 货币兜底本身也失败时走干净 FAIL(见下方 reward_failed 检查)。
                    reward_failed = True
                    logger.warning(
                        "TreasureBoxOpen reward roll failed, currency-only fallback player=%s box_id=%s scene_id=%s err=%r",
                        session.player_id,
                        cfg_id,
                        getattr(session, "scene_id", None),
                        exc,
                    )
                    try:
                        box_items = _make_box_extra(
                            *Config.NORMAL_BOX_CURRENCY, session.player_id
                        )
                    except Exception:
                        box_items = []
                if (
                    is_dungeon
                    and not is_dynamic
                    and treasure_cfg
                    and treasure_cfg.get("new_treasure_box_reward_type") == 2
                ):
                    for item_id, count in Config.DUNGEON_FINAL_BOX_REWARDS:
                        box_items.extend(
                            _make_box_extra(item_id, count, session.player_id)
                        )
            if reward_failed and not box_items:
                # 奖励生成与兜底均为空: 干净失败, 不写记录, 玩家可重试。
                logger.warning(
                    "TreasureBoxOpen reward fallback empty player=%s box_id=%s scene_id=%s",
                    session.player_id,
                    cfg_id,
                    getattr(session, "scene_id", None),
                )
                rsp.status = StatusCode.StatusCode_FAIL
                session.send(MsgId.TreasureBoxOpenRsp, rsp, packet_id)
                return
            for item in box_items:
                if item.main_item.WhichOneof("item") != "outfit":
                    item.pack_type = ItemDetail.PackType.PackType_TempStorageArea
                tb.rewards.add().CopyFrom(item)
                rsp.items.add().CopyFrom(item)
            db.set_treasure_box(session.player_id, store_key, tb.SerializeToString())

        rsp.next_refresh_time = tb.next_refresh_time * 1000

        if opened_now and material_cfg:
            session.send(
                MsgId.DungeonOpenFinalBoxNotice,
                DungeonOpenFinalBoxNotice(
                    status=StatusCode.StatusCode_OK, dungeon_id=session.dungeon[0]
                ),
                0,
            )
        session.send(MsgId.TreasureBoxOpenRsp, rsp, packet_id)
        logger.info(
            "TreasureBoxOpen OK player=%s box_id=%s index=%s items=%d opened_now=%s",
            session.player_id,
            cfg_id,
            req.treasure_box_index,
            len(rsp.items),
            opened_now,
        )
        if opened_now:
            with achieve_track.batch(session):
                if one_time and not is_dungeon:
                    # 成就/探索度: 一次性收集点位计入场景完成度
                    achieve_track.explore_box_open(session, box_id=cfg_id)
                # 成就: 开宝箱(任意场景箱子 + 按世界/场景"翻翻找找", 事件层归族)
                achieve_track.report(session, "treasure_box")
                if req.loc_type == TreasureBoxLocType_DUNGEON:
                    achieve_track.report(
                        session,
                        "dungeon_box",
                        dungeon_id=session.dungeon[0],
                        box_kind=(
                            "normal"
                            if treasure_cfg
                            and treasure_cfg.get("new_treasure_box_reward_type") == 1
                            else None
                        ),
                    )
                    dg = dungeon_state.load(session.player_id, session.dungeon[0])
                    if (
                        treasure_cfg
                        and treasure_cfg.get("new_treasure_box_reward_type") == 4
                    ):
                        dg.is_open_secret_box = True
                    dungeon_state.save(session, dg)
