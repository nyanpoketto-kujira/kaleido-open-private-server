import logging
import pickle
import random
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from proto.net_pb2 import (
    EBagItemTag,
    ItemUseReq,
    ItemUseRsp,
    ItemDetail,
    PackNotice,
    PlayerBuffNotice as _PBN,
    StatusCode,
)
import utils.db as db
from utils import action_mgr
from utils import achieve_track
from utils import item_mgr
from utils.res_loader import res

logger = logging.getLogger(__name__)


def _log_item_use(session, req, tag, status):
    """Satu baris log per percobaan ItemUse, termasuk early-return (FAIL /
    ITEM_NOT_ENOUGH) — sebelumnya jalur ini buta total di console."""
    logger.info(
        "ItemUse player=%s item_id=%s num=%s tag=%s status=%s",
        session.player_id,
        req.item_id,
        req.num,
        tag,
        status,
    )


def _is_no_effect_special(item_id, row):
    """True bila item SPECIAL tag-8 tanpa satu pun cabang efek di ItemUse.

    Definisi sempit: Material (tag 8), tanpa relate_i_d, bukan Food/32/35,
    bukan item stamina/energi (10/11), bukan catcher Expression, dan tanpa
    Reward pool. Consumable normal (food/buff/stamina/energy/catcher/reward)
    tidak pernah masuk sini — guard hanya menahan item yang hari ini
    termakan diam-diam tanpa efek apa pun (campfire 2050-2052, dadu 2020,
    paper plane 2070, kembang api 2071-2074).
    """
    if row is None:
        return False
    tag = row.get("new_bag_item_tag")
    if tag != EBagItemTag.EBagItemTag_Material:
        return False
    if tag == EBagItemTag.EBagItemTag_Food or tag in (32, 35):
        return False
    if item_id in (10, 11):
        return False
    if row.get("relate_i_d"):
        return False
    catcher = next(
        (
            e
            for e in res["Expression"]["catcher"]["datas"]
            if isinstance(e, dict) and e.get("need_item_i_d") == item_id
        ),
        None,
    )
    if catcher:
        return False
    has_pool = any(
        isinstance(d, dict) and d.get("i_d") == item_id
        for d in res.get("Reward", {}).get("reward_pool", {}).get("datas", [])
    )
    if has_pool:
        return False
    return True


def _is_no_effect_expression(item_id, row):
    """True bila item Expression (tag-40) tanpa satu pun cabang efek di ItemUse.

    Item tag-40 bukan consumable dan tidak ada cabang efek untuknya di
    handler ini — satu-satunya jalur 'unlock' adalah Expression.catcher
    (tag-55). Tanpa guard, pemakaian memotong item tanpa efek apa pun
    (emote 611011 hanya x1 dan tidak bisa diperoleh ulang).
    """
    if row is None:
        return False
    if row.get("new_bag_item_tag") != EBagItemTag.EBagItemTag_Expression:
        return False
    catcher = next(
        (
            e
            for e in res["Expression"]["catcher"]["datas"]
            if isinstance(e, dict) and e.get("need_item_i_d") == item_id
        ),
        None,
    )
    if catcher:
        return False
    return True


def _sync_temp_pack(session, item_id, item_use):
    """Sinkronkan snapshot temp-pack setelah ItemUse memotong inventory.

    Entri temp-pack menyimpan snapshot jumlah saat pickup; tanpa sync, panel
    menampilkan jumlah basi sampai Store/Drop/re-login. Gabungkan semua
    entri material item ini menjadi satu entri dengan jumlah terkini
    (atau hapus bila habis). Hanya menyentuh entri material (instance_id
    falsy); entri instance tidak disentuh.
    """
    temp_pack = getattr(session, "temp_pack", None)
    if temp_pack is None:
        return
    kept = []
    first_index = None
    for instance_id, blob in temp_pack:
        entry = ItemDetail()
        entry.ParseFromString(blob)
        if not instance_id and entry.main_item.item_id == item_id:
            if first_index is None:
                first_index = entry.main_item.temp_pack_index
            continue
        kept.append((instance_id, blob))
    if first_index is not None and item_use.main_item.base_item.num > 0:
        fresh = ItemDetail()
        fresh.CopyFrom(item_use)
        fresh.pack_type = ItemDetail.PackType.PackType_TempPack
        fresh.main_item.temp_pack_index = first_index
        fresh.main_item.is_new = False
        kept.append((0, fresh.SerializeToString()))
    temp_pack[:] = kept


@packet_handler(MsgId.ItemUseReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        # 一次使用动作只构造一份成就帧(eat/stamina/gain 多路计数合并)
        with achieve_track.batch(session):
            self._handle(session, data, packet_id)

    def _handle(self, session, data: bytes, packet_id: int):
        req = ItemUseReq()
        req.ParseFromString(data)

        rsp = ItemUseRsp()
        rsp.dungeon_id = session.dungeon[0] if session.dungeon else 0
        rsp.status = StatusCode.StatusCode_OK

        # Baris data item (sekali, dipakai guard di bawah + cabang efek).
        _row = next(
            (
                e
                for e in res["Item"]["item"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == req.item_id
            ),
            None,
        )
        _tag = _row.get("new_bag_item_tag") if _row else None

        item = db.get_item_detail(session.player_id, req.item_id)
        if not item:
            _log_item_use(session, req, _tag, StatusCode.StatusCode_ITEM_NOT_ENOUGH)
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            session.send(MsgId.ItemUseRsp, rsp, packet_id)
            return
        else:
            item_use = ItemDetail()
            item_use.ParseFromString(item)
            if item_use.main_item.base_item.num >= req.num:
                # Guard: item SPECIAL tanpa efek jangan termakan diam-diam.
                # (Campfire/dadu/paper plane/kembang api: tag 8, tanpa
                # relate_i_d, bukan catcher, tanpa reward pool — hari ini
                # lolos sampai akhir dan dibalas OK tanpa efek apa pun.)
                # Guard: item Expression (tag-40) bukan consumable —
                # tidak ada cabang efek untuknya di ItemUse; pemakaian
                # akan memotong item tanpa efek (emote 611011 tester
                # hanya x1). Tolak sebelum potongan, seperti guard
                # tag-8 di bawah.
                if _is_no_effect_expression(req.item_id, _row):
                    _log_item_use(session, req, _tag, StatusCode.StatusCode_FAIL)
                    rsp.status = StatusCode.StatusCode_FAIL
                    session.send(MsgId.ItemUseRsp, rsp, packet_id)
                    return
                if _is_no_effect_special(req.item_id, _row):
                    _log_item_use(session, req, _tag, StatusCode.StatusCode_FAIL)
                    rsp.status = StatusCode.StatusCode_FAIL
                    session.send(MsgId.ItemUseRsp, rsp, packet_id)
                    return
                item_use.main_item.base_item.num -= req.num
                rsp1 = PackNotice()
                rsp1.status = StatusCode.StatusCode_OK
                rsp1.items.add().CopyFrom(item_use)
                db.set_item_detail(
                    session.player_id, item_use.SerializeToString(), req.item_id, None
                )
                _sync_temp_pack(session, req.item_id, item_use)
            else:
                _log_item_use(session, req, _tag, StatusCode.StatusCode_ITEM_NOT_ENOUGH)
                rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                session.send(MsgId.ItemUseRsp, rsp, packet_id)
                return

        # 成就: 吃任意食物75(Item.new_bag_item_tag==EBagItemTag_Food);
        # 使用体力/精力药剂计入消耗(80/81)
        if _tag == EBagItemTag.EBagItemTag_Food:
            achieve_track.report(session, "eat_food", amount=req.num)
            # 料理效果(Cooking.cook_affect): 推送 LIFE 类 Buff 并持久化到期时间

            _affect = next(
                (
                    a
                    for a in res["Cooking"]["cook_affect"]["datas"]
                    if isinstance(a, dict) and a.get("i_d") == req.item_id
                ),
                None,
            )
            if _affect and _affect.get("buff_i_d"):
                _buff_id = int(_affect["buff_i_d"])
                _dur = int(_affect.get("food_effect_type_param", 0) or 0)
                _end = int(time.time()) + _dur
                _raw = db.get_kv(session.player_id, "buffs", "life", b"")
                _store = pickle.loads(_raw) if _raw else {}
                _store[_buff_id] = max(_end, int(_store.get(_buff_id, 0)))
                db.set_kv(session.player_id, "buffs", "life", pickle.dumps(_store))

                _n = _PBN()
                _n.status = StatusCode.StatusCode_OK
                _pb = _n.player_buffs.add()
                _pb.system_type = 2  # BuffSystemType_LIFE
                _b = _pb.buff_lst.add()
                _b.buff_id = _buff_id
                _b.end_time = _end
                session.send(MsgId.PlayerBuffNotice, _n, 0)
        elif req.item_id == 10:
            achieve_track.report(session, "stamina_drink", amount=req.num)
        elif req.item_id == 11:
            achieve_track.report(session, "energy_drink", amount=req.num)

        if _tag == 32:
            _relate = next(
                (
                    e.get("relate_i_d", 0)
                    for e in res["Item"]["item"]["datas"]
                    if isinstance(e, dict) and e.get("i_d") == req.item_id
                ),
                0,
            )
            if _relate and req.num > 0:
                item_mgr.grant_items(
                    session.player_id,
                    [(10, int(_relate) * req.num)],
                    pack_notice=rsp1,
                    rsp_items=rsp.items,
                    session=session,
                )
                achieve_track.report(session, "vitality_restore", amount=req.num)
        elif _tag == 35:
            _relate = next(
                (
                    e.get("relate_i_d", 0)
                    for e in res["Item"]["item"]["datas"]
                    if isinstance(e, dict) and e.get("i_d") == req.item_id
                ),
                0,
            )
            if _relate and req.num > 0:
                item_mgr.grant_items(
                    session.player_id,
                    [(11, int(_relate) * req.num)],
                    pack_notice=rsp1,
                    rsp_items=rsp.items,
                    session=session,
                )
                achieve_track.report(session, "energy_restore", amount=req.num)

        # 互动道具(Expression.catcher: need_item_i_d -> action_i_d,
        # new_bag_item_tag=55): 使用后解锁动作(24h, 与 ActionStudy 同存储)
        catcher = next(
            (
                e
                for e in res["Expression"]["catcher"]["datas"]
                if isinstance(e, dict) and e.get("need_item_i_d") == req.item_id
            ),
            None,
        )
        if catcher:
            # 与 ActionStudy 共用同一份持久化和解锁通知
            action_id = int(catcher["action_i_d"])
            unlocked = action_mgr.unlock(session.player_id, [action_id])
            action_mgr.send_notice(session.player_id, unlocked, [session])
            achieve_track.report(session, "use_interact_item")

        for data in res.get("Reward", {}).get("reward_pool", {}).get("datas", []):
            if data["i_d"] == req.item_id:
                # 奖励发放走实例安全入口(武器/映像等实例类单独落库)
                rp = []
                for reward_pool in data["reward_pool_group"]:
                    rp.append(reward_pool["reward_pool_group_i_d"])
                for item_pool in (
                    res.get("Reward", {}).get("reward_item_pool", {}).get("datas", [])
                ):
                    if item_pool["i_d"] in rp:
                        for item in item_pool["reward_item_pool_group"]:
                            r_num = random.randint(
                                item["item_min_count"], item["item_max_count"]
                            )
                            item_mgr.grant_single_item(
                                session.player_id,
                                item["item_i_d"],
                                num=r_num,
                                pack_notice=rsp1,
                                rsp_items=rsp.items,
                            )
        _log_item_use(session, req, _tag, StatusCode.StatusCode_OK)
        session.send(
            MsgId.ItemUseRsp, rsp, packet_id
        )  # 一些测试物品可能没有奖励池,不能放到循环内
        session.send(MsgId.PackNotice, rsp1, 0)
