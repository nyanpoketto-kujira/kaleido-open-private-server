import logging

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    Character,
    CharacterSkillLevelUpReq,
    CharacterSkillLevelUpRsp,
    CharacterSkill,
    ItemDetail,
    PackNotice,
    StatusCode,
)
import utils.db as db
from utils import item_mgr
from utils.res_loader import res
from utils import achieve_track

logger = logging.getLogger(__name__)

MAX_SKILL_LEVEL = 10


def _get_skill_level(player_id, char_id, skill_id) -> int:
    raw = db.get_kv(player_id, "skills", f"{char_id}:{skill_id}", b"")
    return int(raw) if raw else 1


_spell_map_cache = None
_level_up_cost_map_cache = None


def _spell_map():
    """i_d -> Spell.spell_info entry (module cache; res is static)."""
    global _spell_map_cache
    if _spell_map_cache is None:
        _spell_map_cache = {}
        info = res.get("Spell", {}).get("spell_info", {})
        for entry in info.get("datas", ()):  # lists are tuples in res
            _spell_map_cache[entry.get("i_d")] = entry
    return _spell_map_cache


def _level_up_cost_map():
    """cost_i_d -> Spell.spell_level_up_info entry (module cache)."""
    global _level_up_cost_map_cache
    if _level_up_cost_map_cache is None:
        _level_up_cost_map_cache = {}
        info = res.get("Spell", {}).get("spell_level_up_info", {})
        for entry in info.get("datas", ()):  # lists are tuples in res
            _level_up_cost_map_cache[entry.get("i_d")] = entry
    return _level_up_cost_map_cache


def _fallback_cost():
    """Old behaviour: first spell_level_up_info entry (datas[0] = 10001).

    Used only when the skill has no cost data at all (unknown skill, or
    missing cost table) — keeps the pre-fix behaviour for those cases.
    """
    info = res.get("Spell", {}).get("spell_level_up_info", {})
    datas = info.get("datas", ())
    if datas and datas[0].get("spell_level_up_info_item"):
        it = datas[0]["spell_level_up_info_item"][0]
        return list(zip(it.get("item_i_d", ()), it.get("num", ())))
    return []


def _resolve_skill_cost(skill_id, cur_level):
    """Real per-skill per-level cost for leveling skill_id from cur_level.

    Returns (cost_list, reject_status):
    - cost_list: [(item_id, num), ...] to charge.
    - reject_status None: proceed with the charge.
    - reject_status StatusCode_CharacterSkillLvIsMax (853): the skill
      cannot level further (level 10, or no further level defined).
    - reject_status StatusCode_CFG_NOT_FOUND (12): no cost config exists
      for this level (e.g. limited ultimate 3010505 has no cost_i_d at
      any level) — the upgrade has no price, so it cannot be bought.
    """
    if cur_level >= MAX_SKILL_LEVEL:
        return [], StatusCode.StatusCode_CharacterSkillLvIsMax
    spell = _spell_map().get(skill_id)
    if spell is None:
        return _fallback_cost(), None
    cur_entry = None
    for e in spell.get("spell_configure_items", ()):  # tuple in res
        if e.get("level") == cur_level:
            cur_entry = e
            break
    if cur_entry is None:
        # No data for the current level (beyond the defined list):
        # no further level exists.
        return [], StatusCode.StatusCode_CharacterSkillLvIsMax
    cost_id = cur_entry.get("cost_i_d")
    if cost_id is None:
        # No price defined for this level: no cost config to charge.
        return [], StatusCode.StatusCode_CFG_NOT_FOUND
    cost_entry = _level_up_cost_map().get(cost_id)
    if cost_entry is None:
        return [], StatusCode.StatusCode_CFG_NOT_FOUND
    items = cost_entry.get("spell_level_up_info_item") or []
    if not items:
        return [], StatusCode.StatusCode_CFG_NOT_FOUND
    it = items[0]
    return list(zip(it.get("item_i_d", ()), it.get("num", ()))), None


def _sync_skill_to_blob(player_id, char_id, skill_id, new_level, blob):
    """Write the new skill level into the stored Character blob.

    The client panel reads character_skill_list from the blob sent at
    login, so a KV-only update resets the display to LV 1 on relog.
    Adds the entry when the skill is missing from the blob (ultimate).
    """
    ch = Character()
    ch.ParseFromString(blob)
    for s in ch.character_skill_list:
        if s.skill_id == skill_id:
            s.skill_level = new_level
            break
    else:
        s = ch.character_skill_list.add()
        s.skill_id = skill_id
        s.skill_level = new_level
    db.set_character(player_id, char_id, ch.SerializeToString())


def _log_skill_up(session, req, cur_level, new_level, cost_list, status):
    """One log line per attempt, all exit paths (the old handler was
    completely silent — 0 traces of packets 1035/1036 in console)."""
    logger.info(
        "CharacterSkillLevelUp player=%s char_id=%s skill_id=%s "
        "level=%s->%s cost=%s status=%s",
        session.player_id,
        req.char_id,
        req.skill_id,
        cur_level,
        new_level,
        cost_list,
        status,
    )


@packet_handler(MsgId.CharacterSkillLevelUpReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterSkillLevelUpReq()
        rsp = CharacterSkillLevelUpRsp()
        req.ParseFromString(data)

        rsp.status = StatusCode.StatusCode_OK
        rsp.char_id = req.char_id

        # 角色需已拥有
        chr_blobs = db.get_characters(session.player_id, req.char_id)
        if not chr_blobs:
            rsp.status = StatusCode.StatusCode_CharNotExist
            _log_skill_up(session, req, 0, 0, [], rsp.status)
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        cur_level = _get_skill_level(session.player_id, req.char_id, req.skill_id)
        if cur_level < 1:
            # Corrupt KV (blob default is 1); align with the blob.
            cur_level = 1

        # 升级消耗: biaya asli per skill per level dari Spell data
        # (spell_info[].spell_configure_items[cur_level].cost_i_d ->
        # spell_level_up_info). Kode lama selalu menagih datas[0]
        # (10001) untuk semua skill/level — salah untuk skill ex/
        # ultimate (30001) dan undercharge di level tinggi.
        cost_list, reject_status = _resolve_skill_cost(req.skill_id, cur_level)
        if reject_status is not None:
            # Level 10 / di luar daftar level (853), atau tidak ada
            # konfigurasi biaya untuk level ini (12): tidak bisa naik.
            rsp.status = reject_status
            _log_skill_up(session, req, cur_level, cur_level, cost_list, rsp.status)
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        rsp1 = PackNotice()
        rsp1.status = StatusCode.StatusCode_OK
        if cost_list and not item_mgr.consume_items(
            session.player_id, cost_list, pack_notice=rsp1, session=session
        ):
            rsp.status = StatusCode.StatusCode_ITEM_NOT_ENOUGH
            _log_skill_up(session, req, cur_level, cur_level, cost_list, rsp.status)
            session.send(MsgId.CharacterSkillLevelUpRsp, rsp, packet_id)
            return

        new_level = cur_level + 1
        db.set_kv(
            session.player_id,
            "skills",
            f"{req.char_id}:{req.skill_id}",
            str(new_level).encode(),
        )

        # Sinkronkan level skill ke blob karakter: panel membaca
        # character_skill_list dari blob saat login; hanya tulis KV
        # membuat tampilan kembali ke LV 1 setelah relog. Blob adalah
        # cache tampilan — bila sinkronisasi gagal, level-up tetap
        # berhasil (KV otoritatif) dan kegagalan tercatat di log.
        try:
            _sync_skill_to_blob(
                session.player_id,
                req.char_id,
                req.skill_id,
                new_level,
                chr_blobs[0],
            )
        except Exception:
            logger.warning(
                "CharacterSkillLevelUp blob sync failed player=%s char_id=%s "
                "skill_id=%s level=%s",
                session.player_id,
                req.char_id,
                req.skill_id,
                new_level,
                exc_info=True,
            )

        rsp.skill.skill_id = req.skill_id
        rsp.skill.skill_level = new_level

        _log_skill_up(session, req, cur_level, new_level, cost_list, rsp.status)
        session.send(
            MsgId.CharacterSkillLevelUpRsp, rsp, packet_id
        )  # 角色技能升级 1035 1036
        # 成就: 升级角色技能(必杀技一并计入, 服务端无技能类别字段; 事件层归族)
        achieve_track.report(session, "skill_up")
        if rsp1.items:
            session.send(MsgId.PackNotice, rsp1, 0)
