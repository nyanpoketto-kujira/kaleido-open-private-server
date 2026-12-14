#!/usr/bin/env python3
"""Import akun pemain of-ps dari backup ke SALINAN player.db.

Pola yang diadopsi: miaomiao-launcher
``src/runtime/backup-tool/import_to_ofps.py`` (tulis users + players ke
player.db, tolak UID/username duplikat, server harus STOP bila IN_MEMORY)
dan ``src/runtime/capture_import.py`` (snapshot DB dulu, preflight skema,
tulis, verifikasi fingerprint before/after, laporan import-report.json).

Yang BERBEDA dari miaomiao (dan kenapa):

* Sumber utama di sini adalah **file SQLite player.db hasil backup**
  (snapshot DB / salinan player.db), BUKAN capture protobuf official.
  Capture dari official sudah TIDAK BISA diulang pasca-EOS global + CN,
  jadi jalur capture (PktMon/mitmproxy) tidak diimplementasikan.
* Sumber kedua adalah **export JSON format of-ps-player-export v1**
  (``{"format": "ofps-player-export", "version": 1, ...}``) dengan BLOB
  di-base64. Format capture JSON miaomiao (``*_s2c_<id>_<Nama>.json`` /
  protobuf mentah) TIDAK didukung langsung — butuh decode protobuf
  dulu, di luar cakupan tool ini.
* Validasi skema **kolom-per-kolom**: setiap kolom sumber harus ada di
  target dengan tipe deklarasi yang sama persis. Kolom hilang atau tipe
  tidak cocok -> import DITOLAK seluruhnya, tanpa ada baris yang ditulis.
  Tidak ada tebakan kolom.

ATURAN KEAMANAN (fail-closed):

* Tool ini TIDAK PERNAH menulis ``player.db`` live secara langsung.
  Target HARUS berupa salinan dengan nama file BUKAN ``player.db``
  (mis. ``player.db.import``) — nama ``player.db`` ditolak mentah-mentah.
* Alur yang benar: stop server -> backup live player.db -> salin ke
  file kerja -> import ke salinan -> verifikasi -> ganti file -> start.
* Target harus SUDAH ADA (salinan DB yang sudah di-init server); tool ini
  tidak membuat database dari nol.
* Sumber dan target tidak boleh file yang sama.
* UID / username yang sudah ada di target DITOLAK, kecuali ``--replace``
  eksplisit (itu pun hanya mengganti pemain dengan player_id yang sama).
* Semua tulis terjadi dalam SATU transaksi; verifikasi (integrity +
  hitung baris per tabel) dilakukan SEBELUM commit. Gagal verifikasi ->
  rollback, target tidak berubah.
* ``user_token`` selalu di-regenerate saat import (sesi lama sumber
  menjadi tidak berlaku); username/password sumber dipakai ulang kecuali
  di-override dengan ``--username`` / ``--password``.

Skema target yang dipakai sebagai referensi beku (EXPECTED_SCHEMA) dibaca
dari salinan backup ``/home/nyanpo/player.db.bak-20261204-pre-upgrade``
(md5 aa67038de01eee39389a2211f3c577a4, integrity ok, 4 Des 2026 23:40 WIB):
31 tabel. Validasi keras tetap memakai skema target YANG DIBACA LANGSUNG
dari file target saat jalan — EXPECTED_SCHEMA hanya dipakai untuk memberi
peringatan drift (target sudah berubah sejak snapshot itu).

Pemakaian::

    # 1. Stop server dulu (Ctrl-C 2x), lalu:
    cp /home/nyanpo/of-ps/player.db /tmp/player.db.import
    cp /home/nyanpo/player.db.bak-20261204-pre-upgrade /tmp/restore-src.db

    # 2. Import SATU pemain dari backup SQLite ke salinan:
    python3 tools/import_account.py \\
        --source /tmp/restore-src.db --target /tmp/player.db.import \\
        --player-id 1000002

    # 3. Cek laporan, lalu ganti file live dan start server:
    cp /tmp/player.db.import /home/nyanpo/of-ps/player.db
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path

TOOL_VERSION = "1.0.0"

# ---------------------------------------------------------------------------
# Skema beku — dibaca dari salinan backup 2026-12-04-pre-upgrade
# (md5 aa67038de01eee39389a2211f3c577a4). Format: {tabel: [(kolom, tipe)]}.
# Dipakai HANYA untuk peringatan drift; validasi keras memakai skema yang
# dibaca langsung dari file target saat tool berjalan.
# ---------------------------------------------------------------------------
EXPECTED_SCHEMA = {
    "ability_tree": [("player_id", "INTEGER"), ("scene_id", "INTEGER"), ("tree_blob", "BLOB")],
    "achieve": [("player_id", "INTEGER"), ("achieve_id", "INTEGER"), ("achieve_blob", "BLOB")],
    "areas": [("player_id", "INTEGER"), ("scene_id", "INTEGER"), ("area_id", "INTEGER"), ("area_blob", "BLOB")],
    "bless_tree": [("player_id", "INTEGER"), ("def_id", "INTEGER"), ("tree_blob", "BLOB")],
    "boss_rush_info": [("player_id", "INTEGER"), ("season_id", "INTEGER"), ("info_blob", "BLOB")],
    "challenges": [("player_id", "INTEGER"), ("scene_id", "INTEGER"), ("challenge_id", "INTEGER"), ("challenge_blob", "BLOB")],
    "chapters": [("player_id", "INTEGER"), ("chapter_id", "INTEGER"), ("chapter_blob", "BLOB")],
    "characters": [("player_id", "INTEGER"), ("character_id", "INTEGER"), ("character_blob", "BLOB")],
    "claimed_rewards": [("player_id", "INTEGER"), ("system", "TEXT"), ("key", "TEXT"), ("claim_time", "INTEGER")],
    "collections": [("player_id", "INTEGER"), ("item_id", "INTEGER"), ("collection_type", "INTEGER"), ("item_blob", "BLOB")],
    "dungeons": [("player_id", "INTEGER"), ("dungeon_id", "INTEGER"), ("dungeon_blob", "BLOB")],
    "friend": [("player_id", "INTEGER"), ("friend_id", "INTEGER"), ("friend_status", "INTEGER"), ("alias", "TEXT"), ("friend_tag", "INTEGER"), ("friend_intimacy", "INTEGER"), ("friend_background", "INTEGER")],
    "furnitures": [("scene_id", "INTEGER"), ("channel_id", "INTEGER"), ("player_id", "INTEGER"), ("furniture_id", "INTEGER"), ("furniture_detail_blob", "BLOB")],
    "gacha_guarantee": [("player_id", "INTEGER"), ("gacha_id", "INTEGER"), ("guarantee", "INTEGER")],
    "gacha_record": [("id", "INTEGER"), ("player_id", "INTEGER"), ("gacha_id", "INTEGER"), ("item_id", "INTEGER"), ("gacha_time", "INTEGER")],
    "garden_info": [("player_id", "INTEGER"), ("like_num", "INTEGER"), ("access_num", "INTEGER"), ("furniture_num", "INTEGER"), ("furniture_limit_num", "INTEGER"), ("is_open", "INTEGER")],
    "instance": [("player_id", "INTEGER"), ("instance_id", "INTEGER")],
    "items": [("player_id", "INTEGER"), ("item_id", "INTEGER"), ("item_detail_blob", "BLOB")],
    "items_s": [("player_id", "INTEGER"), ("instance_id", "INTEGER"), ("item_detail_blob", "BLOB")],
    "life_info": [("player_id", "INTEGER"), ("life_blob", "BLOB")],
    "mail": [("player_id", "INTEGER"), ("mail_id", "INTEGER"), ("mail_blob", "BLOB")],
    "month_card": [("player_id", "INTEGER"), ("over_due_time", "INTEGER"), ("reward_days", "INTEGER")],
    "photo_shares": [("share_code", "TEXT"), ("player_id", "INTEGER"), ("title", "TEXT"), ("data_blob", "BLOB"), ("likes", "INTEGER"), ("create_time", "INTEGER")],
    "player_kv": [("player_id", "INTEGER"), ("ns", "TEXT"), ("k", "TEXT"), ("v", "BLOB")],
    "players": [("player_id", "INTEGER"), ("player_name", "TEXT"), ("level", "INTEGER"), ("exp", "INTEGER"), ("sex", "INTEGER"), ("world_level", "INTEGER"), ("head", "INTEGER"), ("team_leader_badge", "INTEGER"), ("is_online", "INTEGER"), ("sign", "TEXT"), ("guild_name", "TEXT"), ("character_id", "INTEGER"), ("garden_like_num", "INTEGER"), ("register_time", "INTEGER"), ("create_time", "INTEGER"), ("region_name", "TEXT"), ("client_log_server_token", "TEXT"), ("server_time_zone", "INTEGER"), ("phone_background", "INTEGER"), ("birthday", "TEXT"), ("is_hide_birthday", "INTEGER"), ("hide_value", "INTEGER"), ("account_type", "INTEGER"), ("unlock_functions", "BLOB"), ("team", "BLOB"), ("avatar_frame", "INTEGER"), ("pendant", "INTEGER"), ("pet_instance_id", "INTEGER"), ("last_login_time", "INTEGER")],
    "quests": [("player_id", "INTEGER"), ("quest_id", "INTEGER"), ("quest_blob", "BLOB")],
    "redeem_code_uses": [("code", "TEXT"), ("player_id", "INTEGER"), ("use_time", "INTEGER")],
    "redeem_codes": [("code", "TEXT"), ("code_type", "TEXT"), ("rewards", "TEXT"), ("max_uses", "INTEGER"), ("used", "INTEGER"), ("expire_time", "INTEGER")],
    "treasure_box": [("player_id", "INTEGER"), ("box_id", "INTEGER"), ("box_blob", "BLOB")],
    "turntable_record": [("id", "INTEGER"), ("player_id", "INTEGER"), ("activity_id", "INTEGER"), ("index", "INTEGER"), ("item_id", "INTEGER"), ("item_num", "INTEGER"), ("draw_time", "INTEGER")],
    "users": [("id", "INTEGER"), ("username", "TEXT"), ("password", "TEXT"), ("user_token", "TEXT")],
}

# Kolom id auto-increment (INTEGER PRIMARY KEY / rowid alias): jangan
# disalin apa adanya — biarkan target memberi id baru, supaya tidak
# bentrok dengan record yang sudah ada di target.
AUTO_ID_COLUMNS = {
    "gacha_record": {"id"},
    "turntable_record": {"id"},
}

# Tabel global (bukan data per-pemain): tidak pernah disalin.
GLOBAL_TABLES = {"redeem_codes"}

# Marker JSON untuk nilai BLOB: {"__blob_b64__": "<base64>"}
BLOB_MARKER = "__blob_b64__"


class ImportError_(Exception):
    """Error import (validasi / konflik / verifikasi). Pesan aman dicetak."""


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_type(declared: str | None) -> str:
    return (declared or "").strip().upper()


def read_schema(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str, int, object, int]]]:
    """{tabel: [(kolom, tipe, notnull, default, pk)]} dari PRAGMA table_info."""
    schema: dict[str, list[tuple[str, str, int, object, int]]] = {}
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    for table in tables:
        cols = [
            (str(r[1]), _norm_type(r[2]), int(r[3]), r[4], int(r[5]))
            for r in conn.execute(f"PRAGMA table_info({_qident(table)})")
        ]
        schema[table] = cols
    return schema


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def schema_columns(schema: dict, table: str) -> dict[str, str]:
    return {col: typ for col, typ, _nn, _dflt, _pk in schema[table]}


def player_scoped_tables(schema: dict) -> list[str]:
    """Tabel yang punya kolom player_id (dan bukan tabel global)."""
    out = []
    for table, cols in schema.items():
        names = {c[0] for c in cols}
        if "player_id" in names and table not in GLOBAL_TABLES:
            out.append(table)
    return sorted(out)


def validate_schemas(source_schema: dict, target_schema: dict,
                     tables: list[str], *, skip_unknown_tables: bool,
                     warnings: list[str]) -> list[str]:
    """Validasi kolom-per-kolom sumber vs target. Kembalikan daftar error.

    Aturan: tiap kolom sumber harus ada di target dengan tipe deklarasi
    yang sama. Kolom target yang tidak ada di sumber hanya jadi warning
    (akan terisi default/NULL) — bukan error.
    """
    errors: list[str] = []
    for table in tables:
        if table not in target_schema:
            errors.append(f"target tidak punya tabel '{table}' yang ada di sumber")
            continue
        src_cols = schema_columns(source_schema, table)
        tgt_cols = schema_columns(target_schema, table)
        for col, typ in sorted(src_cols.items()):
            if col not in tgt_cols:
                errors.append(
                    f"{table}.{col}: kolom hilang di target "
                    f"(sumber punya {typ or '<tanpa tipe>'})"
                )
            elif tgt_cols[col] != typ:
                errors.append(
                    f"{table}.{col}: tipe tidak cocok "
                    f"(sumber {typ or '<tanpa tipe>'} vs target {tgt_cols[col] or '<tanpa tipe>'})"
                )
        extra = sorted(set(tgt_cols) - set(src_cols))
        if extra:
            warnings.append(
                f"{table}: target punya kolom tambahan yang tidak ada di sumber "
                f"({', '.join(extra)}) — akan terisi default/NULL"
            )
    return errors


def check_drift(target_schema: dict, warnings: list[str]) -> None:
    """Bandingkan skema target dengan EXPECTED_SCHEMA beku 2026-12-04."""
    for table, expected in sorted(EXPECTED_SCHEMA.items()):
        if table not in target_schema:
            warnings.append(f"drift skema: target tidak punya tabel '{table}' (ada di snapshot 2026-12-04)")
            continue
        actual = {c: t for c, t, _nn, _d, _pk in target_schema[table]}
        for col, typ in expected:
            if col not in actual:
                warnings.append(f"drift skema: {table}.{col} hilang dari target (ada di snapshot 2026-12-04)")
            elif actual[col] != typ:
                warnings.append(
                    f"drift skema: {table}.{col} tipe berubah "
                    f"({typ} di snapshot -> {actual[col]} di target)"
                )


def check_integrity(conn: sqlite3.Connection, label: str) -> None:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if rows != [("ok",)]:
        raise ImportError_(f"integrity_check {label} gagal: {rows[:5]}")


# ---------------------------------------------------------------------------
# Sumber SQLite
# ---------------------------------------------------------------------------

def load_source_sqlite(path: Path, player_ids: list[int] | None,
                       allow_no_login: bool) -> dict:
    """Baca pemain + baris-barisnya dari backup SQLite (read-only)."""
    if not path.is_file():
        raise ImportError_(f"file sumber tidak ditemukan: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        check_integrity(conn, "sumber")
        schema = read_schema(conn)
        if "players" not in schema or "users" not in schema:
            raise ImportError_("sumber bukan player.db of-ps (tidak ada tabel players/users)")
        if player_ids is None:
            ids = [r[0] for r in conn.execute("SELECT player_id FROM players ORDER BY player_id")]
        else:
            ids = list(player_ids)
        players: list[dict] = []
        for pid in ids:
            row = conn.execute(
                "SELECT player_id, player_name, level FROM players WHERE player_id = ?",
                (pid,),
            ).fetchone()
            if row is None:
                raise ImportError_(f"player_id {pid} tidak ada di sumber")
            user = conn.execute(
                "SELECT id, username, password FROM users WHERE id = ?", (pid,)
            ).fetchone()
            if user is None and not allow_no_login:
                raise ImportError_(
                    f"player_id {pid} tidak punya baris login di tabel users sumber "
                    f"(pakai --allow-no-login bila memang hanya data pemain yang diimpor)"
                )
            tables: dict[str, list[dict]] = {}
            for table in player_scoped_tables(schema):
                cols = [c[0] for c in schema[table] if c[0] not in AUTO_ID_COLUMNS.get(table, set())]
                col_sql = ", ".join(_qident(c) for c in cols)
                rows = conn.execute(
                    f"SELECT {col_sql} FROM {_qident(table)} WHERE player_id = ?",
                    (pid,),
                ).fetchall()
                tables[table] = [dict(zip(cols, r)) for r in rows]
            players.append({
                "player_id": pid,
                "player_name": row[1],
                "level": row[2],
                "username": user[1] if user else None,
                "password": user[2] if user else None,
                "tables": tables,
            })
        return {"kind": "sqlite", "schema": schema, "players": players}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Sumber JSON (format of-ps-player-export v1)
# ---------------------------------------------------------------------------

def _decode_json_value(value, col_type: str, where: str):
    if value is None:
        return None
    if col_type == "BLOB":
        if isinstance(value, dict) and set(value) == {BLOB_MARKER}:
            try:
                return base64.b64decode(value[BLOB_MARKER], validate=True)
            except Exception as exc:
                raise ImportError_(f"{where}: base64 BLOB tidak valid") from exc
        if isinstance(value, str):
            try:
                return base64.b64decode(value, validate=True)
            except Exception as exc:
                raise ImportError_(f"{where}: base64 BLOB tidak valid") from exc
        raise ImportError_(f"{where}: nilai BLOB harus string base64 atau {{{BLOB_MARKER}: ...}}")
    if col_type == "INTEGER":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ImportError_(f"{where}: nilai INTEGER harus bilangan bulat, dapat {type(value).__name__}")
        return value
    if col_type == "TEXT":
        if not isinstance(value, str):
            raise ImportError_(f"{where}: nilai TEXT harus string, dapat {type(value).__name__}")
        return value
    # Tipe lain (tak dikenal): terima apa adanya, SQLite akan menanganinya.
    return value


def load_source_json(path: Path, player_ids: list[int] | None,
                     target_schema: dict, allow_no_login: bool) -> dict:
    """Baca + validasi export JSON terhadap skema TARGET (kolom-per-kolom)."""
    if not path.is_file():
        raise ImportError_(f"file sumber tidak ditemukan: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImportError_(f"sumber JSON tidak bisa dibaca: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != "ofps-player-export":
        raise ImportError_(
            "format JSON tidak dikenal — harus of-ps-player-export v1 "
            "({'format': 'ofps-player-export', 'version': 1, 'players': [...]})"
        )
    if data.get("version") != 1:
        raise ImportError_(f"versi export JSON tidak didukung: {data.get('version')!r} (didukung: 1)")
    raw_players = data.get("players")
    if not isinstance(raw_players, list) or not raw_players:
        raise ImportError_("export JSON tidak berisi pemain (players kosong/bukan list)")
    by_id = {}
    for entry in raw_players:
        if not isinstance(entry, dict) or not isinstance(entry.get("player_id"), int):
            raise ImportError_("entri players di JSON harus dict dengan player_id integer")
        by_id[entry["player_id"]] = entry
    ids = list(player_ids) if player_ids is not None else sorted(by_id)
    players: list[dict] = []
    for pid in ids:
        entry = by_id.get(pid)
        if entry is None:
            raise ImportError_(f"player_id {pid} tidak ada di export JSON")
        tables_in = entry.get("tables")
        if not isinstance(tables_in, dict):
            raise ImportError_(f"player_id {pid}: field 'tables' harus dict {{tabel: [baris]}}")
        tables: dict[str, list[dict]] = {}
        for table, rows in tables_in.items():
            if table == "users":
                raise ImportError_(
                    f"player_id {pid}: tabel 'users' tidak boleh ada di export JSON — "
                    f"login diatur lewat field username/password di level pemain"
                )
            if table not in target_schema:
                raise ImportError_(f"player_id {pid}: tabel '{table}' tidak ada di target")
            if table in GLOBAL_TABLES:
                raise ImportError_(f"player_id {pid}: tabel global '{table}' tidak boleh diimpor")
            tgt_cols = schema_columns(target_schema, table)
            if not isinstance(rows, list):
                raise ImportError_(f"player_id {pid}: tabel '{table}' harus list baris")
            decoded: list[dict] = []
            for i, row in enumerate(rows):
                if not isinstance(row, dict):
                    raise ImportError_(f"player_id {pid}: {table}[{i}] bukan dict")
                unknown = sorted(set(row) - set(tgt_cols))
                if unknown:
                    raise ImportError_(
                        f"player_id {pid}: {table}[{i}] punya kolom tak dikenal di target: {unknown}"
                    )
                out: dict = {}
                for col, typ in tgt_cols.items():
                    if col in AUTO_ID_COLUMNS.get(table, set()):
                        if col in row:
                            raise ImportError_(
                                f"player_id {pid}: {table}[{i}] kolom auto-id '{col}' "
                                f"tidak boleh disertakan (target memberi id baru)"
                            )
                        continue
                    if col in row:
                        out[col] = _decode_json_value(row[col], typ, f"{table}[{i}].{col}")
                    # Kolom yang tidak disebut: biarkan default/NULL; dicek
                    # NOT NULL-nya saat INSERT (SQLite yang menolak).
                if "player_id" in tgt_cols and out.get("player_id") != pid:
                    raise ImportError_(
                        f"player_id {pid}: {table}[{i}] player_id={out.get('player_id')!r} "
                        f"tidak cocok dengan pemain yang diimpor"
                    )
                decoded.append(out)
            tables[table] = decoded
        username = entry.get("username")
        password = entry.get("password")
        if (username is None or password is None) and not allow_no_login:
            raise ImportError_(
                f"player_id {pid}: export JSON harus berisi username+password "
                f"(atau pakai --allow-no-login untuk impor data saja)"
            )
        if not tables.get("players"):
            raise ImportError_(
                f"player_id {pid}: export JSON harus berisi minimal 1 baris di "
                f"tables.players (baris pemain itu sendiri)"
            )
        players.append({
            "player_id": pid,
            "player_name": entry.get("player_name"),
            "level": entry.get("level"),
            "username": username,
            "password": password,
            "tables": tables,
        })
    return {"kind": "json", "schema": None, "players": players}


# ---------------------------------------------------------------------------
# Import ke target
# ---------------------------------------------------------------------------

def import_players(source: dict, target_path: Path, *, replace: bool,
                   username_override: str | None, password_override: str | None,
                   dry_run: bool, skip_unknown_tables: bool,
                   warnings: list[str]) -> dict:
    """Tulis pemain ke target (satu transaksi + verifikasi sebelum commit)."""
    md5_before = md5_file(target_path)
    conn = sqlite3.connect(target_path, timeout=30)
    try:
        check_integrity(conn, "target (sebelum tulis)")
        target_schema = read_schema(conn)
        if "players" not in target_schema or "users" not in target_schema:
            raise ImportError_("target bukan player.db of-ps (tidak ada tabel players/users)")
        check_drift(target_schema, warnings)

        # Tabel yang akan disalin = gabungan tabel player-scoped sumber.
        if source["kind"] == "sqlite":
            src_schema = source["schema"]
            unknown = [t for t in src_schema if t not in target_schema and t not in GLOBAL_TABLES]
            if unknown:
                if skip_unknown_tables:
                    warnings.append(f"lewati tabel sumber yang tidak ada di target: {unknown}")
                else:
                    raise ImportError_(
                        f"sumber punya tabel yang tidak ada di target: {unknown} "
                        f"(pakai --skip-unknown-tables untuk melewatinya)"
                    )
            # Validasi keras mencakup 'users' juga (login), walau tabel itu
            # tidak player-scoped dan disalin lewat jalur khusus di bawah.
            src_tables = [t for t in player_scoped_tables(src_schema) if t in target_schema]
            tables_to_validate = src_tables + (["users"] if "users" in src_schema else [])
            errors = validate_schemas(src_schema, target_schema, tables_to_validate,
                                      skip_unknown_tables=skip_unknown_tables,
                                      warnings=warnings)
            if errors:
                raise ImportError_(
                    "VALIDASI SKEMA GAGAL — tidak ada baris yang ditulis:\n  - " + "\n  - ".join(errors)
                )
            tables_to_copy = src_tables
        else:
            tables_to_copy = sorted({t for p in source["players"] for t in p["tables"]})

        counts_before = {
            t: conn.execute(f"SELECT COUNT(*) FROM {_qident(t)}").fetchone()[0]
            for t in tables_to_copy
        }
        counts_before["users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

        # Konflik: tolak bila UID/username sudah ada (kecuali --replace).
        for player in source["players"]:
            pid = player["player_id"]
            has_user = conn.execute("SELECT 1 FROM users WHERE id = ?", (pid,)).fetchone()
            has_player = conn.execute("SELECT 1 FROM players WHERE player_id = ?", (pid,)).fetchone()
            if (has_user or has_player) and not replace:
                raise ImportError_(
                    f"player_id {pid} sudah ada di target "
                    f"(users: {'ya' if has_user else 'tidak'}, "
                    f"players: {'ya' if has_player else 'tidak'}) — "
                    f"tolak impor (pakai --replace untuk menimpa pemain ini)"
                )
            username = username_override or player["username"]
            if username is None:
                raise ImportError_(f"player_id {pid}: tidak ada username sumber — beri --username")
            if username_override is None and not username:
                raise ImportError_(f"player_id {pid}: username sumber kosong — beri --username")
            clash = conn.execute(
                "SELECT id FROM users WHERE username = ? AND id != ?", (username, pid)
            ).fetchone()
            if clash:
                raise ImportError_(
                    f"username {username!r} sudah dipakai akun lain (id {clash[0]}) di target"
                )
            if username_override is not None and len(source["players"]) > 1:
                raise ImportError_("--username/--password hanya boleh untuk impor SATU pemain")
            if password_override is not None and password_override == "":
                raise ImportError_("--password tidak boleh kosong")

        imported: list[dict] = []
        conn.execute("BEGIN IMMEDIATE")
        try:
            for player in source["players"]:
                pid = player["player_id"]
                per_table: dict[str, int] = {}
                if replace:
                    for table in tables_to_copy:
                        conn.execute(
                            f"DELETE FROM {_qident(table)} WHERE player_id = ?", (pid,)
                        )
                    conn.execute("DELETE FROM users WHERE id = ?", (pid,))
                    warnings.append(f"player_id {pid}: baris lama di target dihapus (--replace)")
                # users dulu (login), lalu semua tabel pemain.
                username = username_override or player["username"]
                password = password_override if password_override is not None else player["password"]
                if username is not None and password is not None:
                    token = secrets.token_hex(16)
                    conn.execute(
                        "INSERT INTO users (id, username, password, user_token) VALUES (?, ?, ?, ?)",
                        (pid, username, password, token),
                    )
                    per_table["users"] = 1
                    warnings.append(
                        f"player_id {pid}: user_token di-regenerate (sesi login lama sumber tidak berlaku)"
                    )
                for table in tables_to_copy:
                    rows = player["tables"].get(table, [])
                    if not rows:
                        per_table[table] = 0
                        continue
                    # Gabungan kolom semua baris (baris JSON boleh punya
                    # kolom opsional yang berbeda-beda).
                    cols: list[str] = []
                    for r in rows:
                        for c in r:
                            if c not in cols:
                                cols.append(c)
                    placeholders = ", ".join("?" for _ in cols)
                    col_sql = ", ".join(_qident(c) for c in cols)
                    conn.executemany(
                        f"INSERT INTO {_qident(table)} ({col_sql}) VALUES ({placeholders})",
                        [tuple(r.get(c) for c in cols) for r in rows],
                    )
                    per_table[table] = len(rows)
                imported.append({
                    "player_id": pid,
                    "player_name": player.get("player_name"),
                    "level": player.get("level"),
                    "username": username,
                    "rows": per_table,
                })

            # ---- Verifikasi SEBELUM commit (gagal -> rollback) ----
            check_integrity(conn, "target (sesudah tulis, sebelum commit)")
            for player in imported:
                pid = player["player_id"]
                got = conn.execute(
                    "SELECT player_id, player_name FROM players WHERE player_id = ?", (pid,)
                ).fetchone()
                if got is None:
                    raise ImportError_(f"verifikasi gagal: players {pid} tidak ditemukan sesudah tulis")
                if player["username"] is not None:
                    got_u = conn.execute("SELECT id FROM users WHERE id = ?", (pid,)).fetchone()
                    if got_u is None:
                        raise ImportError_(f"verifikasi gagal: users {pid} tidak ditemukan sesudah tulis")
            for table in tables_to_copy:
                after = conn.execute(f"SELECT COUNT(*) FROM {_qident(table)}").fetchone()[0]
                expected_delta = sum(p["rows"].get(table, 0) for p in imported)
                if replace:
                    # Delta tidak bisa diprediksi (baris lama dihapus dulu);
                    # cek absolut: jumlah baris pemain ini == jumlah sumber.
                    got_p = sum(
                        conn.execute(
                            f"SELECT COUNT(*) FROM {_qident(table)} WHERE player_id = ?",
                            (p["player_id"],),
                        ).fetchone()[0]
                        for p in imported
                    )
                    if got_p != expected_delta:
                        raise ImportError_(
                            f"verifikasi gagal: {table} baris pemain={got_p}, sumber={expected_delta}"
                        )
                elif after - counts_before[table] != expected_delta:
                    raise ImportError_(
                        f"verifikasi gagal: {table} delta={after - counts_before[table]}, "
                        f"seharusnya {expected_delta}"
                    )
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        md5_after = md5_file(target_path)
        if dry_run and md5_after != md5_before:
            raise ImportError_("dry-run mengubah target (tidak seharusnya terjadi)")
        if not dry_run and md5_after == md5_before and any(
            sum(p["rows"].values()) > 0 for p in imported
        ):
            raise ImportError_("target tidak berubah sesudah commit (tulis gagal diam-diam?)")
        return {
            "md5_before": md5_before,
            "md5_after": md5_after,
            "players": imported,
            "counts_before": counts_before,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Import akun pemain of-ps dari backup (SQLite player.db atau export JSON) "
                    "ke SALINAN player.db — TIDAK PERNAH menulis player.db live.",
    )
    p.add_argument("--source", required=True,
                   help="file sumber: backup player.db (SQLite) atau export JSON of-ps-player-export v1")
    p.add_argument("--source-kind", choices=["auto", "sqlite", "json"], default="auto",
                   help="jenis sumber (default: auto dari ekstensi .json)")
    p.add_argument("--target", required=True,
                   help="SALINAN player.db tujuan (nama file TIDAK BOLEH 'player.db')")
    p.add_argument("--player-id", type=int, action="append", default=None,
                   help="player_id yang diimpor (bisa diulang; tanpa ini = semua pemain di sumber)")
    p.add_argument("--all", action="store_true",
                   help="impor semua pemain di sumber (khusus SQLite; JSON: default sudah semua)")
    p.add_argument("--username", help="override username login (hanya untuk SATU pemain)")
    p.add_argument("--password", help="override password login (hanya untuk SATU pemain)")
    p.add_argument("--replace", action="store_true",
                   help="timpa pemain yang sudah ada di target (hapus baris lamanya dulu)")
    p.add_argument("--allow-no-login", action="store_true",
                   help="impor data pemain tanpa baris users (tidak bisa login sampai dibuatkan akun)")
    p.add_argument("--skip-unknown-tables", action="store_true",
                   help="lewati tabel sumber yang tidak ada di target (default: tolak)")
    p.add_argument("--dry-run", action="store_true",
                   help="validasi + hitung saja, jangan menulis target")
    p.add_argument("--report", default=None,
                   help="path import-report.json (default: <target>.import-report.json)")
    p.add_argument("--list-players", action="store_true",
                   help="tampilkan daftar pemain di sumber (SQLite saja), lalu keluar tanpa menulis")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    started = time.time()
    warnings: list[str] = []
    report: dict = {
        "tool": "tools/import_account.py",
        "version": TOOL_VERSION,
        "created_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": str(args.source),
        "target": str(args.target),
        "dry_run": bool(args.dry_run),
        "status": "failed",
        "warnings": warnings,
    }
    report_path = Path(args.report) if args.report else Path(args.target + ".import-report.json")
    try:
        source_path = Path(args.source)
        target_path = Path(args.target)

        # ---- Guard: jangan pernah menulis player.db live ----
        if target_path.name == "player.db":
            raise ImportError_(
                "target bernama 'player.db' DITOLAK — importer tidak pernah menulis "
                "file live secara langsung. Salin dulu, mis.:\n"
                "  cp player.db /tmp/player.db.import\n"
                "lalu --target /tmp/player.db.import"
            )
        if not target_path.is_file():
            raise ImportError_(
                f"target tidak ditemukan: {target_path} — importer hanya menulis ke "
                f"SALINAN player.db yang sudah ada (sudah di-init server)"
            )
        try:
            if source_path.resolve() == target_path.resolve():
                raise ImportError_("sumber dan target adalah file yang sama — ditolak")
        except OSError:
            pass
        if args.player_id and args.all:
            raise ImportError_("--player-id dan --all tidak boleh dipakai bersamaan")

        kind = args.source_kind
        if kind == "auto":
            kind = "json" if source_path.suffix.lower() == ".json" else "sqlite"
        report["source_kind"] = kind

        if args.list_players:
            if kind != "sqlite":
                raise ImportError_("--list-players hanya untuk sumber SQLite")
            data = load_source_sqlite(source_path, None, allow_no_login=True)
            for player in data["players"]:
                total = sum(len(v) for v in player["tables"].values())
                print(f"{player['player_id']}\t{player.get('player_name') or ''}"
                      f"\tlv {player.get('level')}\tuser {player.get('username') or '-'}"
                      f"\t{total} baris")
            return 0

        if kind == "sqlite":
            data = load_source_sqlite(source_path, args.player_id, args.allow_no_login)
            report["source_md5"] = md5_file(source_path)
        else:
            # JSON: validasi kolom memakai skema target (dibaca read-only).
            tmp = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True)
            try:
                check_integrity(tmp, "target (baca skema)")
                target_schema = read_schema(tmp)
            finally:
                tmp.close()
            data = load_source_json(source_path, args.player_id, target_schema,
                                    args.allow_no_login)
            report["source_md5"] = md5_file(source_path)
            check_drift(target_schema, warnings)

        if args.all and kind == "json":
            warnings.append("--all diabaikan untuk sumber JSON (default sudah semua pemain)")
        if not data["players"]:
            raise ImportError_("tidak ada pemain untuk diimpor")

        result = import_players(
            data, target_path,
            replace=args.replace,
            username_override=args.username,
            password_override=args.password,
            dry_run=args.dry_run,
            skip_unknown_tables=args.skip_unknown_tables,
            warnings=warnings,
        )
        report.update({
            "status": "dry-run-ok" if args.dry_run else "ok",
            "target_md5_before": result["md5_before"],
            "target_md5_after": result["md5_after"],
            "players": result["players"],
            "elapsed_seconds": round(time.time() - started, 2),
        })
        total_rows = sum(sum(p["rows"].values()) for p in result["players"])
        print(f"OK: {len(result['players'])} pemain, {total_rows} baris "
              f"({'dry-run, target tidak diubah' if args.dry_run else 'ditulis ke ' + str(target_path)})")
        for player in result["players"]:
            print(f"  - {player['player_id']} ({player.get('player_name') or '-'}) "
                  f"user {player.get('username') or '-'}: "
                  f"{sum(player['rows'].values())} baris")
        print(f"target md5: {result['md5_before'][:12]}... -> {result['md5_after'][:12]}...")
        if warnings:
            print("peringatan:")
            for w in warnings:
                print(f"  ! {w}")
        return 0
    except ImportError_ as exc:
        print(f"GAGAL: {exc}", file=sys.stderr)
        report["error"] = str(exc)
        report["elapsed_seconds"] = round(time.time() - started, 2)
        return 1
    except sqlite3.Error as exc:
        # Mis. NOT NULL / UNIQUE gagal saat INSERT — target sudah di-rollback.
        print(f"GAGAL (SQLite): {exc}", file=sys.stderr)
        report["error"] = f"SQLite: {exc}"
        report["elapsed_seconds"] = round(time.time() - started, 2)
        return 1
    finally:
        if not args.list_players:
            try:
                report_path.write_text(
                    json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                if report.get("status") not in (None, "failed"):
                    print(f"laporan: {report_path}")
            except OSError as exc:
                print(f"peringatan: laporan tidak bisa ditulis ke {report_path}: {exc}",
                      file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
