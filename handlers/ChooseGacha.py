from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    ChooseGachaReq,
    ChooseGachaRsp,
    StatusCode,
)

import utils.db as db
from utils.res_loader import res
from handlers.Gacha import GLOBAL_GACHA_ID_ALIAS, gacha_draw_lock


def _linked_pools(gacha_id):
    """Kumpulan pool yang sah dipilih untuk satu banner.

    Mengikuti resolusi banner di handlers/Gacha._draw: alias ID global,
    lalu fallback rerun via text_i_d. Hasilnya = free_gacha_pool_i_d dari
    baris pool banner itu, ditambah big_guarantee_pool_i_d dan
    optional_pool_i_d info (keduanya sah sebagai pilihan UP — mis. pool
    500 banner 2000), plus id pool banner itu sendiri.
    Mengembalikan None bila banner/pool tidak ditemukan di data.
    """
    _gacha_id = GLOBAL_GACHA_ID_ALIAS.get(gacha_id, gacha_id)
    _pool_ids = {
        e.get("i_d")
        for e in res["Gacha"]["pool"]["datas"]
        if isinstance(e, dict)
    }
    _pool_id = _gacha_id
    if _pool_id not in _pool_ids:
        _base_id = next(
            (
                int(e.get("text_i_d") or 0)
                for e in res["Gacha"]["info"]["datas"]
                if isinstance(e, dict) and e.get("i_d") == _gacha_id
            ),
            0,
        )
        if _base_id and _base_id in _pool_ids:
            _pool_id = _base_id
    _info = next(
        (
            e
            for e in res["Gacha"]["info"]["datas"]
            if isinstance(e, dict) and e.get("i_d") == _gacha_id
        ),
        None,
    )
    if _info is None or _pool_id not in _pool_ids:
        return None
    valid = {_pool_id}
    for e in res["Gacha"]["pool"]["datas"]:
        if isinstance(e, dict) and e.get("i_d") == _pool_id:
            for i2 in e.get("items") or []:
                if isinstance(i2, dict) and i2.get("free_gacha_pool_i_d"):
                    valid.add(int(i2["free_gacha_pool_i_d"]))
    for key in ("big_guarantee_pool_i_d", "optional_pool_i_d"):
        if _info.get(key):
            valid.add(int(_info[key]))
    return valid


@packet_handler(MsgId.ChooseGachaReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChooseGachaReq()
        req.ParseFromString(data)

        rsp = ChooseGachaRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.gacha_id = req.gacha_id
        # Validasi di titik pilih (OpenField handleOptionalUpPoolItem menolak
        # item/pool di luar kandidat banner): pool 0 = kosongkan pilihan.
        # Pilihan tidak valid ditolak TANPA disimpan, jadi draw berikutnya
        # tidak memakai pool hasil kiriman client yang asal-asalan.
        with gacha_draw_lock(session.player_id):
            valid = _linked_pools(req.gacha_id)
            if (
                valid is None
                or (req.choose_gacha_pool != 0 and req.choose_gacha_pool not in valid)
            ):
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                rsp.choose_gacha_pool = req.choose_gacha_pool
                session.send(MsgId.ChooseGachaRsp, rsp, packet_id)  # 4543,4544
                return
            # 选择自选卡池: 持久化到 kv, 重登不丢
            db.set_kv(
                session.player_id, "gacha_choose", str(req.gacha_id), req.choose_gacha_pool
            )
        rsp.choose_gacha_pool = req.choose_gacha_pool

        session.send(MsgId.ChooseGachaRsp, rsp, packet_id)  # 4543,4544
