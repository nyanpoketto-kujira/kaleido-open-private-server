import logging

from utils import achieve_track as _at

from handlers.GardenPlaceCharacter import replay_placements
from handlers.PlaceCampFire import sync_campfires_to

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import (
    ChangeSceneChannelReq,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    ServerSceneSyncDataNotice,
    StatusCode,
    PackNotice,
    SceneActionType,
    ChatMsgRecordInitNotice,
    FurnitureDetailsInfo,
    SceneGardenFurnitureRemoveNotice,
)

import server.scene_data as scene_data
import utils.db as db
from utils.res_loader import res
from utils import refresh
from utils import mail_rewards
from utils.pb_create import make_SceneDataNotice
from utils import achieve_track

logger = logging.getLogger(__name__)


@packet_handler(MsgId.ChangeSceneChannelReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        req = ChangeSceneChannelReq()
        req.ParseFromString(data)

        # 场景须在 Scene.scene 配置内(含花园 9999)
        _scenes = {
            sc["i_d"]
            for sc in res.get("Scene", {}).get("scene", {}).get("datas", [])
            if isinstance(sc, dict)
        }
        # 传送到好友: 先找目标会话; 若 scene 为空(0)/未知, 用目标当前场景补齐
        # (全局客户端发 scene_id=0 + target_player_label, 见 Teleport 线程)
        target_sid = None
        if req.target_player_label:
            for other in scene_data.get_session():
                if other.player_id == req.target_player_label:
                    target_sid = other
                    break
            if target_sid is not None and _scenes and (
                req.scene_id == 0 or req.scene_id not in _scenes
            ):
                req.scene_id = target_sid.scene_id

        if _scenes and req.scene_id not in _scenes:
            logger.info(
                "ChangeSceneChannel CFG player=%s scene_id=%s channel_label=%s target_player_label=%s",
                session.player_id,
                req.scene_id,
                req.channel_label,
                req.target_player_label,
            )
            rsp = ChangeSceneChannelRsp()
            rsp.status = StatusCode.StatusCode_CFG_NOT_FOUND
            session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
            return

        # 定向加入他人频道: 目标不可达时回 BAD_REQ + 场景/频道回显,
        # 且不得产生离开广播 (lookup 已在上方完成)
        if req.target_player_label and target_sid is None:
            rsp = ChangeSceneChannelRsp()
            rsp.status = StatusCode.StatusCode_BAD_REQ
            rsp.scene_id = req.scene_id
            rsp.channel_id = req.channel_label or session.channel_id
            rsp.channel_label = req.channel_label
            session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)
            return

        # 花园换频道清理(Decoration + Channel Bug): 客户端收到新频道
        # SceneDataNotice 的 garden_furniture_info_map 后疑似合并而非整体
        # 替换, 旧频道家具会残留显示。离开旧频道前, 按旧 (scene, channel)
        # 的全部家具逐个发 SceneGardenFurnitureRemoveNotice(1698, 已有协议,
        # TakeOutFurniture 已证明客户端处理该通知) 仅给切换玩家本人,
        # 不广播、不删库。
        _old_scene = session.scene_id
        _old_channel = session.channel_id
        _new_channel = (
            target_sid.channel_id
            if target_sid is not None
            else req.channel_label or session.player_id
        )
        # Pindah ke (scene, channel) yang sama = no-op: jangan siarkan LEAVE
        # + ENTER (klien bisa salah urus entity saat menerima keduanya untuk
        # pemain yang sebenarnya tidak pernah pergi — pemicu hantu/duplikat,
        # terlihat di log 4 Des 21:38:45 Kuroka & 21:21:25 pitonpyon).
        # Refresh diri sendiri (Rsp + SceneDataNotice + campfire + placement)
        # tetap jalan seperti biasa.
        _same_place = req.scene_id == _old_scene and _new_channel == _old_channel
        if _old_scene == 9999 and (
            req.scene_id != _old_scene or _new_channel != _old_channel
        ):
            _cleared_ids = []
            for _row in db.get_furniture(_old_scene, _old_channel):
                _rm = SceneGardenFurnitureRemoveNotice()
                _rm.status = StatusCode.StatusCode_OK
                _rm.furniture_id = _row[3]
                try:
                    _det = FurnitureDetailsInfo()
                    _det.ParseFromString(_row[4])
                    _rm.item_id = _det.furniture_item_id
                except Exception:
                    _rm.item_id = 0
                session.send(MsgId.SceneGardenFurnitureRemoveNotice, _rm, 0)
                _cleared_ids.append(_row[3])
            logger.info(
                "GardenClearOnSwitch player=%s scene=%s channel=%s->%s cleared=%s furniture_ids=%s",
                session.player_id,
                _old_scene,
                _old_channel,
                _new_channel,
                len(_cleared_ids),
                _cleared_ids,
            )

        # 向其他玩家广播离开事件 (bukan saat pindah ke tempat yang sama)
        if not _same_place:
            notice = ServerSceneSyncDataNotice()
            notice.status = StatusCode.StatusCode_OK
            d = notice.data.add()
            d.player_id = session.player_id
            sd = d.server_data.add()
            sd.action_type = SceneActionType.SceneActionType_LEAVE
            scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
        # Despawn pemain channel lama di klien si pengalih (cross-channel
        # ghost): server TIDAK PERNAH mengirim LEAVE pemain lama ke
        # pengalihnya sendiri -- pengalih hanya menerima SceneDataNotice
        # baru, dan klien ini MERGE (bukan replace) daftar entity (terbukti
        # di kasus furniture garden: SceneDataNotice channel baru tidak
        # menghapus furniture channel lama). Akibatnya pemain channel lama
        # tetap terlihat setelah pindah channel -- 4 Des 21:50 nyanpo di
        # channel 100 masih melihat KurokaYuzu (channel 1). Kirim LEAVE
        # eksplisit untuk tiap pemain lain di (scene, channel) lama
        # LANGSUNG ke pengalih (bukan via up_scene_action: loop mengirim
        # berdasarkan channel SAAT INI, saat itu pengalih sudah pindah).
        # Pola sama dengan SceneGardenFurnitureRemoveNotice di atas.
        # Bukan saat pindah ke tempat yang sama.
        if not _same_place:
            _old_players = [
                p.player_id
                for p in scene_data.get_scene_player(_old_scene, _old_channel)
                if p.player_id and p.player_id != session.player_id
            ]
            if _old_players:
                _leave = ServerSceneSyncDataNotice()
                _leave.status = StatusCode.StatusCode_OK
                for _pid in _old_players:
                    _d = _leave.data.add()
                    _d.player_id = _pid
                    _sd = _d.server_data.add()
                    _sd.action_type = SceneActionType.SceneActionType_LEAVE
                session.send(MsgId.ServerSceneSyncDataNotice, _leave, 0)
            logger.info(
                "SceneLeaveOnSwitch player=%s scene=%s channel=%s->%s cleared_players=%s",
                session.player_id,
                _old_scene,
                _old_channel,
                _new_channel,
                _old_players,
            )

        if req.scene_id == 9999:
            mail_rewards.settle_temp_pack(session)
        if req.scene_id != session.scene_id:
            mail_rewards.recover_drops(session)
        if (
            session.scene_id == Config.TUTORIAL_SCENE_ID
            and req.scene_id != session.scene_id
        ):
            db.del_kv(session.player_id, "profile", "tutorial_pending")
        session.scene_id = req.scene_id
        if target_sid is not None:
            session.channel_id = target_sid.channel_id
        else:
            session.channel_id = req.channel_label or session.player_id
        # 诊断日志：记录场景切换（确认客户端是否发送切场景请求）。
        logger.info(
            "ChangeSceneChannel player=%s scene=%s->%s channel=%s->%s",
            session.player_id,
            _old_scene,
            session.scene_id,
            _old_channel,
            session.channel_id,
        )
        if session.scene_id == 9999:
            logger.info(
                "ChangeSceneChannel garden enter player=%s channel=%s furniture_rows=%s",
                session.player_id,
                session.channel_id,
                len(db.get_furniture(session.scene_id, session.channel_id)),
            )

        # 主线任务条件: 进入指定空间

        _at.report(session, "scene_enter", match=req.scene_id)

        rsp = ChangeSceneChannelRsp()
        rsp.status = StatusCode.StatusCode_OK

        rsp.scene_id = req.scene_id
        rsp.channel_id = session.channel_id

        # 成就: 切换频道
        achieve_track.report(session, "channel_switch")
        session.send(MsgId.ChangeSceneChannelRsp, rsp, packet_id)

        # 更新场景
        rsp = SceneDataNotice()
        rsp.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp, 0)

        # Sync campfire: pemain yang masuk scene belakangan tetap melihat
        # api yang sudah dipasang (sebelumnya hanya disiarkan saat pasang).
        sync_campfires_to(session)

        for i in db.get_chat_history(session.player_id):
            if not i["msg"]:
                continue
            rsp2 = ChatMsgRecordInitNotice()
            rsp2.status = StatusCode.StatusCode_OK
            rsp2.type = i["type"]
            for m in i["msg"]:
                t1 = rsp2.msg.add()
                for k, v in m.items():
                    setattr(t1, k, v)
            session.send(MsgId.ChatMsgRecordInitNotice, rsp2, packet_id)

        # 回花园时将临时背包物品更新到仓库
        if req.scene_id == 9999:
            # 重放花园已放置角色(客户端恢复椅子角色显示)

            replay_placements(session)

        # 广播加入消息 (bukan saat pindah ke tempat yang sama)
        if not _same_place:
            notice = ServerSceneSyncDataNotice()
            notice.status = StatusCode.StatusCode_OK
            d = notice.data.add()
            d.player_id = session.player_id
            sd = d.server_data.add()
            sd.action_type = SceneActionType.SceneActionType_ENTER
            sd.player.CopyFrom(session.scene_player)
            scene_data.up_scene_action(session.scene_id, session.channel_id, notice)
