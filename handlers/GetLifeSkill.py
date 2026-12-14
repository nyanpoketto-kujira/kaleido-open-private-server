from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import GetLifeSkillReq, GetLifeSkillRsp, StatusCode

import logging

import utils.db as db
from utils.res_loader import res

logger = logging.getLogger(__name__)


def _log_get_life_skill(session, req, entries, status):
    """Satu baris log per percobaan 1395 di semua exit path — sebelumnya
    handler ini tanpa logging sama sekali, sehingga pembukaan panel life
    skill tidak meninggalkan jejak di konsol."""
    logger.info(
        "GetLifeSkill player=%s life_type=%s entries=%s status=%s",
        session.player_id,
        req.life_type,
        entries,
        status,
    )


@packet_handler(MsgId.GetLifeSkillReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = GetLifeSkillReq()
        req.ParseFromString(data)

        rsp = GetLifeSkillRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.life_type = req.life_type
        if req.life_type == 5:
            # Sewing (5): kirim STATE TERSIMPAN, satu entri per skill pohon
            # Spin.spin_spell (lv tersimpan, atau 0 eksplisit bila belum
            # dipelajari). Cabang lama mengirim seluruh pohon statis
            # (5 skill x lv 1-10 = 50 entri) sehingga client menampilkan
            # Lv.10 "Max Level Reached" untuk semua skill.
            skills = db.get_life_skills(session.player_id, req.life_type)
            seen = set()
            for sp in res.get("Spin", {}).get("spin_spell", {}).get("datas", []):
                skill_id = sp["i_d"]
                seen.add(skill_id)
                lv, start_time = skills.get(skill_id, (0, 0))
                sk = rsp.skill_info.add()
                sk.skill_id = skill_id
                sk.lv = lv
                sk.start_study_time = start_time
            # State tersimpan di luar pohon (mis. dari learn sebelum
            # perbaikan) tetap dikirim, supaya tidak ada progres yang hilang.
            for skill_id, (lv, start_time) in skills.items():
                if skill_id in seen:
                    continue
                sk = rsp.skill_info.add()
                sk.skill_id = skill_id
                sk.lv = lv
                sk.start_study_time = start_time
        else:
            skills = db.get_life_skills(session.player_id, req.life_type)
            for skill_id, (lv, start_time) in skills.items():
                skill = rsp.skill_info.add()
                skill.skill_id = skill_id
                skill.lv = lv
                skill.start_study_time = start_time
        _log_get_life_skill(
            session, req, len(rsp.skill_info), StatusCode.StatusCode_OK
        )
        session.send(MsgId.GetLifeSkillRsp, rsp, packet_id)  # 1395,1396
