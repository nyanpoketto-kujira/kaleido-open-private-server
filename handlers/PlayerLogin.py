import logging
import threading
import time

from network.packet_handler import PacketHandler, packet_handler
from network.msg_id import MsgId
from config import Config

from proto.net_pb2 import (
    PlayerLoginReq,
    PlayerLoginRsp,
    StatusCode,
    ChatUnLockExpressionNotice,
    UploadFGBytesNotice,
    EBagItemTag,
    ItemDetail,
)
import utils.db as db
import server.scene_data as scene_data
from utils import action_mgr
from utils import achieve_track
from utils.activity_state import template_id
from utils.res_loader import res
from handlers.PlaceCampFire import sync_campfires_to

logger = logging.getLogger(__name__)


def _emote_ids_owned(player_id):
    """Kumpulkan id chat emote yang dimiliki pemain (untuk replay notice 1940 saat login).

    Emote = item tag-40 (EBagItemTag_Expression) DAN terdaftar di Chat.chat_emotion
    (predikat yang sama dengan _maybe_send_emote_unlock di handler klaim achievement).

    Sumber:
    1. Item di tas (seperti sebelumnya).
    2. UNION klaim achievement yang tercatat persisten di claimed_rewards
       (db.get_claimed, pasangan baca dari db.try_claim yang dipakai handler
       klaim; namanya disebut di docstring GetOneAchieveAward /
       GetAchieveGroupAward: "db.get_claimed 可取已领列表"):
       - 'chr_achieve', kunci "{character_id}:{reward_index}" ->
         Character.character_achieve_reward.achieve_reward_info
         (num == reward_index).reward_item_i_d. Menutup kasus item 611011
         yang sudah terpakai / hilang dari tas sebelum guard tag-40 dibuat
         (klaim 29 Nov tercatat, itemnya tidak) — replay login kembali
         mengirim 1940 berisi 611011 tanpa kirim ulang item.
       - 'bp_level_reward', kunci "{bp_id}:{level}:{is_free}" ->
         BattlePass.battle_pass_level_ups[level].battle_pass_reward
         [0 = free / 1 = paid].item_i_d.
       Sistem achieve_one / achieve_group sengaja TIDAK di-union: hadiahnya
       lewat Reward.reward_pool via resolve_reward (filter level, pool bisa
       non-deterministik) sehingga replay belum tentu menghasilkan item yang
       dulu benar-benar diterima — butuh verifikasi determinisme dulu.
    Tiap sumber best-effort: gagal di satu sumber tidak menggagalkan sumber
    lain maupun login.
    """
    try:
        emotion_ids = {
            e.get("i_d")
            for e in res.get("Chat", {}).get("chat_emotion", {}).get("datas", [])
            if isinstance(e, dict)
        }
        emote_ids = {
            e.get("i_d")
            for e in res.get("Item", {}).get("item", {}).get("datas", [])
            if isinstance(e, dict)
            and e.get("new_bag_item_tag") == EBagItemTag.EBagItemTag_Expression
        }
        emote_ids &= emotion_ids
    except Exception:
        logger.exception("EmoteReplay player=%s failed to load emote data", player_id)
        return set()
    owned = set()
    for blob in db.get_item_detail(player_id) or ():
        if not isinstance(blob, (bytes, bytearray)):
            continue
        try:
            item = ItemDetail()
            item.ParseFromString(blob)
        except Exception:
            continue  # blob rusak: lewati, jangan gagalkan login
        iid = item.main_item.item_id
        if iid in emote_ids:
            owned.add(iid)
    # UNION klaim persisten (item tas boleh sudah hilang / terpakai).
    try:
        claimed = _emote_ids_from_claims(player_id, emote_ids)
    except Exception:
        logger.exception(
            "EmoteReplay player=%s failed to collect claimed emotes", player_id
        )
        claimed = set()
    if claimed - owned:
        logger.info(
            "EmoteReplay player=%s claimed-only ids=%s",
            player_id,
            sorted(claimed - owned),
        )
    owned |= claimed
    return owned


def _claim_keys(player_id, system):
    """Ambil daftar kunci klaim persisten untuk satu sistem (best-effort).

    db.get_claimed(player_id, system) — pasangan baca dari
    db.try_claim(player_id, system, key) yang dipakai handler klaim.
    Kunci dinormalisasi ke str; entri tuple/list diambil elemen pertamanya;
    entri lain yang tak dikenali dilewati.
    """
    try:
        claimed = db.get_claimed(player_id, system)
    except Exception:
        logger.exception(
            "EmoteReplay player=%s get_claimed system=%s failed", player_id, system
        )
        return []
    keys = []
    for entry in claimed or ():
        if isinstance(entry, (list, tuple)):
            entry = entry[0] if entry else None
        if isinstance(entry, (str, int)):
            keys.append(str(entry))
    return keys


def _emote_ids_from_chr_achieve(player_id, emote_ids):
    """Emote dari klaim Character Achievement (system 'chr_achieve').

    Kunci "{character_id}:{reward_index}" -> Character.
    character_achieve_reward (entry i_d == character_id,
    achieve_reward_info num == reward_index) -> reward_item_i_d.
    Pola lookup sama dengan handler GetCharacterAchievementAward.
    """
    owned = set()
    reward_by_key = {}
    try:
        datas = (
            res.get("Character", {})
            .get("character_achieve_reward", {})
            .get("datas", ())
        )
        for entry in datas or ():
            if not isinstance(entry, dict):
                continue
            cid = entry.get("i_d")
            for info in entry.get("achieve_reward_info", ()) or ():
                if not isinstance(info, dict):
                    continue
                num = info.get("num")
                rid = info.get("reward_item_i_d")
                if cid is not None and num is not None and rid:
                    reward_by_key[f"{cid}:{num}"] = rid
    except Exception:
        logger.exception(
            "EmoteReplay player=%s failed to load chr_achieve config", player_id
        )
        return owned
    for key in _claim_keys(player_id, "chr_achieve"):
        rid = reward_by_key.get(key)
        if rid in emote_ids:
            owned.add(rid)
    return owned


def _find_battle_pass(bp_id):
    """BattlePass.battle_pass按 i_d 查找; salinan _find_battle_pass dari
    handler GetActivityBattlePassLevelReward (termasuk pemetaan activity id
    via template_id)."""
    datas = res.get("BattlePass", {}).get("battle_pass", {}).get("datas")
    if datas is None:
        return None
    for e in datas:
        if e.get("i_d") == template_id(bp_id):
            return e
    for a in res.get("Activity", {}).get("activity", {}).get("datas", ()) or ():
        if a.get("i_d") == bp_id and a.get("activity_i_d"):
            for e in datas:
                if e.get("i_d") == a["activity_i_d"]:
                    return e
    return None


def _emote_ids_from_bp_level(player_id, emote_ids):
    """Emote dari klaim hadiah level Battle Pass (system 'bp_level_reward').

    Kunci "{bp_id}:{level}:{is_free}" -> BattlePass.battle_pass.
    battle_pass_level_ups[level].battle_pass_reward[0 = free / 1 = paid].
    item_i_d. Pola kunci sama dengan handler GetActivityBattlePassLevelReward
    (try_claim f"{bp_id}:{level}:{is_free}", is_free format bool Python).
    """
    owned = set()
    for key in _claim_keys(player_id, "bp_level_reward"):
        try:
            parts = key.split(":")
            if len(parts) != 3:
                continue
            bp_id, level = int(parts[0]), int(parts[1])
            idx = 0 if parts[2] == "True" else 1
        except (ValueError, AttributeError):
            continue
        try:
            bp = _find_battle_pass(bp_id)
            level_up = None
            if bp:
                for l in bp.get("battle_pass_level_ups", ()) or ():
                    if isinstance(l, dict) and l.get("level") == level:
                        level_up = l
                        break
            if not level_up:
                continue
            reward_cfgs = level_up.get("battle_pass_reward", ()) or ()
            if idx >= len(reward_cfgs):
                continue
            cfg = reward_cfgs[idx]
            rid = cfg.get("item_i_d") if isinstance(cfg, dict) else None
        except Exception:
            logger.exception(
                "EmoteReplay player=%s failed to resolve bp key=%s", player_id, key
            )
            continue
        if rid in emote_ids:
            owned.add(rid)
    return owned


def _emote_ids_from_claims(player_id, emote_ids):
    """UNION emote dari semua catatan klaim persisten (di luar tas).

    Tiap sistem dibungkus sendiri: gagal di satu sistem tidak menggagalkan
    sistem lain.
    """
    owned = set()
    for fn in (_emote_ids_from_chr_achieve, _emote_ids_from_bp_level):
        try:
            owned |= fn(player_id, emote_ids)
        except Exception:
            logger.exception(
                "EmoteReplay player=%s claim source %s failed",
                player_id,
                fn.__name__,
            )
    return owned


def _sync_emotes_on_login(session):
    """Replay saat login: kirim ChatUnLockExpressionNotice (1940) berisi SEMUA emote yang sudah dimiliki pemain.

    Menutup celah klaim SEBELUM kode notice live (mis. item 611011, diklaim 29 Nov 16:54:45):
    itemnya ada di tas tapi klien tidak pernah menerima notice, jadi emote tetap bergembok
    walau sudah diklaim. Pola yang sama dengan action_mgr.sync_on_login (2010).
    Best-effort: tidak pernah menggagalkan login.
    """
    try:
        owned = _emote_ids_owned(session.player_id)
    except Exception:
        logger.exception(
            "EmoteReplay player=%s failed to collect owned emotes", session.player_id
        )
        return
    if not owned:
        return
    notice = ChatUnLockExpressionNotice()
    notice.status = StatusCode.StatusCode_OK
    notice.expression_id.extend(sorted(owned))
    session.send(MsgId.ChatUnLockExpressionNotice, notice, 0)
    logger.info(
        "EmoteReplay player=%s count=%s ids=%s",
        session.player_id,
        len(owned),
        sorted(owned),
    )


def _fg_log(msg):
    """Log diagnostik FairGuard ke file (console pipe-pane ter-buffer)."""
    try:
        with open("/home/nyanpo/fgbytes.log", "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _send_fg_notice(session):
    notice = UploadFGBytesNotice()
    notice.status = StatusCode.StatusCode_OK
    session.send(MsgId.UploadFGBytesNotice, notice, 0)


def _fg_notice_loop(session):
    """Kirim UploadFGBytesNotice tiap 10 dtk selama sesi hidup.

    FairGuard menantang berkala; tiap Notice memicu upload FGBytes
    (Req 2521) yang dibalas handler dengan Rsp 2522 status OK.
    Berhenti saat sesi mati/retired (takeover/logout).
    """
    while session.running and not getattr(session, "retired", False):
        time.sleep(10)
        if not session.running or getattr(session, "retired", False):
            break
        try:
            _send_fg_notice(session)
            _fg_log(f"FGBytesNotice periodic player={session.player_id}")
        except Exception:
            break


@packet_handler(MsgId.PlayerLoginReq)
class Handler(PacketHandler):
    def handle(self, session, data: bytes, packet_id: int):
        _fg_log(f"PlayerLogin entry player={session.player_id}")
        req = PlayerLoginReq()
        req.ParseFromString(data)

        rsp = PlayerLoginRsp()

        player_id = session.player_id
        # Fase 2 P1: sesi retired (kalah takeover) tidak boleh memproses
        # login lagi — menutup jalur "login telat dari klien lama
        # men-kick sesi baru".
        if getattr(session, "retired", False):
            return
        if req.is_reconnect == True:
            rsp.status = StatusCode.StatusCode_FAIL
            session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
            return

        # Fase 2 P1 — session takeover: kick sesi lama dengan player_id
        # yang sama SEBELUM sesi baru dihitung sebagai online.
        # VerifyLoginToken hanya men-kick bila logged_in; sesi yang sudah
        # verify tapi belum login + race dua login bersamaan lolos dari
        # sana. Sweep ini berdasarkan player_id saja (tanpa syarat
        # logged_in) dan, ala OpenField scene.go Join, membuang SEMUA
        # objek sesi lain dengan player_id sama dari registry — jadi
        # relog cepat tanpa logout bersih tidak meninggalkan duplikat
        # untuk SceneDataNotice. Import di sini (bukan top-level) agar
        # handler tidak bergantung pada urutan import modul sesi.
        from network.game_session import takeover_previous_sessions

        # Return < 0: sesi ini sudah kalah dari login bersamaan lain
        # (dicek atomik di dalam lock bersama sweep) — batalkan login.
        if (
            takeover_previous_sessions(
                session, scene_data._session_list, scene_data.lock_session
            )
            < 0
        ):
            return

        # 软上限：在重活（成就同步/资料查询/场景初始化）之前拒绝超额登录。
        # MAX_ONLINE_PLAYERS=0 时完全跳过，行为与改动前一致。
        if Config.MAX_ONLINE_PLAYERS > 0:
            with scene_data.lock_session:
                online = sum(
                    1
                    for s in scene_data._session_list
                    if s.logged_in and s.running
                )
            if online >= Config.MAX_ONLINE_PLAYERS:
                rsp.status = StatusCode.StatusCode_FAIL
                session.send(MsgId.PlayerLoginRsp, rsp, packet_id)
                return

        rsp.status = StatusCode.StatusCode_OK
        rsp.server_time_ms = int(time.time() * 1000)

        # Fase 5: 只取 PlayerLoginRsp 需要的小快照。
        # Fase 2 P1: bila login bersamaan lain men-kick sesi ini setelah
        # sweep di atas (yang terakhir menang), berhenti sebelum kerja DB
        # yang berat — kirim ke sesi mati toh dibuang send().
        if not session.running or getattr(session, "retired", False):
            return

        bundle = db.get_login_rsp_bundle(player_id)

        # 成就: 每日登录82(每自然日一次) + 队长等级36族同步
        # , 合并为一个动作帧
        with achieve_track.batch(session, notify=False):
            achieve_track.daily_login(session)
            achieve_track.captain_level(session, bundle["level"])
        (
            rsp.region_name,
            rsp.register_time,
            rsp.server_time_zone,
            rsp.player_name,
            rsp.client_log_server_token,
        ) = bundle["rsp_info"]
        rsp.analysis_account_id = db.get_analysis_account_id(player_id)
        # rsp.server_time_zone # int(datetime.now(timezone.utc).astimezone().utcoffset().total_seconds())。。
        if not Config.SKIP_QUESTS and (
            not rsp.player_name or bundle["tutorial_pending"]
        ):
            session.scene_id = 100  # 新玩家
        else:
            session.scene_id = scene_data.get_scene_id(player_id)
        session.channel_id = scene_data.get_channel_id(player_id)
        rsp.scene_id = session.scene_id
        rsp.channel_id = session.channel_id
        # 诊断日志：记录登录时场景（确认是否过期 9999）。
        logger.info(
            "PlayerLogin scene player=%s scene_id=%s channel_id=%s",
            player_id,
            session.scene_id,
            session.channel_id,
        )
        session.send(MsgId.PlayerLoginRsp, rsp, packet_id)  # 1003,1004
        _fg_log(f"PlayerLoginRsp sent player={player_id}")
        # 离线期间授予的动作在登录后补发解锁状态
        action_mgr.sync_on_login(session)
        # Replay emote: emote yang diklaim sebelum kode notice live tidak pernah
        # menerima notice 1940 — kirim ulang daftar lengkap saat login.
        _sync_emotes_on_login(session)
        # Sync campfire di scene+channel login (lihat sync_campfires_to).
        sync_campfires_to(session)
        # FairGuard: kirim pemicu upload FGBytes (2520) + ulangi berkala.
        # Klien menunggu Notice untuk mengunggah data FairGuard (Req 2521
        # -> Rsp 2522 OK). Tanpa Notice pertama, watchdog membunuh proses
        # ~9 dtk setelah SetUserInfo (Tab 12 Des 13:17); dengan satu
        # Notice saja, klien selamat ~26 dtk lalu exit (Waydroid 13:45)
        # -> tantangan FairGuard berkala, perlu Notice periodik.
        try:
            _send_fg_notice(session)
            _fg_log(f"FGBytesNotice first player={player_id}")
            threading.Thread(
                target=_fg_notice_loop, args=(session,), daemon=True
            ).start()
        except Exception:
            import traceback
            _fg_log("FGBytesNotice FAILED " + traceback.format_exc())
            logger.exception("FGBytesNotice send failed player=%s", player_id)
