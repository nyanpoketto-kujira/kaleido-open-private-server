from config import Config
from network.msg_id import MsgId
import logging
import time

from proto.net_pb2 import (
    FireworksStartNotice,
    StatusCode,
    PackNotice,
    FireworksStartNotice,
    ServerSceneSyncDataNotice,
    SceneActionType,
    PlayerOfflineRsp,
    DungeonEnterRsp,
    ChangeSceneChannelRsp,
    SceneDataNotice,
    PlayerOfflineReason,
    EBagItemTag,
    MailBriefData,
    MailContentType,
    MailState,
    ReceiveMailNotice,
)

from utils.res_loader import res
from server.scene_data import get_session
import server.scene_data as scene_data
import server.notice_sync as notice_sync
import utils.db as db
from utils import action_mgr
from utils.pb_create import make_item
from utils.pb_create import make_SceneDataNotice
from network.remote_link import get_connected_servers

logger = logging.getLogger(__name__)


def cmd_exec(cmd: str):
    cmds = cmd.split(" ")
    cmds[:] = [s for s in cmds if s != ""]
    match cmds[0]:
        case "give":  # give player_id/all item_id [num]
            give(cmds)
        case "unlock":  # unlock player_id/all action action_id/all [valid_seconds]
            unlock(cmds)
        case "mail":  # mail player_id title | content | item_id[:num] [...]
            mail(cmds)
        case "firework":
            firework(cmds)  # firework id [dur_time] [start_time]
        case "time":
            # 时间设置为0无效
            set_time(cmds)  # time 1-86400
        case "tp":  # 常规地图
            changeScenechannel(cmds)  # tp player_id/all scene_id [channel_id]
        case "tpd":  # 秘境
            DungeonEnter(cmds)  # tpd player_id/all dungeon_id
        case "kick":
            kick(cmds)  # kick player_id/all
        case "link":
            link(cmds)
        case "players":
            players(cmds)
        case "save":
            db.save()
        case _:
            logger.warning("Unknow command.")


def link(cmds):
    logger.info(str(get_connected_servers()))


def players(cmds):
    for player in get_session():
        logger.info(f"{player.player_name}({player.player_id})")


def give(cmds: list):
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("give player_id/all item_id/all [num]")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return
    for session in target_session:
        chrs = []
        for i in res["Character"]["character"]["datas"]:
            chrs.append(i["i_d"])
        if cmds[2] == "all":
            items = make_item(0, 0, session.player_id, None, True)
            for tmp in items:
                if tmp.main_item.item_id in chrs:
                    db.add_character(
                        session.player_id,
                        tmp.main_item.item_id,
                        tmp.main_item.character,
                    )
                else:
                    if tmp.main_item.item_tag not in [
                        EBagItemTag.EBagItemTag_Weapon,
                        EBagItemTag.EBagItemTag_Armor,
                        EBagItemTag.EBagItemTag_Poster,
                        EBagItemTag.EBagItemTag_Pet,
                    ]:
                        item_b = db.get_item_detail(
                            session.player_id, tmp.main_item.item_id
                        )
                        if item_b:
                            tmp.ParseFromString(item_b)
                        if tmp.main_item.item_tag != EBagItemTag.EBagItemTag_Fashion:
                            tmp.main_item.base_item.num += (
                                1 if len(cmds) < 4 else cmds[3]
                            )
                        db.set_item_detail(
                            session.player_id,
                            tmp.SerializeToString(),
                            tmp.main_item.item_id,
                        )
                    else:
                        match tmp.main_item.item_tag:
                            case EBagItemTag.EBagItemTag_Weapon:
                                instance_id = tmp.main_item.weapon.instance_id
                            case EBagItemTag.EBagItemTag_Armor:
                                instance_id = tmp.main_item.armor.instance_id
                            case EBagItemTag.EBagItemTag_Poster:
                                instance_id = tmp.main_item.poster.instance_id
                            case EBagItemTag.EBagItemTag_Pet:
                                instance_id = tmp.main_item.pet.instance_id
                        db.set_item_detail(
                            session.player_id,
                            tmp.SerializeToString(),
                            0,
                            instance_id,
                        )
            items_by_tag = {}
            for item in items:
                item_tag = item.main_item.item_tag
                if item_tag not in items_by_tag:
                    items_by_tag[item_tag] = []
                items_by_tag[item_tag].append(item)
            for item_tag, items_in_tag in items_by_tag.items():
                rsp = PackNotice()
                rsp.status = StatusCode.StatusCode_OK
                for item in items_in_tag:
                    item = rsp.items.add().CopyFrom(item)
                session.send(
                    MsgId.PackNotice, rsp, 0
                )  # 按物品类型分组发送items物品数据
        else:
            for i in res["Item"]["item"]["datas"]:
                if i["i_d"] == cmds[2]:
                    rsp = PackNotice()
                    rsp.status = StatusCode.StatusCode_OK
                    tmp = rsp.items.add()
                    make_item(i["i_d"], 0, session.player_id, tmp)
                    if i["i_d"] in chrs:
                        db.add_character(
                            session.player_id,
                            tmp.main_item.item_id,
                            tmp.main_item.character,
                        )
                    else:
                        if tmp.main_item.item_tag not in [
                            EBagItemTag.EBagItemTag_Weapon,
                            EBagItemTag.EBagItemTag_Armor,
                            EBagItemTag.EBagItemTag_Poster,
                            EBagItemTag.EBagItemTag_Pet,
                        ]:
                            item_b = db.get_item_detail(session.player_id, i["i_d"])
                            if item_b:
                                tmp.ParseFromString(item_b)
                            if tmp.main_item.WhichOneof("item") == "base_item":
                                tmp.main_item.base_item.num += (
                                    1 if len(cmds) < 4 else cmds[3]
                                )
                            db.set_item_detail(
                                session.player_id, tmp.SerializeToString(), i["i_d"]
                            )
                        else:
                            match tmp.main_item.item_tag:
                                case EBagItemTag.EBagItemTag_Weapon:
                                    instance_id = tmp.main_item.weapon.instance_id
                                case EBagItemTag.EBagItemTag_Armor:
                                    instance_id = tmp.main_item.armor.instance_id
                                case EBagItemTag.EBagItemTag_Poster:
                                    instance_id = tmp.main_item.poster.instance_id
                                case EBagItemTag.EBagItemTag_Pet:
                                    instance_id = tmp.main_item.pet.instance_id
                            db.set_item_detail(
                                session.player_id,
                                tmp.SerializeToString(),
                                0,
                                instance_id,
                            )
                    session.send(MsgId.PackNotice, rsp, 0)
                    break


def unlock(cmds: list):
    """unlock player_id/all action action_id/all [valid_seconds]"""
    usage = "unlock player_id/all action action_id/all [valid_seconds]"
    if len(cmds) < 4 or cmds[2] != "action":
        logger.warning(usage)
        return

    valid_seconds = Config.ACTION_VALID_SECONDS
    if len(cmds) > 4:
        if not cmds[4].lstrip("+-").isdigit() or int(cmds[4]) <= 0:
            logger.warning(usage)
            return
        valid_seconds = int(cmds[4])

    if cmds[1] == "all":
        player_ids = db.get_player_ids()
        if not player_ids:
            logger.warning("No matching players found.")
            return
    elif str(cmds[1]).lstrip("+-").isdigit():
        player_ids = [int(cmds[1])]
        if not db.get_players_info(player_ids[0], "player_id"):
            logger.warning("No matching players found.")
            return
    else:
        logger.warning(usage)
        return

    configured = action_mgr.all_action_ids()
    if cmds[3] == "all":
        action_ids = list(configured)
    elif str(cmds[3]).lstrip("+-").isdigit():
        action_ids = [int(cmds[3])]
        if configured and action_ids[0] not in configured:
            logger.warning("action_id %s not found in Action.json.", action_ids[0])
            return
    else:
        logger.warning(usage)
        return
    if not action_ids:
        logger.warning("No action ids found in Action.json.")
        return

    expire_ms = int((time.time() + valid_seconds) * 1000)
    notified = 0
    for player_id in player_ids:
        unlocked = action_mgr.unlock(player_id, action_ids, expire_ms)
        notified += action_mgr.send_notice(player_id, unlocked)
    logger.info(
        "unlock: players=%s actions=%s expire_ms=%s online_notified=%s",
        len(player_ids),
        len(action_ids),
        expire_ms,
        notified,
    )


def firework(cmds):
    if not 2 <= len(cmds) <= 4:
        logger.warning("firework id [dur_time] [start_time]")
        return
    cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    rsp = FireworksStartNotice()
    rsp.status = StatusCode.StatusCode_OK

    fireworks_info = rsp.fireworks_info
    fireworks_info.fireworks_id = cmds[1]
    fireworks_info.fireworks_duration_time = 900
    fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 3:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = int(time.time())
    if len(cmds) == 4:
        fireworks_info.fireworks_duration_time = cmds[2]
        fireworks_info.fireworks_start_time = cmds[3]
    for session in get_session():
        session.send(MsgId.FireworksStartNotice, rsp, 0)


def set_time(cmds):
    if not len(cmds) == 2:
        logger.warning("time 1-86400")
        return
    seconds = int(cmds[1])
    if not 1 <= seconds <= 86400:
        logger.warning("time 1-86400")
        return
    notice_sync.set_time_of_day(seconds)
    logger.info("Game time set to %s seconds", seconds)


def changeScenechannel(cmds):
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("tp player_id/all scene_id [channel_id]")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return

    rsp = ChangeSceneChannelRsp()
    rsp.status = StatusCode.StatusCode_OK
    rsp.scene_id = cmds[2]
    if len(cmds) > 3:
        rsp.channel_label = cmds[3]
    else:
        rsp.channel_label = 0

    for session in target_session:
        session.send(MsgId.ChangeSceneChannelRsp, rsp, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_LEAVE
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)

        rsp = SceneDataNotice()
        rsp.CopyFrom(make_SceneDataNotice(session))
        session.send(MsgId.SceneDataNotice, rsp, 0)

        notice = ServerSceneSyncDataNotice()
        notice.status = StatusCode.StatusCode_OK
        d = notice.data.add()
        d.player_id = session.player_id
        sd = d.server_data.add()
        sd.action_type = SceneActionType.SceneActionType_ENTER
        sd.player.CopyFrom(session.scene_player)
        scene_data.up_scene_action(session.scene_id, session.channel_id, notice)


def DungeonEnter(cmds):
    match = False
    target_session = []
    if len(cmds) < 3:
        logger.warning("tpd player_id/all dungeon_id")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return

    for session in target_session:
        rsp = DungeonEnterRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.team.CopyFrom(session.scene_player.team)
        rsp.dungeon_data.dungeon_id = cmds[2]
        rsp.dungeon_data.enter_times = 1
        rsp.dungeon_data.char1 = session.scene_player.team.char1.char_id
        rsp.dungeon_data.char2 = session.scene_player.team.char2.char_id
        rsp.dungeon_data.char3 = session.scene_player.team.char3.char_id
        rsp.dungeon_data.last_enter_time = int(time.time())
        session.send(MsgId.DungeonEnterRsp, rsp, 0)


def kick(cmds: list):
    match = False
    target_session = []
    if len(cmds) < 2:
        logger.warning("kick player_id/all")
        return
    else:
        cmds = list(map(lambda x: int(x) if x.lstrip("+-").isdigit() else x, cmds))
    for session in get_session():
        if cmds[1] == "all":
            target_session.append(session)
            match = True
        else:
            if session.player_id == cmds[1]:
                target_session.append(session)
                match = True
                break
    if not match:
        logger.warning("No matching players found.")
        return
    for session in target_session:
        rsp = PlayerOfflineRsp()
        rsp.status = StatusCode.StatusCode_OK
        rsp.reason = PlayerOfflineReason.PlayerOfflineReason_KICK
        session.send(MsgId.PlayerOfflineRsp, rsp, 0)
        # session.close() # 不能主动断开连接,不然客户端会先提示重连

# In-game mail sent from the console (GM). Fixed envelope values follow the
# welcome mail (model 0 + free TEXT): sender "Kaleido", 30 days to claim.
MAIL_SENDER = "Kaleido"
MAIL_MODEL_ID = 0
MAIL_OVERDUE_DAYS = 30


def _log_mail(player_id, mail_id, title, attachments, online_notified):
    logger.info(
        "mail player=%s mail_id=%s title=%s attachments=%s online_notified=%s",
        player_id,
        mail_id,
        title,
        attachments,
        online_notified,
    )


def mail(cmds: list):
    """mail player_id title | content | item_id[:num] [item_id[:num] ...]

    Send an in-game mail with a free-TEXT (Indonesian) title/content and item
    attachments. Follows the unlock pattern: the target is resolved from the
    DB (db.get_players_info), so the player does NOT need to be online; when
    online, a ReceiveMailNotice is pushed so the inbox badge appears at once.
    The mail row is written via db.set_mail under db.lock_db, with
    mail_id = MAX(mail_id)+1 — the same locked scheme as
    utils.mail_rewards.send_mail. Attachments are built with make_item (the
    central path) and granted on claim by OpreateMails CLAIM/CLAIM_ALL.
    "|" separates title/content/attachments and cannot appear inside them;
    an attachment without ":num" defaults to 1. "all" is intentionally NOT
    supported: one explicit player_id per mail.
    """
    usage = "mail player_id title | content | item_id[:num] [item_id[:num] ...]"
    if len(cmds) < 2 or not str(cmds[1]).lstrip("+-").isdigit():
        logger.warning(usage)
        return
    player_id = int(cmds[1])
    parts = [p.strip() for p in " ".join(cmds[2:]).split("|")]
    if len(parts) != 3 or not parts[0] or not parts[1] or not parts[2]:
        logger.warning(usage)
        return
    title, content, attach_s = parts

    if not db.get_players_info(player_id, "player_id"):
        logger.warning("No matching players found.")
        return

    # Parse + validate ALL attachments before writing anything.
    attachments = []
    for token in attach_s.split():
        if ":" in token:
            item_s, num_s = token.split(":", 1)
        else:
            item_s, num_s = token, "1"
        if (
            not item_s.lstrip("+-").isdigit()
            or not num_s.lstrip("+-").isdigit()
            or int(num_s) < 1
        ):
            logger.warning("mail: bad attachment %r (%s)", token, usage)
            return
        item_id = int(item_s)
        num = int(num_s)
        if not any(
            isinstance(e, dict) and e.get("i_d") == item_id
            for e in res["Item"]["item"]["datas"]
        ):
            logger.warning("mail: item_id %s not found in Item.json.", item_id)
            return
        attachments.append((item_id, num))
    if not attachments:
        logger.warning(usage)
        return

    items = [make_item(item_id, num, player_id) for item_id, num in attachments]
    with db.lock_db:
        row = db.db.execute(
            "SELECT MAX(mail_id) FROM mail WHERE player_id=?", (player_id,)
        ).fetchone()
        mail_id = (row[0] or 0) + 1
        mail_msg = MailBriefData(
            mail_id=mail_id,
            model_id=MAIL_MODEL_ID,
            sender=MAIL_SENDER,
            send_time=int(time.time()),
            content_type=MailContentType.MailContentType_TEXT,
            title=title,
            content=content,
            overdue_day=MAIL_OVERDUE_DAYS,
            mail_state=MailState.MailState_UNREAD,
        )
        for item in items:
            mail_msg.reward.add().CopyFrom(item)
        db.set_mail(player_id, mail_id, mail_msg.SerializeToString())

    online_notified = 0
    for session in get_session():
        if session.player_id == player_id:
            notice = ReceiveMailNotice(status=StatusCode.StatusCode_OK)
            notice.mail.CopyFrom(mail_msg)
            session.send(MsgId.ReceiveMailNotice, notice, 0)
            online_notified = 1
            break
    _log_mail(player_id, mail_id, title, attachments, online_notified)
