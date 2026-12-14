from config import Config
from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

import logging
import random
import threading
import time

from proto.net_pb2 import (
    FishingReq,
    FishingRsp,
    StatusCode,
    FishingResultNotice,
    LifeBaseInfo,
    LifeProficiencyNotice,
    LifeType,
)

import utils.db as db
import utils.life_achieve as life_achieve
from utils import item_mgr
from utils.res_loader import res
from utils import achieve_track
from utils.pb_create import make_Achieve

logger = logging.getLogger(__name__)

# Bait box (tag 15) level -> fishing level yang disyaratkan, dari teks
# deskripsi item (String_Simplified, string_item_text): Lv.1 tanpa klausa
# syarat; Lv.2 "需要钓鱼等级3级才能使用"; Lv.3 -> 5; Lv.4 -> 7; Lv.5 -> 7.
# Item.json tidak punya field syarat level, jadi tabel ini (teks yang sama
# dengan yang ditampilkan client, mis. "requires Fishing Level 7") adalah
# satu-satunya sumber data. Level yang tidak ada di tabel memakai levelnya
# sendiri sebagai syarat (pembacaan literal brief).
_BAIT_LEVEL_REQUIREMENT = {1: 1, 2: 3, 3: 5, 4: 7, 5: 7}


def _log_fishing(session, req, fishing_level, bait_level, status, detail=""):
    """Satu baris log per attempt di semua exit path handler, plus satu
    baris tambahan bila _finish gagal memotong biaya (finish_cost_fail)."""
    logger.info(
        "Fishing player=%s box_id=%s rod_id=%s pond_id=%s fishing_level=%s "
        "bait_level=%s status=%s%s",
        session.player_id,
        req.fishing_box_id,
        req.fishing_rod_id,
        req.fishing_pond_id,
        fishing_level,
        bait_level,
        status,
        f" {detail}" if detail else "",
    )


_bait_levels_cache = None


def _bait_levels():
    """{item_id: bait level} untuk semua item tag baitbox (15).
    level = quality + 1; item tanpa field quality (mis. 5021001, 6021)
    adalah Lv.1."""
    global _bait_levels_cache
    if _bait_levels_cache is None:
        _bait_levels_cache = {
            d["i_d"]: d.get("quality", 0) + 1
            for d in res["Item"]["item"]["datas"]
            if d.get("new_bag_item_tag") == 15
        }
    return _bait_levels_cache


_rod_ids_cache = None


def _rod_ids():
    """Id rod yang dikenal (Weapon.json, asset mengandung
    TypeLife/FishingRod) — cek config saja, tanpa cek gather_weapon
    terpasang (rod bukan item tas; gather_weapon tester 0 di semua
    karakter sementara handler equip sendiri tidak memvalidasi
    kepemilikan)."""
    global _rod_ids_cache
    if _rod_ids_cache is None:
        _rod_ids_cache = {
            d["i_d"]
            for d in res["Weapon"]["weapon"]["datas"]
            if "TypeLife/FishingRod" in d.get("asset_full_name", "")
        }
    return _rod_ids_cache


_pond_ids_cache = None


def _pond_ids():
    """Id pond yang dikenal (FishPond.json — hanya 1001)."""
    global _pond_ids_cache
    if _pond_ids_cache is None:
        _pond_ids_cache = {d["i_d"] for d in res["FishPond"]["fish_pond"]["datas"]}
    return _pond_ids_cache


def _fishing_level(player_id):
    life_blob = db.get_life(player_id, LifeType.LIFE_TYPE_Fishing)
    if life_blob:
        info = LifeBaseInfo()
        info.ParseFromString(life_blob)
        return max(info.level, 1)
    return 1


def _cast_cost(level):
    """每次垂钓消耗查 Fishing.fishing_level(i_d=垂钓等级) 的
    need_item_i_d/need_item_count(全表 1~10 级均为精力11 x1)"""
    for e in res["Fishing"]["fishing_level"]["datas"]:
        if e.get("i_d") == level:
            return (
                e.get("need_item_i_d", Config.FISHING_COST_ITEM_FALLBACK),
                e.get("need_item_count", Config.FISHING_COST_COUNT_FALLBACK),
            )
    return Config.FISHING_COST_ITEM_FALLBACK, Config.FISHING_COST_COUNT_FALLBACK


@packet_handler(MsgId.FishingReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = FishingReq()
        req.ParseFromString(data)

        rsp = FishingRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.is_cancel = req.is_cancel
        session.fishing = req.is_cancel == 0

        fishing_level = _fishing_level(session.player_id)
        bait_id = req.fishing_box_id
        bait_level = _bait_levels().get(bait_id, 0) if bait_id else 0

        # Validasi non-cancel, sebelum potongan apa pun dan sebelum Rsp
        # dikirim. Cancel lolos tanpa validasi (perilaku lama).
        if not req.is_cancel:
            if req.fishing_pond_id not in _pond_ids():
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.fishing = False
                _log_fishing(session, req, fishing_level, bait_level, rsp.status)
                session.send(MsgId.FishingRsp, rsp, packet_id)
                return
            if req.fishing_rod_id not in _rod_ids():
                rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
                session.fishing = False
                _log_fishing(session, req, fishing_level, bait_level, rsp.status)
                session.send(MsgId.FishingRsp, rsp, packet_id)
                return
            if bait_id:
                if bait_level == 0:
                    # Bukan baitbox, atau tidak ada di Item.json.
                    rsp.status = StatusCode.StatusCode_BAD_REQ
                    session.fishing = False
                    _log_fishing(session, req, fishing_level, bait_level, rsp.status)
                    session.send(MsgId.FishingRsp, rsp, packet_id)
                    return
                if item_mgr.get_num(session.player_id, bait_id) < 1:
                    rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                    session.fishing = False
                    _log_fishing(session, req, fishing_level, bait_level, rsp.status)
                    session.send(MsgId.FishingRsp, rsp, packet_id)
                    return
                required = _BAIT_LEVEL_REQUIREMENT.get(bait_level, bait_level)
                if fishing_level < required:
                    rsp.status = StatusCode.StatusCode_BAD_REQ
                    session.fishing = False
                    _log_fishing(session, req, fishing_level, bait_level, rsp.status)
                    session.send(MsgId.FishingRsp, rsp, packet_id)
                    return

        # Bait memperluas pool ikan sampai max(fishing_level, bait_level).
        # Di bawah gate di atas, bait_level selalu <= fishing_level
        # (syarat >= level bait), jadi ekspansi saat ini no-op; max() tetap
        # dipakai sebagai pengaman bila data syarat berubah.
        effective_level = max(fishing_level, bait_level)

        cost_item_id, cost_count = _cast_cost(fishing_level)
        rsp.fishing_event_result.cost_endurance = cost_count
        total_time = random.randint(3, 20)
        rsp.fishing_event_result.cost_time = total_time
        while total_time > 1:
            event = rsp.fishing_event_result.fishing_event_list.add()
            event_s = random.sample(res["Fishing"]["fishing_event"]["datas"], 1)[0]
            event.i_d = event_s["i_d"]
            event.index = random.sample(event_s["fishing_event_items"], 1)[0]["index"]
            total_time -= 5
        has_fish = random.randint(0, 1)
        fish_id = 0
        if (
            has_fish
        ):  # 鱼获计入任务/成就进度(见捕获后 make_Achieve); 额外鱼竿耐久表无配置
            # 鱼按 Fishing.fishing_info 的 need_level<=有效等级
            # (max(垂钓等级, 鱼饵等级)) 且 is_show 过滤, 长度取该鱼
            # min_size~max_size
            candidates = [
                f
                for f in res["Fishing"]["fishing_info"]["datas"]
                if f.get("is_show") and f.get("need_level", 1) <= effective_level
            ]
            if not candidates:
                candidates = list(res["Fishing"]["fishing_info"]["datas"])
            fish_s = random.sample(candidates, 1)[0]
            fish_id = fish_s["i_d"]
            fish = rsp.fishing_event_result.fish_infos.add()
            fish.i_d = fish_id
            fish.length = random.uniform(
                fish_s.get("min_size", 1), fish_s.get("max_size", 200)
            )
        _log_fishing(session, req, fishing_level, bait_level, rsp.status)
        session.send(MsgId.FishingRsp, rsp, packet_id)  # 1397,1398

        # 鱼获计入任务/成就进度(条件 param=鱼 id)
        if has_fish:
            make_Achieve(session, fish_id)
            # 成就计数(见 utils/achieve_track 事件层): 成功钓鱼(含昼夜/体型/
            # 鱼获归族)
            info_s = next(
                f
                for f in res["Fishing"]["fishing_info"]["datas"]
                if f["i_d"] == fish_id
            )
            life_blob = db.get_life(session.player_id, LifeType.LIFE_TYPE_Fishing)
            if life_blob:
                life_info = LifeBaseInfo()
                life_info.ParseFromString(life_blob)
                life_info.proficiency_value += 10
                db.set_life(
                    session.player_id,
                    LifeType.LIFE_TYPE_Fishing,
                    life_info.SerializeToString(),
                )
                prof_notice = LifeProficiencyNotice()
                prof_notice.status = StatusCode.StatusCode_OK
                prof_notice.life_proficiency.life_type = LifeType.LIFE_TYPE_Fishing
                prof_notice.life_proficiency.proficiency_value = (
                    life_info.proficiency_value
                )
                session.send(MsgId.LifeProficiencyNotice, prof_notice, 0)
                life_achieve.notify(session, LifeType.LIFE_TYPE_Fishing)
            achieve_track.report(
                session,
                "fish",
                fish=fish_id,
                day=info_s.get("new_day_type"),
                classify=info_s.get("new_fish_classify_type"),
            )
        else:
            achieve_track.report(session, "fish_fail")

        # 等待上钩时间不阻塞包处理队列(否则心跳/其他请求被饿死):
        # FishingRsp 已即时返回, 结果通知按 cost_time 延迟下发
        def _finish():
            time.sleep(rsp.fishing_event_result.cost_time)
            if not session.fishing or session.running is False:
                return
            result = FishingResultNotice()

            # 发放钓到的鱼
            grant_list = []
            if has_fish:
                grant_list.append((fish_id, 1))

            # 扣除精力 + 1 bait box (bila memakai bait)
            cost_list = [(cost_item_id, cost_count)]
            if bait_id:
                cost_list.append((bait_id, 1))

            # 先扣后发, 统一走 items 模块; consume_items atomik — gagal
            # (bait/energi hilang saat menunggu) -> tidak ada yang
            # terpotong, ikan tidak diberi.
            if (
                item_mgr.consume_items(
                    session.player_id,
                    cost_list,
                    pack_notice=result,
                    session=session,
                )
                is False
            ):
                result.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
                _log_fishing(
                    session,
                    req,
                    fishing_level,
                    bait_level,
                    result.status,
                    "finish_cost_fail",
                )
                session.send(MsgId.FishingResultNotice, result, 0)
                return
            if grant_list:
                item_mgr.grant_items(
                    session.player_id,
                    grant_list,
                    pack_notice=result,
                    session=session,
                )

            result.status = StatusCode.StatusCode_OK
            session.send(MsgId.FishingResultNotice, result, 0)

        _timer = threading.Timer(rsp.fishing_event_result.cost_time, _finish)
        _timer.daemon = True  # 结果通知为装饰性推送, 不应拖延进程退出/落盘
        _timer.start()
