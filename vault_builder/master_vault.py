"""
Canonical Non-Destructive Master Vault (master_vault.sqlite).

Rules enforced:
  1. Never match across DBs by SQLite _id; use WhatsApp's stable (canon_jid, key_id, from_me).
  2. True Anti-Delete preservation: if a previously archived message becomes revoked or
     vanishes in a newer phone backup, NEVER erase its archived text/media; mark
     deleted_in_live_wa = 1 and preserve original content forever.
  3. Supports merging WhatsApp .zip exports via fuzzy fingerprint deduplication.
"""

from __future__ import annotations

import datetime
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any

from .zip_importer import (
    count_senders,
    extract_zip_export,
    infer_chat_target_from_messages,
    infer_msg_type_and_mime,
    inspect_zip_or_txt,
    is_sender_me,
)

MASTER_SCHEMA = """
CREATE TABLE IF NOT EXISTS chats (
    canon_jid TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    is_group INTEGER NOT NULL DEFAULT 0,
    is_newsletter INTEGER NOT NULL DEFAULT 0,
    is_hidden INTEGER NOT NULL DEFAULT 0,
    is_archived INTEGER NOT NULL DEFAULT 0,
    sort_ts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    uid TEXT PRIMARY KEY,            -- sha256(canon_jid|key_id|from_me) or zip fingerprint
    canon_jid TEXT NOT NULL,
    key_id TEXT,
    ts INTEGER NOT NULL,
    from_me INTEGER NOT NULL,
    sender_name TEXT,
    msg_type INTEGER NOT NULL DEFAULT 0,
    text_data TEXT,
    caption TEXT,
    transcription TEXT,
    starred INTEGER NOT NULL DEFAULT 0,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    deleted_in_live_wa INTEGER NOT NULL DEFAULT 0,
    deleted_by TEXT,
    deleted_at INTEGER,
    edited_at INTEGER,
    is_view_once INTEGER NOT NULL DEFAULT 0,
    is_imported INTEGER NOT NULL DEFAULT 0,
    quote_json TEXT,
    reactions_json TEXT,
    poll_json TEXT,
    loc_json TEXT,
    media_path TEXT,
    media_name TEXT,
    media_mime TEXT,
    media_size INTEGER DEFAULT 0,
    media_dur INTEGER DEFAULT 0,
    media_w INTEGER DEFAULT 0,
    media_h INTEGER DEFAULT 0,
    media_hash TEXT,
    fingerprint TEXT,
    source_tag TEXT,
    source_device TEXT,
    delete_reason TEXT
);

CREATE INDEX IF NOT EXISTS idx_msg_chat_ts ON messages (canon_jid, ts, uid);
CREATE INDEX IF NOT EXISTS idx_msg_fp ON messages (canon_jid, fingerprint);

CREATE TABLE IF NOT EXISTS message_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL,
    captured_at INTEGER NOT NULL,
    source_tag TEXT,
    text_data TEXT,
    caption TEXT
);

CREATE INDEX IF NOT EXISTS idx_rev_uid ON message_revisions (uid);

CREATE TABLE IF NOT EXISTS calls (
    call_uid TEXT PRIMARY KEY,
    canon_jid TEXT,
    name TEXT NOT NULL,
    ts INTEGER NOT NULL,
    from_me INTEGER NOT NULL,
    video INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    result INTEGER NOT NULL DEFAULT 0,
    is_group INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS import_batches (
    batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
    canon_jid TEXT NOT NULL,
    source_file TEXT,
    imported_at INTEGER NOT NULL,
    mark_label TEXT NOT NULL,
    msg_count INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0,
    min_ts INTEGER,
    max_ts INTEGER
);
"""


def normalize_phone_digits(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    return digits[-10:] if len(digits) > 10 else digits


def load_vcf_contacts(vcf_path: Path | None) -> dict[str, str]:
    if not vcf_path or not vcf_path.is_file():
        return {}
    try:
        import vobject  # type: ignore
    except ImportError:
        vobject = None

    mapping: dict[str, str] = {}
    text = vcf_path.read_text(encoding="utf-8", errors="replace")
    if vobject is not None:
        for card in vobject.readComponents(text):
            fn = getattr(card, "fn", None)
            name = str(fn.value).strip() if fn and getattr(fn, "value", None) else ""
            if not name:
                continue
            for tel in getattr(card, "tel_list", []) or []:
                norm = normalize_phone_digits(str(tel.value))
                if norm and norm not in mapping:
                    mapping[norm] = name
    else:
        current_fn = ""
        for line in text.splitlines():
            if line.startswith("FN:"):
                current_fn = line[3:].strip()
            elif line.startswith("TEL") and ":" in line and current_fn:
                norm = normalize_phone_digits(line.split(":", 1)[1])
                if norm and norm not in mapping:
                    mapping[norm] = current_fn
            elif line.strip() == "END:VCARD":
                current_fn = ""
    return mapping


def _get_tables(cur: sqlite3.Cursor) -> set[str]:
    return {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _get_cols(cur: sqlite3.Cursor, table: str) -> set[str]:
    return {r[1] for r in cur.execute(f'PRAGMA table_info("{table}")').fetchall()}


def make_msg_uid(canon_jid: str, key_id: str | None, from_me: bool, ts: int, fallback_id: int) -> str:
    base = f"{canon_jid}|{key_id or f'noid:{ts}:{fallback_id}'}|{1 if from_me else 0}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:28]


def make_msg_fingerprint(ts: int, sender: str, text: str) -> str:
    minute_bucket = ts // 60000
    s_norm = (sender or "").strip().lower()
    b_norm = re.sub(r"\s+", " ", (text or "").strip().lower())[:80]
    return hashlib.sha256(f"{minute_bucket}|{s_norm}|{b_norm}".encode("utf-8")).hexdigest()[:24]


def _ensure_master_migrations(con: sqlite3.Connection) -> None:
    cur = con.cursor()
    cols = _get_cols(cur, "messages")
    if "source_device" not in cols:
        con.execute("ALTER TABLE messages ADD COLUMN source_device TEXT")
    if "delete_reason" not in cols:
        con.execute("ALTER TABLE messages ADD COLUMN delete_reason TEXT")
    if "import_batch_id" not in cols:
        con.execute("ALTER TABLE messages ADD COLUMN import_batch_id INTEGER")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS message_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT NOT NULL,
            captured_at INTEGER NOT NULL,
            source_tag TEXT,
            text_data TEXT,
            caption TEXT
        )
        """
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_rev_uid ON message_revisions (uid)")
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batches (
            batch_id INTEGER PRIMARY KEY AUTOINCREMENT,
            canon_jid TEXT NOT NULL,
            source_file TEXT,
            imported_at INTEGER NOT NULL,
            mark_label TEXT NOT NULL,
            msg_count INTEGER NOT NULL DEFAULT 0,
            media_count INTEGER NOT NULL DEFAULT 0,
            min_ts INTEGER,
            max_ts INTEGER
        )
        """
    )


def open_master(master_db: Path) -> sqlite3.Connection:
    master_db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(master_db)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA cache_size=-131072")
    con.execute("PRAGMA temp_store=MEMORY")
    con.executescript(MASTER_SCHEMA)
    _ensure_master_migrations(con)
    return con


def _find_matching_chat(
    cur: sqlite3.Cursor,
    query: str,
    vcf_path: Path | None = None,
) -> tuple[str, str, int] | None:
    """
    Match existing chat with PHONE NUMBER ALWAYS TAKING PRIORITY over contact name
    (since contact names change, phone numbers stay constant!):
      1. Exact `canon_jid`
      2. Normalized phone digits (last 10 digits) on `@s.whatsapp.net`
      3. Reverse `contacts.vcf` name -> phone digits -> `@s.whatsapp.net`
      4. Case-insensitive chat `name` (fallback for groups / no-number chats)
    Returns `(canon_jid, name, is_group)` or `None`.
    """
    q = (query or "").strip()
    if not q:
        return None
    # 1. Exact JID
    row = cur.execute(
        "SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE canon_jid = ? LIMIT 1",
        (q,),
    ).fetchone()
    if row:
        return str(row[0]), str(row[1]), int(row[2] or 0)

    # 2. Constant phone number (last 10 digits) ALWAYS beats display name!
    digits = normalize_phone_digits(q)
    if len(digits) >= 7:
        rows = cur.execute(
            "SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE canon_jid LIKE ? ORDER BY sort_ts DESC LIMIT 5",
            (f"%{digits}@s.whatsapp.net",),
        ).fetchall()
        if rows:
            return str(rows[0][0]), str(rows[0][1]), int(rows[0][2] or 0)

    # 3. Optional contacts.vcf reverse lookup (contact name -> phone digits -> chat JID)
    if vcf_path and vcf_path.is_file():
        vcf_map = load_vcf_contacts(vcf_path)
        ql = q.lower()
        for v_digits, v_name in vcf_map.items():
            if v_name.strip().lower() == ql and len(v_digits) >= 7:
                rows = cur.execute(
                    "SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE canon_jid LIKE ? ORDER BY sort_ts DESC LIMIT 5",
                    (f"%{v_digits}@s.whatsapp.net",),
                ).fetchall()
                if rows:
                    return str(rows[0][0]), str(rows[0][1]), int(rows[0][2] or 0)

    # 4. Fallback: case-insensitive name match (groups or non-numeric labels)
    row = cur.execute(
        "SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE LOWER(name) = LOWER(?) ORDER BY sort_ts DESC LIMIT 1",
        (q,),
    ).fetchone()
    if row:
        return str(row[0]), str(row[1]), int(row[2] or 0)
    return None


def _norm_dedup_body(text: str | None, media_name: str | None = None) -> str:
    b = re.sub(r"\s+", " ", (text or "").strip().lower())[:80]
    if b:
        return b
    if media_name:
        return "media:" + Path(media_name.replace("\\", "/")).name.strip().lower()
    return ""


def _load_existing_chat_dedup_sets(
    cur: sqlite3.Cursor,
    canon_jid: str,
    is_group: int,
) -> tuple[set[str], set[tuple[int, int, str]], set[tuple[int, int, str, str]]]:
    """
    Build duplicate-detection sets that survive contact renames!
    - `fps`: legacy fingerprint set
    - `dir_keys`: `(minute_bucket, from_me, body_norm)` — used for 1-on-1 chats AND `from_me=1` in groups
    - `grp_keys`: `(minute_bucket, from_me, sender_id, body_norm)` — used for `from_me=0` in group chats
    """
    fps: set[str] = set()
    dir_keys: set[tuple[int, int, str]] = set()
    grp_keys: set[tuple[int, int, str, str]] = set()
    for fp, ts_v, fm_v, sname, txt_v, cap_v, mname in cur.execute(
        "SELECT fingerprint, ts, from_me, sender_name, text_data, caption, media_name FROM messages WHERE canon_jid = ?",
        (canon_jid,),
    ).fetchall():
        if fp:
            fps.add(str(fp))
        mb = int(ts_v or 0) // 60000
        fm = 1 if fm_v else 0
        body = _norm_dedup_body(txt_v or cap_v, mname)
        if not is_group or fm == 1:
            dir_keys.add((mb, fm, body))
        else:
            sd = normalize_phone_digits(sname or "")
            sid = sd if len(sd) >= 7 else (sname or "").strip().lower()
            grp_keys.add((mb, fm, sid, body))
    return fps, dir_keys, grp_keys


def _is_duplicate_zip_msg(
    ts_ms: int,
    from_me: int,
    sender: str,
    text: str,
    attached_file: str | None,
    fp: str,
    is_group: int,
    fps: set[str],
    dir_keys: set[tuple[int, int, str]],
    grp_keys: set[tuple[int, int, str, str]],
) -> bool:
    mb = int(ts_ms or 0) // 60000
    body = _norm_dedup_body(text, attached_file)
    if not is_group or from_me == 1:
        dk = (mb, from_me, body)
        if dk in dir_keys or (not attached_file and fp in fps):
            return True
        dir_keys.add(dk)
        if not attached_file:
            fps.add(fp)
        return False
    sd = normalize_phone_digits(sender or "")
    sid = sd if len(sd) >= 7 else (sender or "").strip().lower()
    gk = (mb, from_me, sid, body)
    if gk in grp_keys or (not attached_file and fp in fps):
        return True
    grp_keys.add(gk)
    if not attached_file:
        fps.add(fp)
    return False


def preview_merge_diff(master_db: Path, source_db: Path) -> dict[str, Any]:
    """Strictly read-only preview of what merging `source_db` into `master_db` would change."""
    if not source_db.is_file():
        raise FileNotFoundError(f"Decrypted DB not found: {source_db}")
    src = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    sc = src.cursor()
    tables = _get_tables(sc)

    jid_map: dict[int, str] = {}
    for jid_id, raw_str in sc.execute("SELECT _id, raw_string FROM jid"):
        jid_map[jid_id] = raw_str or ""
    lid_to_pn: dict[int, int] = {}
    if "jid_map" in tables:
        for l_id, p_id in sc.execute("SELECT lid_row_id, jid_row_id FROM jid_map WHERE lid_row_id IS NOT NULL AND jid_row_id IS NOT NULL"):
            lid_to_pn[l_id] = p_id
    chat_to_jid: dict[int, str] = {}
    for c_id, j_id in sc.execute("SELECT _id, jid_row_id FROM chat"):
        eff = lid_to_pn.get(j_id, j_id)
        if jid_map.get(eff):
            chat_to_jid[c_id] = jid_map[eff]

    revoked_ids: set[int] = set()
    if "message_revoked" in tables:
        revoked_ids = {int(r[0]) for r in sc.execute("SELECT message_row_id FROM message_revoked")}

    msg_cols = _get_cols(sc, "message")
    kid_e = "key_id" if "key_id" in msg_cols else "NULL"

    incoming_uids: dict[str, tuple[str, int, int, str | None]] = {}
    incoming_chats: set[str] = set()
    incoming_max_ts = 0
    for row in sc.execute(f"SELECT _id, chat_row_id, from_me, {kid_e} AS key_id, timestamp, message_type, text_data FROM message"):
        cjid = chat_to_jid.get(row["chat_row_id"])
        ts = int(row["timestamp"] or 0)
        if not cjid or ts <= 0:
            continue
        incoming_chats.add(cjid)
        if ts > incoming_max_ts:
            incoming_max_ts = ts
        mid = int(row["_id"])
        mtype = int(row["message_type"] if row["message_type"] is not None else 0)
        is_del = 1 if (mtype in (15, 64) or mid in revoked_ids) else 0
        uid = make_msg_uid(cjid, row["key_id"], bool(row["from_me"]), ts, mid)
        incoming_uids[uid] = (cjid, ts, is_del, row["text_data"])

    incoming_calls = 0
    if "call_log" in tables:
        incoming_calls = int(sc.execute("SELECT COUNT(*) FROM call_log WHERE timestamp > 0").fetchone()[0])
    src.close()

    if not master_db.is_file():
        return {
            "masterExists": False,
            "newMessages": len(incoming_uids),
            "editedMessages": 0,
            "newlyRevoked": sum(1 for v in incoming_uids.values() if v[2] == 1),
            "vanishedMessages": 0,
            "incomingCalls": incoming_calls,
            "chatOverlapPct": 100.0,
            "uidOverlapPct": 100.0,
            "incomingMaxTs": incoming_max_ts,
            "masterMaxTs": 0,
            "samePhoneWarning": False,
            "warningReasons": [],
        }

    mst = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
    mc = mst.cursor()
    master_chats = {r[0] for r in mc.execute("SELECT DISTINCT canon_jid FROM messages").fetchall()}
    existing: dict[str, tuple[str | None, int]] = {}
    master_max_ts = 0
    for uid, txt, ts, is_imp, del_live in mc.execute(
        "SELECT uid, text_data, ts, is_imported, deleted_in_live_wa FROM messages WHERE is_imported = 0"
    ):
        existing[uid] = (txt, int(del_live or 0))
        if int(ts or 0) > master_max_ts:
            master_max_ts = int(ts or 0)
    mst.close()

    new_cnt = 0
    edited_cnt = 0
    newly_revoked = 0
    overlap_uids = 0
    for uid, (_cjid, _ts, is_del, inc_txt) in incoming_uids.items():
        if uid not in existing:
            new_cnt += 1
        else:
            overlap_uids += 1
            old_txt, old_del = existing[uid]
            if is_del and not old_del:
                newly_revoked += 1
            elif not is_del and inc_txt and inc_txt != (old_txt or ""):
                edited_cnt += 1

    vanished_cnt = len(set(existing.keys()) - set(incoming_uids.keys()))
    chat_overlap_pct = (
        round((len(master_chats & incoming_chats) / max(1, len(master_chats))) * 100.0, 1)
        if master_chats
        else 100.0
    )
    uid_overlap_pct = (
        round((overlap_uids / max(1, len(existing))) * 100.0, 1)
        if existing
        else 100.0
    )

    reasons: list[str] = []
    if master_chats and chat_overlap_pct < 50.0:
        reasons.append(f"Low chat overlap ({chat_overlap_pct}%) — this backup may be from a DIFFERENT phone.")
    if master_max_ts > 0 and incoming_max_ts > 0 and incoming_max_ts < master_max_ts:
        reasons.append("Incoming backup's newest message is OLDER than your master vault — vanished detection will be skipped.")
    if existing and vanished_cnt > max(500, int(len(existing) * 0.25)):
        reasons.append(f"Unusually high vanished message count ({vanished_cnt:,}) — verify this is the same phone before confirming.")

    return {
        "masterExists": True,
        "newMessages": new_cnt,
        "editedMessages": edited_cnt,
        "newlyRevoked": newly_revoked,
        "vanishedMessages": vanished_cnt,
        "incomingCalls": incoming_calls,
        "chatOverlapPct": chat_overlap_pct,
        "uidOverlapPct": uid_overlap_pct,
        "incomingMaxTs": incoming_max_ts,
        "masterMaxTs": master_max_ts,
        "samePhoneWarning": bool(reasons),
        "warningReasons": reasons,
    }


def snapshot_before_merge(master_db: Path) -> Path | None:
    """Create 1 rolling atomic pre-merge backup inside Cold_Backup/ only after PRAGMA quick_check."""
    if not master_db.is_file() or master_db.stat().st_size == 0:
        return None
    import os

    ro = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
    try:
        qcheck = ro.execute("PRAGMA quick_check").fetchone()[0]
        if qcheck != "ok":
            raise RuntimeError(
                f"Refusing to overwrite pre-merge backup because {master_db.name} failed quick_check ({qcheck})."
            )
        cold_dir = master_db.parent / "Cold_Backup"
        cold_dir.mkdir(parents=True, exist_ok=True)
        snap_path = cold_dir / f"{master_db.stem}.pre_merge.sqlite"
        tmp_path = cold_dir / f"{master_db.stem}.pre_merge.sqlite.tmp"
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        dst = sqlite3.connect(str(tmp_path))
        try:
            ro.backup(dst)
        finally:
            dst.close()
        os.replace(tmp_path, snap_path)
    finally:
        ro.close()
    return snap_path


def merge_whatsapp_db(
    master_db: Path,
    source_db: Path,
    vcf_path: Path | None = None,
    source_tag: str = "phone_backup",
    mark_vanished_as_deleted: bool = False,
    source_device: str = "default",
    force_same_phone: bool = False,
) -> dict[str, Any]:
    """
    Merge a decrypted WhatsApp msgstore.db into master_vault.sqlite non-destructively.
    - Edited non-deleted messages update `text_data`/`caption` to the NEWER text while saving
      previous version(s) inside `message_revisions`.
    - Revoked/deleted messages NEVER wipe original text or media.
    - Vanished-message marking runs only when backup matches the same phone & is not older.
    """
    import json

    preview_info = preview_merge_diff(master_db, source_db)
    snapshot_before_merge(master_db)

    vcf_map = load_vcf_contacts(vcf_path)
    src = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    sc = src.cursor()
    tables = _get_tables(sc)

    jid_info: dict[int, dict[str, Any]] = {}
    jid_cols = _get_cols(sc, "jid")
    type_expr = "type" if "type" in jid_cols else "0"
    user_expr = "user" if "user" in jid_cols else "''"
    for jid_id, raw_str, user_val, jtype in sc.execute(f"SELECT _id, raw_string, {user_expr}, {type_expr} FROM jid"):
        jid_info[jid_id] = {
            "raw": raw_str or "",
            "user": user_val or (raw_str.split("@")[0] if raw_str and "@" in raw_str else ""),
            "type": jtype if jtype is not None else 0,
        }

    lid_to_pn: dict[int, int] = {}
    if "jid_map" in tables:
        for lid_id, pn_id in sc.execute(
            "SELECT lid_row_id, jid_row_id FROM jid_map WHERE lid_row_id IS NOT NULL AND jid_row_id IS NOT NULL"
        ):
            lid_to_pn[lid_id] = pn_id

    jid_names: dict[int, str] = {}
    if vcf_map:
        for jid_id, info in jid_info.items():
            if info["raw"].endswith("@s.whatsapp.net"):
                norm = normalize_phone_digits(info["user"])
                if norm in vcf_map:
                    jid_names[jid_id] = vcf_map[norm]

    if "lid_display_name" in tables:
        ldn_cols = _get_cols(sc, "lid_display_name")
        uname_expr = "username" if "username" in ldn_cols else "NULL"
        for lid_id, dname, uname in sc.execute(f"SELECT lid_row_id, display_name, {uname_expr} FROM lid_display_name"):
            label = (dname or uname or "").strip()
            if not label:
                continue
            if lid_id not in jid_names:
                jid_names[lid_id] = label
            pn_id = lid_to_pn.get(lid_id)
            if pn_id and pn_id not in jid_names:
                jid_names[pn_id] = label

    for lid_id, pn_id in lid_to_pn.items():
        if pn_id in jid_names and lid_id not in jid_names:
            jid_names[lid_id] = jid_names[pn_id]
        elif lid_id in jid_names and pn_id not in jid_names:
            jid_names[pn_id] = jid_names[lid_id]

    def label_for(jid_id: int | None) -> str:
        if not jid_id or jid_id <= 0:
            return "Unknown"
        canon = lid_to_pn.get(jid_id, jid_id)
        if jid_id in jid_names:
            return jid_names[jid_id]
        if canon in jid_names:
            return jid_names[canon]
        info = jid_info.get(canon) or jid_info.get(jid_id)
        if not info:
            return f"User #{jid_id}"
        user, raw = info["user"], info["raw"]
        if raw.endswith("@s.whatsapp.net") and user:
            return f"+{user}" if not user.startswith("+") else user
        if raw.endswith("@lid") and user:
            return f"LID:{user}"
        return user or raw or f"User #{jid_id}"

    # Build canonical chat mapping
    chat_cols = _get_cols(sc, "chat")
    hidden_expr = "COALESCE(c.hidden, 0)" if "hidden" in chat_cols else "0"
    archived_expr = "COALESCE(c.archived, 0)" if "archived" in chat_cols else "0"
    subject_expr = "c.subject" if "subject" in chat_cols else "NULL"
    sort_ts_expr = "COALESCE(c.sort_timestamp, 0)" if "sort_timestamp" in chat_cols else "0"

    chat_row_to_canon_jid: dict[int, str] = {}
    chats_meta: dict[str, dict[str, Any]] = {}

    for r in sc.execute(
        f"SELECT c._id AS chat_id, c.jid_row_id, {hidden_expr} AS hidden, {archived_expr} AS archived, {subject_expr} AS subject, {sort_ts_expr} AS sort_ts FROM chat c"
    ):
        jid_id = r["jid_row_id"]
        if not jid_id:
            continue
        canon_jid_id = lid_to_pn.get(jid_id, jid_id)
        info = jid_info.get(canon_jid_id) or jid_info.get(jid_id) or {"raw": "", "user": "", "type": 0}
        raw_jid = info["raw"]
        if raw_jid in ("-1", "", "status@broadcast"):
            continue
        chat_row_to_canon_jid[r["chat_id"]] = raw_jid
        is_grp = info["type"] == 1 or raw_jid.endswith("@g.us")
        is_news = info["type"] == 21 or raw_jid.endswith("@newsletter")
        name = (r["subject"] or "").strip() if is_grp else ""
        if not name:
            name = label_for(canon_jid_id)

        if raw_jid not in chats_meta:
            chats_meta[raw_jid] = {
                "canon_jid": raw_jid,
                "name": name,
                "is_group": 1 if is_grp else 0,
                "is_newsletter": 1 if is_news else 0,
                "is_hidden": 1 if r["hidden"] else 0,
                "is_archived": 1 if r["archived"] else 0,
                "sort_ts": int(r["sort_ts"] or 0),
            }
        else:
            ex = chats_meta[raw_jid]
            ex["is_hidden"] = min(ex["is_hidden"], 1 if r["hidden"] else 0)
            ex["is_archived"] = max(ex["is_archived"], 1 if r["archived"] else 0)
            ex["sort_ts"] = max(ex["sort_ts"], int(r["sort_ts"] or 0))

    # Auxiliary lookups
    revoked_map: dict[int, tuple[str | None, int | None]] = {}
    if "message_revoked" in tables:
        mr_cols = _get_cols(sc, "message_revoked")
        adm_e = "admin_jid_row_id" if "admin_jid_row_id" in mr_cols else "NULL"
        ts_e = "revoke_timestamp" if "revoke_timestamp" in mr_cols else "NULL"
        for m_id, adm, rts in sc.execute(f"SELECT message_row_id, {adm_e}, {ts_e} FROM message_revoked"):
            revoked_map[m_id] = (label_for(adm) if adm else None, int(rts) if rts else None)

    edited_map: dict[int, int] = {}
    if "message_edit_info" in tables:
        for m_id, ets in sc.execute("SELECT message_row_id, edited_timestamp FROM message_edit_info"):
            if ets:
                edited_map[m_id] = int(ets)

    vo_set = {r[0] for r in sc.execute("SELECT message_row_id FROM message_view_once_media")} if "message_view_once_media" in tables else set()

    quotes_map: dict[int, str] = {}
    if "message_quoted" in tables:
        mq_cols = _get_cols(sc, "message_quoted")
        qt_e = "text_data" if "text_data" in mq_cols else "NULL"
        qm_e = "message_type" if "message_type" in mq_cols else "0"
        qs_e = "sender_jid_row_id" if "sender_jid_row_id" in mq_cols else "NULL"
        qf_e = "from_me" if "from_me" in mq_cols else "0"
        qk_e = "key_id" if "key_id" in mq_cols else "NULL"
        for m_id, qk, qf, qs, qm, qt in sc.execute(f"SELECT message_row_id, {qk_e}, {qf_e}, {qs_e}, {qm_e}, {qt_e} FROM message_quoted"):
            quotes_map[m_id] = json.dumps(
                {"k": qk, "f": bool(qf), "s": "You" if qf else label_for(qs), "t": int(qm or 0), "txt": (qt or "")[:180]},
                ensure_ascii=False, separators=(",", ":"),
            )

    reactions_map: dict[int, str] = {}
    if "message_add_on" in tables and "message_add_on_reaction" in tables:
        agg: dict[int, dict[tuple[str, bool], int]] = {}
        for pid, emo, fm in sc.execute(
            "SELECT ao.parent_message_row_id, ar.reaction, ao.from_me FROM message_add_on ao JOIN message_add_on_reaction ar ON ar.message_add_on_row_id = ao._id WHERE ar.reaction IS NOT NULL AND ar.reaction != ''"
        ):
            d = agg.setdefault(pid, {})
            key = (emo, bool(fm))
            d[key] = d.get(key, 0) + 1
        for pid, d in agg.items():
            merged_rx: dict[str, list[Any]] = {}
            for (emo, fm), cnt in d.items():
                if emo not in merged_rx:
                    merged_rx[emo] = [0, False]
                merged_rx[emo][0] += cnt
                if fm:
                    merged_rx[emo][1] = True
            reactions_map[pid] = json.dumps([{"e": e, "c": v[0], "me": v[1]} for e, v in merged_rx.items()], ensure_ascii=False, separators=(",", ":"))

    polls_map: dict[int, str] = {}
    if "message_poll_option" in tables:
        tmp_p: dict[int, list[dict[str, Any]]] = {}
        for m_id, oname, votes in sc.execute("SELECT message_row_id, option_name, vote_total FROM message_poll_option ORDER BY _id"):
            tmp_p.setdefault(m_id, []).append({"n": oname or "", "v": int(votes or 0)})
        for m_id, opts in tmp_p.items():
            polls_map[m_id] = json.dumps(opts, ensure_ascii=False, separators=(",", ":"))

    loc_map: dict[int, str] = {}
    if "message_location" in tables:
        for m_id, lat, lon, pname in sc.execute("SELECT message_row_id, latitude, longitude, place_name FROM message_location"):
            loc_map[m_id] = json.dumps({"lat": lat, "lon": lon, "name": pname or ""}, ensure_ascii=False, separators=(",", ":"))

    media_map: dict[int, dict[str, Any]] = {}
    if "message_media" in tables:
        mm_cols = _get_cols(sc, "message_media")
        cap_e = "media_caption" if "media_caption" in mm_cols else "NULL"
        tr_e = "raw_transcription_text" if "raw_transcription_text" in mm_cols else "NULL"
        dur_e = "media_duration" if "media_duration" in mm_cols else "0"
        w_e = "width" if "width" in mm_cols else "0"
        h_e = "height" if "height" in mm_cols else "0"
        hash_e = "file_hash" if "file_hash" in mm_cols else "NULL"
        name_e = "media_name" if "media_name" in mm_cols else "NULL"
        for row in sc.execute(
            f"SELECT message_row_id, file_path, file_size, mime_type, {dur_e} AS dur, {w_e} AS w, {h_e} AS h, {hash_e} AS fhash, {cap_e} AS cap, {tr_e} AS tr, {name_e} AS mname FROM message_media"
        ):
            rp = str(row["file_path"] or "").replace("\\", "/").lstrip("/")
            media_map[row["message_row_id"]] = {
                "path": rp or None,
                "name": row["mname"] or (rp.rsplit("/", 1)[-1] if rp else None),
                "mime": row["mime_type"] or None,
                "size": int(row["file_size"] or 0),
                "dur": int(row["dur"] or 0),
                "w": int(row["w"] or 0),
                "h": int(row["h"] or 0),
                "hash": row["fhash"] or None,
                "cap": row["cap"] or None,
                "tr": row["tr"] or None,
            }

    master = open_master(master_db)
    mc = master.cursor()

    for cm in chats_meta.values():
        mc.execute(
            """
            INSERT INTO chats (canon_jid, name, is_group, is_newsletter, is_hidden, is_archived, sort_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(canon_jid) DO UPDATE SET
                name = CASE WHEN excluded.name != '' AND excluded.name NOT LIKE '+%' AND excluded.name NOT LIKE 'LID:%' THEN excluded.name ELSE chats.name END,
                is_hidden = MIN(chats.is_hidden, excluded.is_hidden),
                is_archived = MAX(chats.is_archived, excluded.is_archived),
                sort_ts = MAX(chats.sort_ts, excluded.sort_ts)
            """,
            (cm["canon_jid"], cm["name"], cm["is_group"], cm["is_newsletter"], cm["is_hidden"], cm["is_archived"], cm["sort_ts"]),
        )

    msg_cols = _get_cols(sc, "message")
    star_e = "COALESCE(starred, 0)" if "starred" in msg_cols else "0"
    send_e = "sender_jid_row_id" if "sender_jid_row_id" in msg_cols else "0"
    kid_e = "key_id" if "key_id" in msg_cols else "NULL"

    existing_rows: dict[str, tuple[str | None, str | None, int, int]] = {}
    for e_uid, e_txt, e_cap, e_del, e_imp in mc.execute(
        "SELECT uid, text_data, caption, is_deleted, COALESCE(is_imported, 0) FROM messages"
    ).fetchall():
        existing_rows[str(e_uid)] = (e_txt, e_cap, int(e_del or 0), int(e_imp or 0))
    existing_uids = set(existing_rows.keys())
    existing_phone_uids = {u for u, v in existing_rows.items() if v[3] == 0}
    seen_uids: set[str] = set()
    inserted = 0
    preserved_deletes = 0
    edited_updated = 0
    revisions_saved = 0
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)

    for row in sc.execute(
        f"SELECT _id, chat_row_id, from_me, {kid_e} AS key_id, {send_e} AS sender_jid_row_id, timestamp, message_type, text_data, {star_e} AS starred FROM message"
    ):
        if (inserted + preserved_deletes) > 0 and (inserted + preserved_deletes) % 100000 == 0:
            print(f"  [merge] processed {inserted + preserved_deletes:,} messages ...", flush=True)
        canon_jid = chat_row_to_canon_jid.get(row["chat_row_id"])
        ts = int(row["timestamp"] or 0)
        if not canon_jid or ts <= 0:
            continue
        mid = int(row["_id"])
        from_me = bool(row["from_me"])
        uid = make_msg_uid(canon_jid, row["key_id"], from_me, ts, mid)
        seen_uids.add(uid)

        mtype = int(row["message_type"] if row["message_type"] is not None else 0)
        is_del = 1 if (mtype in (15, 64) or mid in revoked_map) else 0
        rev = revoked_map.get(mid)
        del_by, del_at = rev if rev else (None, None)
        mm = media_map.get(mid) or {}
        cm = chats_meta[canon_jid]
        sender_name = None if (from_me or not cm["is_group"]) else label_for(row["sender_jid_row_id"])
        fp = make_msg_fingerprint(ts, "You" if from_me else (sender_name or cm["name"]), row["text_data"] or mm.get("cap") or "")

        if uid not in existing_uids:
            mc.execute(
                """
                INSERT OR IGNORE INTO messages (
                    uid, canon_jid, key_id, ts, from_me, sender_name, msg_type, text_data,
                    caption, transcription, starred, is_deleted, deleted_in_live_wa, deleted_by,
                    deleted_at, edited_at, is_view_once, is_imported, quote_json, reactions_json,
                    poll_json, loc_json, media_path, media_name, media_mime, media_size,
                    media_dur, media_w, media_h, media_hash, fingerprint, source_tag,
                    source_device, delete_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid, canon_jid, row["key_id"], ts, 1 if from_me else 0, sender_name, mtype,
                    row["text_data"], mm.get("cap"), mm.get("tr"), 1 if row["starred"] else 0,
                    is_del, is_del, del_by, del_at, edited_map.get(mid), 1 if mid in vo_set else 0,
                    quotes_map.get(mid), reactions_map.get(mid), polls_map.get(mid), loc_map.get(mid),
                    mm.get("path"), mm.get("name"), mm.get("mime"), mm.get("size", 0),
                    mm.get("dur", 0), mm.get("w", 0), mm.get("h", 0), mm.get("hash"), fp, source_tag,
                    source_device, "revoked" if is_del else None,
                ),
            )
            existing_uids.add(uid)
            existing_rows[uid] = (row["text_data"], mm.get("cap"), is_del, 0)
            inserted += mc.rowcount
        else:
            old_txt, old_cap, _old_del, _old_imp = existing_rows.get(uid, (None, None, 0, 0))
            inc_txt = row["text_data"]
            inc_cap = mm.get("cap")
            inc_edited = edited_map.get(mid)
            # If incoming message is NOT revoked/wiped and text/caption changed -> save OLD in message_revisions and show NEW!
            if not is_del and ((inc_txt and inc_txt != (old_txt or "")) or (inc_cap and inc_cap != (old_cap or ""))):
                if old_txt or old_cap:
                    dup_rev = mc.execute(
                        "SELECT 1 FROM message_revisions WHERE uid = ? AND COALESCE(text_data,'') = ? AND COALESCE(caption,'') = ? LIMIT 1",
                        (uid, old_txt or "", old_cap or ""),
                    ).fetchone()
                    if not dup_rev:
                        mc.execute(
                            "INSERT INTO message_revisions (uid, captured_at, source_tag, text_data, caption) VALUES (?, ?, ?, ?, ?)",
                            (uid, now_ms, source_tag, old_txt, old_cap),
                        )
                        revisions_saved += 1
                mc.execute(
                    """
                    UPDATE messages SET
                        text_data = COALESCE(?, text_data),
                        caption = COALESCE(?, caption),
                        edited_at = COALESCE(?, edited_at, ?),
                        reactions_json = COALESCE(?, reactions_json),
                        starred = MAX(starred, ?),
                        sender_name = COALESCE(?, sender_name)
                    WHERE uid = ?
                    """,
                    (
                        inc_txt, inc_cap, inc_edited, now_ms, reactions_map.get(mid),
                        1 if row["starred"] else 0, sender_name, uid,
                    ),
                )
                existing_rows[uid] = (inc_txt or old_txt, inc_cap or old_cap, 0, 0)
                edited_updated += 1
            else:
                # Anti-delete non-destructive update: NEVER wipe existing text_data or media_path!
                mc.execute(
                    """
                    UPDATE messages SET
                        deleted_in_live_wa = CASE WHEN ? = 1 THEN 1 ELSE deleted_in_live_wa END,
                        delete_reason = CASE WHEN ? = 1 THEN COALESCE(delete_reason, 'revoked') ELSE delete_reason END,
                        deleted_by = COALESCE(deleted_by, ?),
                        deleted_at = COALESCE(deleted_at, ?),
                        edited_at = COALESCE(?, edited_at),
                        reactions_json = COALESCE(?, reactions_json),
                        starred = MAX(starred, ?),
                        sender_name = COALESCE(?, sender_name)
                    WHERE uid = ?
                    """,
                    (
                        is_del, is_del, del_by, del_at, inc_edited, reactions_map.get(mid),
                        1 if row["starred"] else 0, sender_name, uid,
                    ),
                )
            if is_del:
                preserved_deletes += 1

    # Guarded vanished detection: block false-deletes when merging an older backup or different phone!
    vanished_marked = 0
    vanished_skipped_guard = False
    if mark_vanished_as_deleted and existing_uids:
        is_older = (
            preview_info.get("masterMaxTs", 0) > 0
            and preview_info.get("incomingMaxTs", 0) > 0
            and preview_info["incomingMaxTs"] < preview_info["masterMaxTs"]
        )
        unsafe_diff_phone = preview_info.get("samePhoneWarning", False) and not force_same_phone
        if is_older or unsafe_diff_phone:
            vanished_skipped_guard = True
            print(
                f"  [GUARD] Skipped vanished-delete marking to prevent false deletes: {preview_info.get('warningReasons')}",
                flush=True,
            )
        else:
            vanished = existing_phone_uids - seen_uids
            for v_uid in vanished:
                mc.execute(
                    """
                    UPDATE messages
                    SET deleted_in_live_wa = 1,
                        delete_reason = COALESCE(delete_reason, 'vanished')
                    WHERE uid = ? AND is_imported = 0 AND deleted_in_live_wa = 0
                    """,
                    (v_uid,),
                )
                vanished_marked += mc.rowcount

    # Merge call logs
    calls_added = 0
    if "call_log" in tables:
        cl_cols = _get_cols(sc, "call_log")
        vid_e = "COALESCE(video_call, 0)" if "video_call" in cl_cols else "0"
        dur_e = "COALESCE(duration, 0)" if "duration" in cl_cols else "0"
        res_e = "COALESCE(call_result, 0)" if "call_result" in cl_cols else "0"
        grp_e = "group_jid_row_id" if "group_jid_row_id" in cl_cols else "NULL"
        cid_e = "call_id" if "call_id" in cl_cols else "CAST(_id AS TEXT)"
        for call_id, jrow, fm, ts_v, is_v, dur_v, res_v, grp_j in sc.execute(
            f"SELECT {cid_e}, jid_row_id, from_me, timestamp, {vid_e}, {dur_e}, {res_e}, {grp_e} FROM call_log WHERE timestamp > 0"
        ):
            t_jid = grp_j if grp_j else jrow
            canon_t = lid_to_pn.get(t_jid, t_jid) if t_jid else None
            c_raw = (jid_info.get(canon_t, {}) or {}).get("raw") if canon_t else None
            cname = chats_meta[c_raw]["name"] if (c_raw and c_raw in chats_meta) else label_for(canon_t)
            c_uid = hashlib.sha256(f"{call_id}|{ts_v}|{c_raw}".encode("utf-8")).hexdigest()[:24]
            mc.execute(
                """
                INSERT OR IGNORE INTO calls (call_uid, canon_jid, name, ts, from_me, video, duration, result, is_group)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (c_uid, c_raw, cname, int(ts_v), 1 if fm else 0, 1 if is_v else 0, int(dur_v), int(res_v), 1 if grp_j else 0),
            )
            calls_added += mc.rowcount

    master.commit()
    master.close()
    src.close()
    return {
        "inserted_messages": inserted,
        "edited_updated": edited_updated,
        "revisions_saved": revisions_saved,
        "preserved_revokes": preserved_deletes,
        "vanished_preserved": vanished_marked,
        "vanished_skipped_guard": vanished_skipped_guard,
        "same_phone_warning": preview_info.get("samePhoneWarning", False),
        "calls_added": calls_added,
    }


def _build_parsed_content_sigs(parsed: list[Any]) -> set[tuple[int, str]]:
    sigs: set[tuple[int, str]] = set()
    for pm in parsed:
        body = (pm.text or "").strip()
        if not body and pm.attached_file:
            body = "media:" + Path(str(pm.attached_file).replace("\\", "/")).name.strip().lower()
        else:
            body = re.sub(r"\s+", " ", body.lower())[:60]
        if body:
            sigs.add((int(pm.ts_ms or 0) // 60000, body))
    return sigs


def _smart_match_zip_chat(
    cur: sqlite3.Cursor,
    resolved_chat: str,
    parsed: list[Any],
    vcf_path: Path | None,
    my_name: str,
    my_phone: str | None,
    explicit_chat: bool,
) -> tuple[tuple[str, str, int] | None, str, dict[str, Any] | None]:
    """
    4-tier chat matcher preventing split duplicate chats:
      1. Exact JID / phone digits / contacts.vcf / chat name on `resolved_chat`
      2. If auto-detected: unique/top non-me sender name inside `.txt` (e.g. 'Friend Real Name' inside 'Friend Export.zip')
      3. Content + timestamp overlap against existing chats (`>= 60%` & `>= 10` shared auto-merges; `>= 20%` surfaces hint!)
    """
    hit = _find_matching_chat(cur, resolved_chat, vcf_path=vcf_path)
    if hit:
        return hit, "target", None
    if explicit_chat:
        return None, "explicit_new", None

    # Tier 2: Check inner non-me sender names directly against existing chats & VCF
    seen_s: set[str] = set()
    for pm in parsed:
        if pm.is_system:
            continue
        sn = (pm.sender or "").strip()
        if not sn or sn.lower() in seen_s or is_sender_me(sn, my_name=my_name, my_phone=my_phone):
            continue
        seen_s.add(sn.lower())
        if len(seen_s) > 4:
            break
        s_hit = _find_matching_chat(cur, sn, vcf_path=vcf_path)
        if s_hit:
            return s_hit, f"sender:{sn}", None

    # Tier 3: Message timestamp + text content overlap (catches renamed exports like 'Friend (Old Export).zip')
    from .import_recheck import find_overlap_candidates_for_messages

    sigs = _build_parsed_content_sigs(parsed)
    cands = find_overlap_candidates_for_messages(cur, sigs, min_shared=10, min_ratio=0.20, limit=1)
    if cands:
        top = cands[0]
        if top["overlapPct"] >= 60.0 and top["sharedCount"] >= 10:
            return (top["jid"], top["name"], 1 if top["isGroup"] else 0), f"overlap:{top['overlapPct']}%", top
        return None, "overlap_hint", top

    return None, "new", None


def preview_zip_import(
    master_db: Path,
    zip_or_txt: Path,
    chat_name_or_jid: str | None = None,
    my_name: str = "You",
    my_phone: str | None = None,
) -> dict[str, Any]:
    """Read-only preview of a WhatsApp .zip / nested .zip / _chat.txt import (auto-detects & overlap-matches target chat)."""
    parsed, meta = inspect_zip_or_txt(zip_or_txt)
    explicit_chat = (chat_name_or_jid or "").strip()
    resolved_chat = explicit_chat or infer_chat_target_from_messages(
        parsed,
        source_filename=zip_or_txt.name,
        my_name=my_name,
        my_phone=my_phone,
    )
    auto_detected = not bool(explicit_chat)

    matched = None
    match_reason = "new"
    overlap_hint = None
    is_grp_match = 0
    fps: set[str] = set()
    dir_keys: set[tuple[int, int, str]] = set()
    grp_keys: set[tuple[int, int, str, str]] = set()
    vcf_cand = master_db.parent / "contacts.vcf"
    if master_db.is_file():
        con = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
        cur = con.cursor()
        matched, match_reason, overlap_hint = _smart_match_zip_chat(
            cur,
            resolved_chat,
            parsed,
            vcf_cand if vcf_cand.is_file() else None,
            my_name=my_name,
            my_phone=my_phone,
            explicit_chat=bool(explicit_chat),
        )
        if matched:
            is_grp_match = matched[2]
            fps, dir_keys, grp_keys = _load_existing_chat_dedup_sets(cur, matched[0], is_grp_match)
        con.close()

    new_cnt = 0
    dup_cnt = 0
    from_me_cnt = 0
    for pm in parsed:
        from_me = 1 if is_sender_me(pm.sender, my_name=my_name, my_phone=my_phone) else 0
        from_me_cnt += from_me
        fp = make_msg_fingerprint(pm.ts_ms, "You" if from_me else pm.sender, pm.text)
        if _is_duplicate_zip_msg(pm.ts_ms, from_me, pm.sender, pm.text, pm.attached_file, fp, is_grp_match, fps, dir_keys, grp_keys):
            dup_cnt += 1
        else:
            new_cnt += 1

    return {
        "file": str(zip_or_txt),
        "parsedCount": len(parsed),
        "fromMeCount": from_me_cnt,
        "mediaCount": meta["mediaReferencedCount"],
        "mediaMatchedCount": meta["mediaMatchedCount"],
        "mediaMissingCount": meta["mediaMissingCount"],
        "nestedZipCount": meta["nestedZipCount"],
        "txtSource": meta["txtSource"],
        "archiveType": meta["archiveType"],
        "newCount": new_cnt,
        "duplicateCount": dup_cnt,
        "matchedExisting": matched is not None,
        "matchedJid": matched[0] if matched else None,
        "matchedName": matched[1] if matched else resolved_chat,
        "matchReason": match_reason,
        "overlapHint": overlap_hint,
        "autoDetectedChat": auto_detected,
        "sendersFound": count_senders(parsed),
    }


def merge_zip_export(
    master_db: Path,
    zip_or_txt: Path,
    media_dir: Path,
    chat_name_or_jid: str | None = None,
    my_name: str = "You",
    extras_zip_dir: Path | None = None,
    my_phone: str | None = None,
) -> dict[str, Any]:
    """Import a WhatsApp Export .zip / nested .zip / .txt into master_vault.sqlite (smart overlap match + disk dedup guard)."""
    explicit_chat = (chat_name_or_jid or "").strip()
    pre_parsed, _pre_meta = inspect_zip_or_txt(zip_or_txt)
    pre_target = explicit_chat or infer_chat_target_from_messages(
        pre_parsed,
        source_filename=zip_or_txt.name,
        my_name=my_name,
        my_phone=my_phone,
    )
    vcf_cand = master_db.parent / "contacts.vcf"

    # Pre-check match & dedup BEFORE extracting gigabytes to disk so re-importing the same zip writes 0 redundant bytes!
    pre_hit = None
    pre_reason = "new"
    pre_new = len(pre_parsed)
    pre_dup = 0
    if master_db.is_file():
        ro = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
        rc = ro.cursor()
        pre_hit, pre_reason, _oh = _smart_match_zip_chat(
            rc,
            pre_target,
            pre_parsed,
            vcf_cand if vcf_cand.is_file() else None,
            my_name=my_name,
            my_phone=my_phone,
            explicit_chat=bool(explicit_chat),
        )
        if pre_hit:
            fps0, dk0, gk0 = _load_existing_chat_dedup_sets(rc, pre_hit[0], pre_hit[2])
            pre_new = 0
            for pm in pre_parsed:
                fm0 = 1 if is_sender_me(pm.sender, my_name=my_name, my_phone=my_phone) else 0
                fp0 = make_msg_fingerprint(pm.ts_ms, "You" if fm0 else pm.sender, pm.text)
                if _is_duplicate_zip_msg(pm.ts_ms, fm0, pm.sender, pm.text, pm.attached_file, fp0, pre_hit[2], fps0, dk0, gk0):
                    pre_dup += 1
                else:
                    pre_new += 1
        ro.close()

    if pre_hit and pre_new == 0 and len(pre_parsed) > 0:
        return {
            "added": 0,
            "skipped_duplicates": pre_dup,
            "canon_jid": pre_hit[0],
            "chat_name": pre_hit[1],
            "matched_existing": True,
            "match_reason": pre_reason,
            "media_extracted": 0,
            "skipped_disk_duplicate": True,
        }

    target_chat = pre_hit[1] if pre_hit else pre_target
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", target_chat)[:40] or "imported_chat"
    parsed, attached_map = extract_zip_export(
        zip_or_txt,
        media_dir,
        slug,
        extras_zip_dir=extras_zip_dir,
        save_original_zip=True,
    )

    snapshot_before_merge(master_db)
    master = open_master(master_db)
    mc = master.cursor()

    hit, match_reason, _oh2 = _smart_match_zip_chat(
        mc,
        pre_target,
        parsed,
        vcf_cand if vcf_cand.is_file() else None,
        my_name=my_name,
        my_phone=my_phone,
        explicit_chat=bool(explicit_chat),
    )
    if hit:
        canon_jid, chat_name, is_grp_match = hit
    else:
        digits = normalize_phone_digits(pre_target)
        canon_jid = f"{digits}@s.whatsapp.net" if len(digits) >= 10 else f"imported_{slug}@local"
        chat_name = pre_target
        is_grp_match = 0
        mc.execute(
            "INSERT INTO chats (canon_jid, name, is_group, is_hidden, sort_ts) VALUES (?, ?, 0, 0, ?)",
            (canon_jid, chat_name, parsed[-1].ts_ms if parsed else 0),
        )

    # Create import_batches record so Viewer Chat Profile shows date, source zip, & editable Mark N
    existing_batches = int(
        mc.execute("SELECT COUNT(*) FROM import_batches WHERE canon_jid = ?", (canon_jid,)).fetchone()[0]
    )
    mark_label = f"Mark {existing_batches + 1}"
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    mc.execute(
        """
        INSERT INTO import_batches (canon_jid, source_file, imported_at, mark_label, msg_count, media_count, min_ts, max_ts)
        VALUES (?, ?, ?, ?, 0, 0, NULL, NULL)
        """,
        (canon_jid, zip_or_txt.name, now_ms, mark_label),
    )
    batch_id = int(mc.lastrowid)

    fps, dir_keys, grp_keys = _load_existing_chat_dedup_sets(mc, canon_jid, is_grp_match)
    added = 0
    skipped_dup = 0
    media_rows_added = 0
    min_added_ts: int | None = None
    max_added_ts: int | None = None

    for idx, pm in enumerate(parsed):
        from_me = 1 if is_sender_me(pm.sender, my_name=my_name, my_phone=my_phone) else 0
        fp = make_msg_fingerprint(pm.ts_ms, "You" if from_me else pm.sender, pm.text)
        if _is_duplicate_zip_msg(pm.ts_ms, from_me, pm.sender, pm.text, pm.attached_file, fp, is_grp_match, fps, dir_keys, grp_keys):
            skipped_dup += 1
            continue

        att_info = attached_map.get(pm.attached_file) if pm.attached_file else None
        if isinstance(att_info, tuple):
            rel_media, media_sz, media_mime = att_info
        else:
            rel_media = att_info
            media_sz = 0
            _mt, media_mime = infer_msg_type_and_mime(rel_media) if rel_media else (0, None)

        uid = hashlib.sha256(f"zip|{canon_jid}|{fp}|{idx}".encode("utf-8")).hexdigest()[:28]
        if pm.is_system:
            mtype = 7
        elif pm.is_deleted:
            mtype = 15
        elif rel_media:
            mtype, _guess_m = infer_msg_type_and_mime(rel_media)
            if mtype == 0:
                mtype = 1
        else:
            mtype = 0

        mc.execute(
            """
            INSERT INTO messages (
                uid, canon_jid, ts, from_me, sender_name, msg_type, text_data,
                is_deleted, edited_at, is_imported, media_path, media_name,
                media_mime, media_size, fingerprint, source_tag, source_device,
                delete_reason, import_batch_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, 'zip_import', ?, ?)
            """,
            (
                uid, canon_jid, pm.ts_ms, from_me,
                None if (from_me or pm.is_system) else pm.sender,
                mtype, pm.text or None, 1 if pm.is_deleted else 0,
                pm.ts_ms if pm.is_edited else None,
                rel_media, pm.attached_file, media_mime, int(media_sz or 0),
                fp, f"zip:{zip_or_txt.name}",
                "revoked" if pm.is_deleted else None,
                batch_id,
            ),
        )
        added += 1
        if rel_media:
            media_rows_added += 1
        if pm.ts_ms:
            min_added_ts = pm.ts_ms if min_added_ts is None else min(min_added_ts, pm.ts_ms)
            max_added_ts = pm.ts_ms if max_added_ts is None else max(max_added_ts, pm.ts_ms)

    if added == 0:
        mc.execute("DELETE FROM import_batches WHERE batch_id = ?", (batch_id,))
    else:
        mc.execute(
            "UPDATE import_batches SET msg_count = ?, media_count = ?, min_ts = ?, max_ts = ? WHERE batch_id = ?",
            (added, media_rows_added, min_added_ts, max_added_ts, batch_id),
        )

    if parsed:
        mc.execute("UPDATE chats SET sort_ts = MAX(sort_ts, ?) WHERE canon_jid = ?", (parsed[-1].ts_ms, canon_jid))

    master.commit()
    master.close()
    return {
        "added": added,
        "skipped_duplicates": skipped_dup,
        "canon_jid": canon_jid,
        "chat_name": chat_name,
        "matched_existing": hit is not None,
        "match_reason": match_reason,
        "media_extracted": len(attached_map),
        "batch_id": batch_id if added > 0 else None,
        "mark": mark_label if added > 0 else None,
    }
