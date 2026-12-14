from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId

from proto.net_pb2 import (
    CharacterGatherWeaponUpdateReq,
    CharacterGatherWeaponUpdateRsp,
    StatusCode,
    Character,
    ServerSceneSyncDataNotice,
    SceneActionType,
)

import utils.db as db
from server.scene_data import up_scene_action


@packet_handler(MsgId.CharacterGatherWeaponUpdateReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = CharacterGatherWeaponUpdateReq()
        req.ParseFromString(data)

        character_id = req.character_id
        weapon_id = req.weapon_id

        character_data = db.get_characters(session.player_id, character_id)
        if not character_data:
            rsp = CharacterGatherWeaponUpdateRsp()
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.CharacterGatherWeaponUpdateRsp, rsp, packet_id)
            return

        character = Character()
        character.ParseFromString(character_data[0])
        character.gather_weapon = weapon_id

        db.set_character(session.player_id, character_id, character.SerializeToString())

        # 场景同步: 写到队伍中该角色自己的槽位, 不要硬编码 char1——
        # 否则 char2/char3 的采集武器永远不同步, 而 char1 的会被其他角色的工具覆盖。
        if character_id in db.get_players_info(session.player_id, "team")[0]:
            for _field in ("char1", "char2", "char3"):
                _slot = getattr(session.scene_player.team, _field)
                if _slot.char_id == character_id:
                    _slot.gather_weapon = weapon_id
                    break

            sy = ServerSceneSyncDataNotice()
            sy.status = StatusCode.StatusCode_OK

            data = sy.data.add()
            data.player_id = session.player_id
            tmp = data.server_data.add()
            tmp.action_type = (
                SceneActionType.SceneActionType_UPDATE_EQUIP
            )  # 使用装备更新枚举
            tmp.player.CopyFrom(session.scene_player)

            up_scene_action(session.scene_id, session.channel_id, sy)

        rsp = CharacterGatherWeaponUpdateRsp()
        rsp.status = StatusCode.StatusCode_OK

        session.send(
            MsgId.CharacterGatherWeaponUpdateRsp, rsp, packet_id
        )  # 1955 1956 采集武器更新
