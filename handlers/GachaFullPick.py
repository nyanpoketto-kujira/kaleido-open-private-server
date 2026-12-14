from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    GachaFullPickReq,
    GachaFullPickRsp,
    StatusCode,
    ItemDetail,
    PackNotice,
)

import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils.pb_create import make_item
from handlers.Gacha import GLOBAL_GACHA_ID_ALIAS, gacha_draw_lock


def _legal_full_pick_items(gacha_id):
    """Item yang sah diambil full-pick untuk satu banner (OpenField
    gachaLegalItems includeOptionalPool=True): isi optional_pool_i_d
    (bila ada) + big_guarantee_pool_i_d + character_i_d1/2/3 info.
    Mengembalikan None bila banner tidak ada di data.
    """
    _gacha_id = GLOBAL_GACHA_ID_ALIAS.get(gacha_id, gacha_id)
    _gacha = res.get("Gacha", {})
    _info = next(
        (
            e
            for e in _gacha.get("info", {}).get("datas", [])
            if isinstance(e, dict) and e.get("i_d") == _gacha_id
        ),
        None,
    )
    if _info is None:
        return None
    _pools = set()
    for _key in ("optional_pool_i_d", "big_guarantee_pool_i_d"):
        if _info.get(_key):
            _pools.add(int(_info[_key]))
    legal = set()
    for _row in _gacha.get("reward_pool", {}).get("datas", []):
        if isinstance(_row, dict) and _row.get("i_d") in _pools:
            for _item in _row.get("items") or []:
                if isinstance(_item, dict) and _item.get("item_i_d"):
                    legal.add(int(_item["item_i_d"]))
    for _key in ("character_i_d1", "character_i_d2", "character_i_d3"):
        if _info.get(_key):
            legal.add(int(_info[_key]))
    return legal


@packet_handler(MsgId.GachaFullPickReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GachaFullPickReq()
        req.ParseFromString(data)

        # Klaim di bawah lock pemain yang sama dengan draw, supaya dua
        # klaim bersamaan tidak menggandakan hadiah / menimpa penanda.
        with gacha_draw_lock(session.player_id):
            self._pick(session, req, packet_id)

    def _pick(self, session, req, packet_id):
        rsp = GachaFullPickRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK

        # Validasi ala OpenField handleGachaFullPick: banner harus ada;
        # satu pemain hanya boleh klaim satu kali (penanda KV
        # "gacha_full_pick"); harus sudah pernah draw di banner itu;
        # item harus ada di daftar legal banner (optional pool + big
        # guarantee pool + karakter UP info). Tanpa ini client bisa
        # meminta item apa pun, berulang kali, tanpa pernah draw.
        legal = _legal_full_pick_items(req.gacha_id)
        if legal is None:
            rsp.status = StatusCode.StatusCode_GACHA_TYPE_NOT_EXIST
            session.send(MsgId.GachaFullPickRsp, rsp, packet_id)
            return
        if db.get_kv(session.player_id, "gacha_full_pick", str(req.gacha_id)):
            rsp.status = StatusCode.StatusCode_GACHA_ALREADY_FULL_PICK
            session.send(MsgId.GachaFullPickRsp, rsp, packet_id)
            return
        if not db.get_total_gacha_num(session.player_id, req.gacha_id):
            rsp.status = StatusCode.StatusCode_GACHA_FULL_PICK_NOT_EXIST
            session.send(MsgId.GachaFullPickRsp, rsp, packet_id)
            return
        if req.item_id not in legal:
            rsp.status = StatusCode.StatusCode_GACHA_ITEM_NOT_EXIST
            session.send(MsgId.GachaFullPickRsp, rsp, packet_id)
            return
        item = rsp.item.add()
        is_character = False
        for c in res.get("Character", {}).get("character", {}).get("datas", []):
            if c.get("i_d") == req.item_id:
                # 已拥有则转换为碎片(repeat_item_i_d)
                item_mgr.grant_character(
                    session.player_id,
                    req.item_id,
                    item,
                    pack_notice=rsp1,
                )
                for i in res.get("Item", {}).get("item", {}).get("datas", []):
                    if i.get("i_d") == item.main_item.item_id:
                        item.extra_quality = i.get("quality", 0)
                        break
                is_character = True
                break

        if not is_character:
            make_item(req.item_id, 1, session.player_id, item)
            if not item.main_item.item_id:
                rsp.status = StatusCode.StatusCode_GACHA_ITEM_NOT_EXIST
                session.send(MsgId.GachaFullPickRsp, rsp, packet_id)
                return
            item_mgr.mark_new_item(session.player_id, item)
            which = item.main_item.WhichOneof("item")
            instance_id = 0
            if which:
                instance_id = getattr(getattr(item.main_item, which), "instance_id", 0)
            if instance_id:
                db.set_item_detail(
                    session.player_id, item.SerializeToString(), None, instance_id
                )
            else:
                # 可堆叠物品按 item_id 合并入背包
                exist_b = db.get_item_detail(session.player_id, req.item_id)
                if exist_b:
                    exist = ItemDetail()
                    exist.ParseFromString(exist_b)
                    item.main_item.base_item.num += exist.main_item.base_item.num
                db.set_item_detail(
                    session.player_id, item.SerializeToString(), req.item_id
                )

        rsp1.items.add().CopyFrom(item)
        db.add_gacha_record(session.player_id, req.gacha_id, req.item_id)
        # Tandai klaim hanya setelah hadiah berhasil diberikan.
        db.set_kv(session.player_id, "gacha_full_pick", str(req.gacha_id), req.item_id)

        session.send(MsgId.GachaFullPickRsp, rsp, packet_id)  # 1447,1448
        session.send(MsgId.PackNotice, rsp1, 0)
