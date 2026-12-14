"""活动实例、奖励模板和登录状态的统一解析。"""

from datetime import datetime
import time

from config import Config
from proto import net_pb2 as pb
from network.msg_id import MsgId
import utils.db as db
from utils import achieve_track, refresh
from utils.res_loader import res

_PERIOD_SPECS = None
_TEMPLATE_IDS = {}
_ROW_BY_ID = {}
_LIFE_TRACKER_LEVELS = None
_STATIC_TRACKER_IDS = None
# Cache active_instances(): entries (aid -> kind/template/start/end) hanya
# bergantung pada data statis (res + Config); TTL 60 detik. Filter
# start/end terhadap waktu sekarang tetap dihitung ulang tiap panggilan
# di active_instances(), jadi aktivitas muncul/hilang tepat waktu.
_ACTIVE_INSTANCES_ENTRIES = None
_ACTIVE_INSTANCES_AT = 0.0
_ACTIVE_INSTANCES_TTL = 60.0


def _row_by_id(sheet, sub, row_id):
    """按 id 缓存配置行, 避免每次登录/每个活动实例线性 next() 扫资源表。"""
    key = (sheet, sub, row_id)
    row = _ROW_BY_ID.get(key)
    if row is None:
        row = next(
            (r for r in res[sheet][sub]["datas"] if r["i_d"] == row_id),
            {},
        )
        _ROW_BY_ID[key] = row
    return row


def period_specs():
    """周期任务只保存通用计数的基线，不另存行为次数。"""
    global _PERIOD_SPECS
    if _PERIOD_SPECS is None:
        specs = {}
        for aid, kind, template, _, _ in active_instances():
            if kind == 3:
                row = _row_by_id("BattlePass", "battle_pass", template)
                for key, period in (("day_quest_i_d", "d"), ("week_quest_i_d", "w")):
                    group = _row_by_id(
                        "BattlePass", "battle_pass_queset", row.get(key)
                    )
                    for item in group.get("battle_pass_queset_item", ()):
                        specs[item["achieve_i_d"]] = (aid, period)
            elif kind == 4:
                row = _row_by_id("ActivityRegular", "activity_regular", template)
                pools = {row.get("daily_pool_i_d"), row.get("daily_refresh_pool_i_d")}
                for pool in res["ActivityRegular"]["activity_regular_pool"]["datas"]:
                    if pool["i_d"] in pools:
                        for item in pool.get("activity_regular_pool_item", ()):
                            specs[item["achieve_i_d"]] = (aid, "d")
        _PERIOD_SPECS = specs
    return _PERIOD_SPECS


def period_token(condition_id):
    spec = period_specs().get(condition_id)
    if spec is None:
        return ""
    return (
        f"d{refresh.day_index()}" if spec[1] == "d" else "w" + time.strftime("%G-W%V")
    )


def prepare_counter_period(player_id, condition_id, current):
    token = period_token(condition_id)
    if not token:
        return
    key = f"{condition_id}:{token}"
    if db.get_kv(player_id, "activity_counter_base", key) is None:
        db.set_kv(player_id, "activity_counter_base", key, current)


def condition_progress(
    player_id, condition_id, progress_map=None, kv_map=None, pending_writes=None
):
    """条件当前(按周期扣除基线后)计数。

    可选的 progress_map / kv_map / pending_writes 供 quest_trackers 复用批量
    查询结果; 不传时保持原有的逐条查询路径。
    """
    count = (
        progress_map.get(condition_id, 0)
        if progress_map is not None
        else achieve_track.progress(player_id, condition_id)
    )
    token = period_token(condition_id)
    if not token:
        return count
    key = f"{condition_id}:{token}"
    if kv_map is None:
        prepare_counter_period(player_id, condition_id, count)
        baseline = db.get_kv(player_id, "activity_counter_base", key, 0)
    else:
        baseline = kv_map.get(key)
        if baseline is None:
            # prepare_counter_period 写入后原路径会立刻读到该值作为基线
            if pending_writes is None:
                db.set_kv(player_id, "activity_counter_base", key, count)
            else:
                pending_writes[key] = count
            baseline = count
    return max(0, count - int(baseline))


def bp_claim_key(activity_id, condition_id):
    token = period_token(condition_id)
    return f"{activity_id}:{condition_id}" + (f":{token}" if token else "")


def template_id(activity_id):
    cached = _TEMPLATE_IDS.get(activity_id)
    if cached is not None:
        return cached
    override = Config.ACTIVITY_INSTANCES.get(activity_id)
    if override:
        result = override[1]
    else:
        row = next(
            (
                r
                for r in res["Activity"]["activity"]["datas"]
                if r.get("i_d") == activity_id
            ),
            None,
        )
        result = row.get("activity_i_d", activity_id) if row else activity_id
    _TEMPLATE_IDS[activity_id] = result
    return result


def _active_entries():
    """aid -> (kind, template, start, end); dibangun dari tabel Activity yang
    statis + Config, di-cache paling sering 1x/menit (TTL 60 detik).

    Aman: entries hanya bergantung pada data statis (res + Config). Satu-satunya
    bagian yang bergantung waktu adalah filter start/end di active_instances(),
    yang tetap dihitung ulang tiap panggilan — jadi aktivitas muncul/hilang
    tepat waktu, sementara scan 311 baris + strptime hanya jalan <=1x/menit.
    """
    global _ACTIVE_INSTANCES_ENTRIES, _ACTIVE_INSTANCES_AT
    now = time.time()
    if (
        _ACTIVE_INSTANCES_ENTRIES is not None
        and now - _ACTIVE_INSTANCES_AT < _ACTIVE_INSTANCES_TTL
    ):
        return _ACTIVE_INSTANCES_ENTRIES
    replaced = {
        (kind, template) for kind, template, _, _ in Config.ACTIVITY_INSTANCES.values()
    }
    entries = {
        aid: entry
        for aid, entry in Config.ACTIVITY_INSTANCES.items()
        if aid in Config.ACTIVITY_VISIBLE_IDS
    }
    for row in res["Activity"]["activity"]["datas"]:
        aid = row["i_d"]
        kind = row.get("new_activity_type", 0)
        template = row.get("activity_i_d", aid)
        if (
            aid not in Config.ACTIVITY_VISIBLE_IDS
            or aid in entries
            or aid in Config.INACTIVE_ACTIVITY_IDS
            or (kind, template) in replaced
        ):
            continue
        opening = row.get("opening_time")
        closing = row.get("closing_time")
        start = (
            int(datetime.strptime(opening, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
            if opening
            else 0
        )
        end = (
            int(datetime.strptime(closing, "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
            if closing
            else 0
        )
        entries[aid] = (kind, template, start, end)
    _ACTIVE_INSTANCES_ENTRIES = entries
    _ACTIVE_INSTANCES_AT = now
    return entries


def active_instances():
    now = int(time.time() * 1000)
    entries = _active_entries()
    return [
        (aid, *entries[aid])
        for aid in Config.ACTIVITY_VISIBLE_IDS
        if aid in entries
        for kind, template, start, end in (entries[aid],)
        if start <= now and (not end or now <= end)
    ]


def _life_tracker_levels():
    """(sheet, level_sheet, quest_key) -> {level: [(condition_id, limit), ...]}"""
    global _LIFE_TRACKER_LEVELS
    if _LIFE_TRACKER_LEVELS is None:
        cache = {}
        for sheet, level_sheet, quest_key in Config.LIFE_ACHIEVE_LIFE_TABLES.values():
            by_level = {}
            for row in res[sheet][level_sheet]["datas"]:
                # 与原 next() 一致: 同一等级取第一行
                by_level.setdefault(
                    row["i_d"],
                    tuple(
                        (item["achieve_condition_i_d"], item.get("complete_limit", 0))
                        for item in row.get(quest_key, ())
                    ),
                )
            cache[(sheet, level_sheet, quest_key)] = by_level
        _LIFE_TRACKER_LEVELS = cache
    return _LIFE_TRACKER_LEVELS


def _static_tracker_ids():
    """通用能力族 tracker 条件 id(资源静态, 保持原有顺序)。"""
    global _STATIC_TRACKER_IDS
    if _STATIC_TRACKER_IDS is None:
        _STATIC_TRACKER_IDS = tuple(
            row["i_d"]
            for row in res["Achieve"]["achieve"]["datas"]
            if row.get("new_function_of_achievement") == 32
            and row.get("i_d")
            and row["i_d"] not in Config.HIDDEN_EVENT_TRACKERS
        )
    return _STATIC_TRACKER_IDS


def tracker_specs(player_id):
    """从生活等级、通用能力族和当前活动实际配置构造条件集合。"""
    entries = {}
    life_levels = _life_tracker_levels()
    for life_type, table in Config.LIFE_ACHIEVE_LIFE_TABLES.items():
        blob = db.get_life(player_id, life_type)
        info = pb.LifeBaseInfo()
        if blob:
            info.ParseFromString(blob)
        for aid, limit in life_levels[table].get(max(1, info.level), ()):
            entries[aid] = (0, limit)
    for aid in _static_tracker_ids():
        entries[aid] = (0, 0)
    for aid, kind, template, _, _ in active_instances():
        if kind == 0:
            row = _row_by_id("ActivityQuest", "activity_quest", template)
            for item in row.get("activity_quest_achieve_items", ()):
                entries[item["achieve_i_d"]] = (aid, 0)
        elif kind == 3:
            row = _row_by_id("BattlePass", "battle_pass", template)
            groups = {
                row.get(key)
                for key in ("day_quest_i_d", "week_quest_i_d", "season_quest_i_d")
            }
            for group in res["BattlePass"]["battle_pass_queset"]["datas"]:
                if group["i_d"] in groups:
                    for item in group.get("battle_pass_queset_item", ()):
                        entries[item["achieve_i_d"]] = (aid, 0)
        elif kind == 4:
            row = _row_by_id("ActivityRegular", "activity_regular", template)
            pools = {
                row.get(key)
                for key in (
                    "daily_pool_i_d",
                    "pool_i_d",
                    "daily_refresh_pool_i_d",
                    "random_pool_i_d",
                )
            }
            for pool in res["ActivityRegular"]["activity_regular_pool"]["datas"]:
                if pool["i_d"] in pools:
                    for item in pool.get("activity_regular_pool_item", ()):
                        entries[item["achieve_i_d"]] = (aid, 0)
    return entries


def quest_trackers(player_id, condition_ids=None):
    entries = tracker_specs(player_id)
    selected = entries if condition_ids is None else condition_ids
    conditions = [cid for cid in selected if cid in entries]
    if not conditions:
        return []

    # 条件计数、周期基线与生活熟练度基线各批量取一次, 顺序与旧逐条路径一致。
    progress_map = achieve_track.progress_map(player_id, conditions)
    day_prefix = f"{refresh.day_index()}:"
    counter_keys = []
    life_keys = []
    for cid in conditions:
        token = period_token(cid)
        if token:
            counter_keys.append(f"{cid}:{token}")
        if entries[cid][1] and cid // 10000 != 2001:
            life_keys.append(day_prefix + str(cid))
    counter_kv = (
        db.get_kv_map(player_id, "activity_counter_base", counter_keys)
        if counter_keys
        else {}
    )
    life_kv = (
        db.get_kv_map(player_id, "life_proficiency_base", life_keys) if life_keys else {}
    )
    pending_counter = {}
    pending_life = {}

    result = []
    for condition_id in conditions:
        activity_id, limit = entries[condition_id]
        count = condition_progress(
            player_id,
            condition_id,
            progress_map=progress_map,
            kv_map=counter_kv,
            pending_writes=pending_counter,
        )
        target = achieve_track.target_of(condition_id) or 1
        quest = pb.Quest(
            status=pb.QuestStatus_InProgress, bonus_times=1, activity_id=activity_id
        )
        condition = quest.conditions.add(
            condition_id=condition_id, status=pb.QuestStatus_InProgress
        )
        if condition_id // 10000 == 2001:
            # 事件tracker只提示该行为发生；永久累计值不映射成完成状态。
            pass
        elif limit:
            key = day_prefix + str(condition_id)
            baseline = life_kv.get(key)
            if baseline is None:
                baseline = count
                pending_life[key] = baseline
            complete, remainder = divmod(max(0, count - int(baseline)), target)
            quest.complete_count = min(complete, limit)
            condition.progress = remainder if complete < limit else 0
        else:
            condition.progress = min(count, target)
            if count >= target:
                condition.status = pb.QuestStatus_Completed
                quest.status = pb.QuestStatus_Completed
                if db.has_claimed(
                    player_id, "activity_quest",
                    f"{activity_id}:achieve:{condition_id}",
                ):
                    # Sudah diklaim: tandai agar client tidak menampilkan tombol
                    # klaim lagi (quest aktivitas didaftarkan dengan limit=0
                    # sehingga cabang elif limit: tidak pernah mengisi
                    # complete_count untuk mereka).
                    quest.complete_count = 1
        result.append(quest)

    if pending_counter:
        db.set_kv_many(player_id, "activity_counter_base", pending_counter.items())
    if pending_life:
        db.set_kv_many(player_id, "life_proficiency_base", pending_life.items())
    return result


def _bp_has_buy(player_id):
    """Apakah jalur paid (MASTER) battle pass terbuka untuk pemain ini.

    Aturan SAMA dengan _bp_paid_unlocked di GetActivityBattlePassLevelReward
    dan _bp_has_buy di ShopBuy: paid terbuka bila SATU SAJA karakter yang
    dimiliki sudah unlock (Character.is_unlock_payment).
    """
    for blob in db.get_characters(player_id) or ():
        chr = pb.Character()
        try:
            chr.ParseFromString(blob)
        except Exception:
            continue
        if chr.is_unlock_payment:
            return True
    return False


def send_login_notices(session):
    pid = session.player_id
    notices = {
        0: pb.ActivityQuestDataNotice(status=pb.StatusCode_OK),
        1: pb.ActivitySignInDataNotice(status=pb.StatusCode_OK),
        2: pb.ActivityGiftDataNotice(status=pb.StatusCode_OK),
        3: pb.ActivityBattlePassInfoNotice(status=pb.StatusCode_OK),
        4: pb.ActivityRegularDataNotice(status=pb.StatusCode_OK),
        6: pb.ActivityTurntableDataNotice(status=pb.StatusCode_OK),
    }
    now = int(time.time())
    day = str(refresh.day_index())
    for aid, kind, template, start, end in active_instances():
        notice = notices.get(kind)
        if notice is None:
            continue
        info = notice.activities.add() if kind == 6 else notice.info.add()
        info.activity_id, info.open_time, info.close_time = aid, start, end
        if kind == 1:
            if db.get_kv(pid, "sign_in", f"{aid}:last") != day:
                db.incr_kv(pid, "sign_in", f"{aid}:days")
                db.set_kv(pid, "sign_in", f"{aid}:last", day)
            info.login_day = int(db.get_kv(pid, "sign_in", f"{aid}:days", 0))
            initialized = db.get_kv(pid, "sign_in", f"{aid}:init", 0)
            if not initialized:
                initialized = db.get_players_info(pid, "create_time")[0]
                db.set_kv(pid, "sign_in", f"{aid}:init", initialized)
            info.init_time = int(initialized)
            info.reward_id = sum(
                1 << int(key.split(":")[1])
                for key in db.get_claimed(pid, "activity_sign")
                if key.startswith(f"{aid}:")
            )
        elif kind == 0:
            info.open_day = max(1, (now - start // 1000) // 86400 + 1) if start else 1
            for key in db.get_claimed(pid, "activity_quest"):
                parts = key.split(":")
                if len(parts) == 3 and parts[0] == str(aid):
                    if parts[1] == "progress":
                        # progress_reward adalah uint32 tunggal (bukan
                        # repeated): tier yang diklaim disimpan sebagai
                        # bitmask, mengikuti pola kind==1 sign-in
                        # (reward_id) di fungsi yang sama.
                        tier = int(parts[2])
                        if 0 <= tier < 32:
                            info.progress_reward |= 1 << tier
                    else:
                        info.reward_achieve.append(int(parts[2]))
        elif kind == 4:
            row = next(
                (
                    r
                    for r in res["ActivityRegular"]["activity_regular"]["datas"]
                    if r["i_d"] == template
                ),
                {},
            )
            for pool_type, field, key in (
                (1, "daily_achieve", "daily_pool_i_d"),
                (3, "pool_achieve", "pool_i_d"),
                (1, "daily_refresh_achieve", "daily_refresh_pool_i_d"),
                (2, "pool_achieve", "random_pool_i_d"),
            ):
                pool = next(
                    (
                        r
                        for r in res["ActivityRegular"]["activity_regular_pool"][
                            "datas"
                        ]
                        if r["i_d"] == row.get(key)
                    ),
                    {},
                )
                pool_items = pool.get("activity_regular_pool_item", ())
                for item in pool_items:
                    condition = item["achieve_i_d"]
                    claim_key = f"{aid}:{pool_type}:{condition}"
                    if pool_type == 1:
                        claim_key += f":d{day}"
                    is_reward = db.has_claimed(pid, "activity_regular", claim_key)
                    if is_reward:
                        # Tier yang sudah diklaim tidak dicantumkan di
                        # notice 1994: client mengabaikan is_reward dan
                        # tetap merender tombol Claim dari kondisi achieve
                        # (daily login, tipe 82) yang selesai — satu-satunya
                        # tuas server-side agar panel tidak muncul lagi
                        # setelah relog/pindah map. Hari game berikut
                        # (suffix :d baru) has_claimed False sehingga tier
                        # muncul lagi sebagai claimable.
                        continue
                    getattr(info, field).add(
                        achieve_id=condition,
                        is_reward=is_reward,
                    )
        elif kind == 3:
            info.level, info.total_exp, info.current_exp = db.bp_get_exp(pid, aid)
            info.week_exp = int(
                db.get_kv(pid, "battle_pass_week", "exp:" + time.strftime("%G-W%V"), 0)
            )
            row = next(
                (
                    r
                    for r in res["BattlePass"]["battle_pass"]["datas"]
                    if r["i_d"] == template
                ),
                {},
            )
            for field, key in (
                ("daily_achieve_reward_lst", "day_quest_i_d"),
                ("weekly_achieve_reward_lst", "week_quest_i_d"),
                ("season_achieve_reward_lst", "season_quest_i_d"),
            ):
                group = next(
                    (
                        r
                        for r in res["BattlePass"]["battle_pass_queset"]["datas"]
                        if r["i_d"] == row.get(key)
                    ),
                    {},
                )
                for quest in group.get("battle_pass_queset_item", ()):
                    condition = quest["achieve_i_d"]
                    if db.has_claimed(
                        pid, "bp_quest_reward", bp_claim_key(aid, condition)
                    ):
                        getattr(info, field).append(condition)
            # has_buy + daftar reward level yang sudah diklaim (free/paid):
            # tanpa ketiganya client tidak pernah menerima has_buy=True —
            # paid row tetap gembok dan hadiah tampil belum diklaim sesudah
            # relog, walau server sudah meng-grant-nya (tester 30 Nov 21:08).
            # Aturan has_buy SAMA dengan _bp_paid_unlocked di
            # GetActivityBattlePassLevelReward / _bp_has_buy di ShopBuy;
            # parser kunci klaim SAMA dengan _push_bp_info_notice di
            # ShopBuy ("{aid}:{level}:{True/False}").
            info.has_buy = _bp_has_buy(pid)
            free_lv = []
            paid_lv = []
            for key in db.get_claimed(pid, "bp_level_reward"):
                parts = key.split(":")
                if len(parts) == 3 and parts[0] == str(aid):
                    try:
                        level = int(parts[1])
                    except ValueError:
                        continue
                    if parts[2] == "True":
                        free_lv.append(level)
                    elif parts[2] == "False":
                        paid_lv.append(level)
            info.free_lv_reward_lst.extend(sorted(free_lv))
            info.payment_lv_reward_lst.extend(sorted(paid_lv))
        elif kind == 2:
            info.rewarded_id_lst.extend(
                int(key.split(":")[1])
                for key in db.get_claimed(pid, "activity_gift")
                if key.startswith(f"{aid}:")
            )
        elif kind == 6:
            row = next(
                (
                    r
                    for r in res["ActivityTurntable"]["activity_turntable"]["datas"]
                    if r["i_d"] == template
                ),
                {},
            )
            pool = next(
                (
                    r
                    for r in res["ActivityTurntable"]["turntable_pool"]["datas"]
                    if r["i_d"] == row.get("turntable_pool_i_d")
                ),
                {},
            )
            used = db.get_turntable_used_counts(pid, aid)
            for item in pool.get("turntable_pool_item", ()):
                slot = info.items[item["index"]]
                slot.index, slot.item_id, slot.item_num = (
                    item["index"],
                    item["item_i_d"],
                    item["item_num"],
                )
                slot.remain_count = max(
                    0, item.get("limit_num", 0) - used.get(slot.index, 0)
                )
                slot.is_special = item.get("is_special", False)
            info.single_discount = not db.has_turntable_drawn(pid, aid)
    # 官服登录序列；未参与的玩法仍发送空状态通知。
    for kind in (4, 3, 2):
        notice = notices[kind]
        session.send(getattr(MsgId, type(notice).__name__), notice, 0)
    session.send(
        MsgId.ActivityRecallNotice, pb.ActivityRecallNotice(status=pb.StatusCode_OK), 0
    )
    for kind in (1, 0):
        notice = notices[kind]
        session.send(getattr(MsgId, type(notice).__name__), notice, 0)
    session.send(
        MsgId.ActivitySandbagNotice,
        pb.ActivitySandbagNotice(status=pb.StatusCode_OK),
        0,
    )
    session.send(
        MsgId.ActivityKoiNotice, pb.ActivityKoiNotice(status=pb.StatusCode_OK), 0
    )
    session.send(MsgId.ActivityTurntableDataNotice, notices[6], 0)
