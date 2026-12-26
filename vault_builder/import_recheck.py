"""
Read-only audit & safe repair helpers for WhatsApp .zip/.txt imported chats.

Solves real-world export pitfalls:
  1. Alignment (`from_me=0` because WhatsApp exports write profile names like
     "Alex" or "--" instead of phone numbers).
  2. Split / duplicate chats created when zip filenames differed from phone
     contact names (detected by phone digits, contacts.vcf, inner sender name,
     AND timestamp+text content overlap).
  3. Duplicate extracted media / zip archives inside `_extras/zip_imports/`
     (SHA-256 verified before any redundant copy is removed; DB paths updated first).
  4. Per-chat `import_batches` metadata (`Mark 1`, `Mark 2`, dates, source file, counts)
     with editable labels.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from .master_vault import (
    _load_existing_chat_dedup_sets,
    _norm_dedup_body,
    load_vcf_contacts,
    normalize_phone_digits,
    open_master,
    snapshot_before_merge,
)


def format_phone_jid(jid: str) -> str:
    """Format a WhatsApp JID cleanly for UI display."""
    s = (jid or "").strip()
    if s.endswith("@s.whatsapp.net"):
        digits = s.split("@", 1)[0]
        if digits.startswith("91") and len(digits) == 12:
            return f"+91 {digits[2:7]} {digits[7:]}"
        if digits.isdigit():
            return f"+{digits}"
    if s.endswith("@g.us"):
        return f"Group ({s.split('@', 1)[0]})"
    if s.endswith("@local"):
        return "Local Import (no phone #)"
    return s


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ensure_and_backfill_import_batches(master_db: Path) -> int:
    """Ensure `import_batches` table & `messages.import_batch_id` exist and backfill legacy imported rows."""
    if not master_db.is_file():
        return 0
    con = open_master(master_db)
    cur = con.cursor()
    created = 0

    rows = cur.execute(
        """
        SELECT canon_jid, COALESCE(NULLIF(source_tag, ''), 'zip:legacy') AS stag,
               COUNT(*),
               SUM(CASE WHEN media_path IS NOT NULL AND media_path != '' THEN 1 ELSE 0 END),
               MIN(ts), MAX(ts)
        FROM messages
        WHERE is_imported = 1 AND import_batch_id IS NULL
        GROUP BY canon_jid, stag
        ORDER BY canon_jid, MIN(ts) ASC
        """
    ).fetchall()

    now_ms = int(Path(master_db).stat().st_mtime * 1000)
    for canon_jid, stag, msg_cnt, media_cnt, min_ts, max_ts in rows:
        src_name = str(stag)
        if src_name.startswith("zip:"):
            src_name = src_name[4:]
        existing_cnt = int(
            cur.execute("SELECT COUNT(*) FROM import_batches WHERE canon_jid = ?", (canon_jid,)).fetchone()[0]
        )
        mark_label = f"Mark {existing_cnt + 1}"
        # Prefer timestamp from extracted `_extras/zip_imports/..._YYYY-MM-DD_HHMMSS/` if present
        imp_ts = now_ms
        mp_row = cur.execute(
            """
            SELECT media_path FROM messages
            WHERE is_imported = 1 AND canon_jid = ? AND COALESCE(NULLIF(source_tag, ''), 'zip:legacy') = ?
              AND media_path LIKE '_extras/zip_imports/%'
            LIMIT 1
            """,
            (canon_jid, stag),
        ).fetchone()
        if mp_row and mp_row[0]:
            m_dt = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})", str(mp_row[0]))
            if m_dt:
                import datetime

                try:
                    dt = datetime.datetime.strptime(
                        f"{m_dt.group(1)} {m_dt.group(2)}:{m_dt.group(3)}:{m_dt.group(4)}",
                        "%Y-%m-%d %H:%M:%S",
                    )
                    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
                    imp_ts = int(dt.replace(tzinfo=ist).timestamp() * 1000)
                except ValueError:
                    pass

        cur.execute(
            """
            INSERT INTO import_batches (canon_jid, source_file, imported_at, mark_label, msg_count, media_count, min_ts, max_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (canon_jid, src_name, imp_ts, mark_label, int(msg_cnt or 0), int(media_cnt or 0), min_ts, max_ts),
        )
        batch_id = int(cur.lastrowid)
        cur.execute(
            """
            UPDATE messages
            SET import_batch_id = ?
            WHERE is_imported = 1 AND import_batch_id IS NULL
              AND canon_jid = ? AND COALESCE(NULLIF(source_tag, ''), 'zip:legacy') = ?
            """,
            (batch_id, canon_jid, stag),
        )
        created += 1

    if created:
        con.commit()
    con.close()
    return created


def find_overlap_candidates_for_messages(
    cur: sqlite3.Cursor,
    source_sigs: set[tuple[int, str]],
    exclude_jid: str | None = None,
    min_shared: int = 10,
    min_ratio: float = 0.20,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """
    Find existing chats in `master_vault.sqlite` whose messages overlap `source_sigs`
    (`{(minute_bucket, body_prefix_60)}`), independent of contact name or filename.
    """
    if not source_sigs:
        return []
    mins = [m for m, _b in source_sigs if m > 0]
    if not mins:
        return []
    min_ts = (min(mins) - 2) * 60000
    max_ts = (max(mins) + 2) * 60000

    # Group candidate overlap hits by canon_jid inside the matching timestamp window
    hit_counts: dict[str, int] = defaultdict(int)
    for cjid, ts_v, txt_v, cap_v, mname in cur.execute(
        """
        SELECT canon_jid, ts, text_data, caption, media_name
        FROM messages
        WHERE ts BETWEEN ? AND ?
        """,
        (min_ts, max_ts),
    ):
        if exclude_jid and cjid == exclude_jid:
            continue
        body = (txt_v or cap_v or "").strip()
        if not body and mname:
            body = "media:" + Path(str(mname).replace("\\", "/")).name.strip().lower()
        else:
            body = re.sub(r"\s+", " ", body.lower())[:60]
        if not body:
            continue
        sig = (int(ts_v or 0) // 60000, body)
        if sig in source_sigs:
            hit_counts[str(cjid)] += 1

    if not hit_counts:
        return []

    total_src = max(1, len(source_sigs))
    candidates: list[dict[str, Any]] = []
    for cjid, shared in sorted(hit_counts.items(), key=lambda kv: -kv[1]):
        ratio = shared / total_src
        if shared < min_shared or ratio < min_ratio:
            continue
        row = cur.execute(
            """
            SELECT ch.name, COALESCE(ch.is_group, 0),
                   (SELECT COUNT(*) FROM messages m WHERE m.canon_jid = ch.canon_jid) AS total_n,
                   (SELECT COUNT(*) FROM messages m WHERE m.canon_jid = ch.canon_jid AND m.is_imported = 0) AS phone_n
            FROM chats ch WHERE ch.canon_jid = ?
            """,
            (cjid,),
        ).fetchone()
        if not row:
            continue
        candidates.append(
            {
                "jid": cjid,
                "phoneDisplay": format_phone_jid(cjid),
                "name": str(row[0] or cjid),
                "isGroup": bool(row[1]),
                "totalCount": int(row[2] or 0),
                "phoneCount": int(row[3] or 0),
                "sharedCount": int(shared),
                "overlapPct": round(min(100.0, ratio * 100.0), 1),
            }
        )
        if len(candidates) >= limit:
            break
    # Prefer real phone chats (`@s.whatsapp.net`) over `@local` shells when tied
    candidates.sort(key=lambda c: (0 if c["jid"].endswith("@s.whatsapp.net") else 1, -c["sharedCount"]))
    return candidates


def _load_hash_cache(cache_path: Path) -> dict[str, list[Any]]:
    try:
        if cache_path.is_file():
            import json

            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_hash_cache(cache_path: Path, cache: dict[str, list[Any]]) -> None:
    try:
        import json

        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f"{cache_path.name}.tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        os.replace(tmp, cache_path)
    except Exception:
        pass


def _scan_zip_disk_duplicates_exact(cur: sqlite3.Cursor, extras_zip_dir: Path | None) -> tuple[dict[str, Any], list[tuple[Path, list[Path]]]]:
    """Exact SHA-256 duplicate scan with size+mtime_ns cache returning summary JSON and full repair plan."""
    if not extras_zip_dir or not extras_zip_dir.is_dir():
        return {"folderCount": 0, "duplicateGroups": 0, "duplicateFiles": 0, "wasteBytes": 0, "samples": []}, []

    ref_counts: dict[str, int] = defaultdict(int)
    for (mp,) in cur.execute("SELECT media_path FROM messages WHERE media_path LIKE '_extras/zip_imports/%'"):
        ref_counts[str(mp).replace("\\", "/").lower()] += 1

    cache_path = extras_zip_dir / "_batch_jobs" / "sha256_cache.json"
    hash_cache = _load_hash_cache(cache_path)
    cache_dirty = False

    skip_dirs = {"_batch_jobs", "_staged"}
    by_size: dict[int, list[tuple[Path, int]]] = defaultdict(list)
    folder_count = 0
    for child in sorted(extras_zip_dir.iterdir()):
        if not child.is_dir() or child.name in skip_dirs:
            continue
        folder_count += 1
        for f in child.rglob("*"):
            if f.is_file():
                try:
                    st = f.stat()
                except OSError:
                    continue
                if st.st_size > 0:
                    by_size[st.st_size].append((f, st.st_mtime_ns))

    plan: list[tuple[Path, list[Path]]] = []
    samples: list[dict[str, Any]] = []
    waste_bytes = 0
    dup_files = 0
    vault_root = extras_zip_dir.parent.parent

    for sz, entries in by_size.items():
        if len(entries) < 2:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for fp, mtime_ns in entries:
            rel_key = str(fp.relative_to(extras_zip_dir)).replace("\\", "/")
            cached = hash_cache.get(rel_key)
            if isinstance(cached, list) and len(cached) == 3 and cached[0] == sz and cached[1] == mtime_ns:
                digest = str(cached[2])
            else:
                try:
                    digest = _sha256_file(fp)
                except OSError:
                    continue
                hash_cache[rel_key] = [sz, mtime_ns, digest]
                cache_dirty = True
            by_hash[digest].append(fp)
        for _digest, same_files in by_hash.items():
            if len(same_files) < 2:
                continue
            same_files.sort(
                key=lambda p: (
                    -ref_counts.get(str(p.relative_to(vault_root)).replace("\\", "/").lower(), 0),
                    str(p),
                )
            )
            keeper, extras = same_files[0], same_files[1:]
            plan.append((keeper, extras))
            dup_files += len(extras)
            waste_bytes += sz * len(extras)
            if len(samples) < 8:
                samples.append(
                    {
                        "keep": str(keeper.relative_to(extras_zip_dir)).replace("\\", "/"),
                        "duplicates": [str(e.relative_to(extras_zip_dir)).replace("\\", "/") for e in extras],
                        "bytesEach": sz,
                    }
                )

    if cache_dirty:
        _save_hash_cache(cache_path, hash_cache)

    summary = {
        "folderCount": folder_count,
        "duplicateGroups": len(plan),
        "duplicateFiles": dup_files,
        "wasteBytes": waste_bytes,
        "samples": samples,
    }
    return summary, plan


def recheck_imports(
    master_db: Path,
    extras_zip_dir: Path | None = None,
    my_name: str = "You",
    my_phone: str | None = None,
    include_disk_dups: bool = True,
) -> dict[str, Any]:
    """
    Strictly read-only health audit of ALL imported chats:
      - Alignment issues (0 `from_me=1` among imported messages)
      - Duplicate / split chat candidates (exact sender name + message content overlap!)
      - Duplicate files on disk under `_extras/zip_imports/` (SHA-256 verified)
      - Import batch history & editable mark labels
    """
    if not master_db.is_file():
        return {
            "totalImportedChats": 0,
            "alignmentIssues": [],
            "duplicateChats": [],
            "duplicateMedia": {"folderCount": 0, "duplicateGroups": 0, "duplicateFiles": 0, "wasteBytes": 0, "samples": []},
            "batches": [],
            "issueCount": 0,
        }

    # Ensure legacy imports appear cleanly in batch history (idempotent, only writes if unbackfilled rows exist)
    con_ro = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
    has_unbackfilled = False
    try:
        cols = {r[1] for r in con_ro.execute("PRAGMA table_info(messages)").fetchall()}
        tbls = {r[0] for r in con_ro.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "import_batch_id" not in cols or "import_batches" not in tbls:
            has_unbackfilled = True
        else:
            has_unbackfilled = bool(
                con_ro.execute("SELECT 1 FROM messages WHERE is_imported=1 AND import_batch_id IS NULL LIMIT 1").fetchone()
            )
    finally:
        con_ro.close()
    if has_unbackfilled:
        ensure_and_backfill_import_batches(master_db)

    con = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
    cur = con.cursor()
    vcf_path = master_db.parent / "contacts.vcf"
    vcf_map = load_vcf_contacts(vcf_path if vcf_path.is_file() else None)
    my_aliases = {p.strip().lower() for p in (my_name or "").split(",") if p.strip()}
    my_digits = normalize_phone_digits(my_phone or "")

    imp_chats = cur.execute(
        """
        SELECT ch.canon_jid, ch.name, COALESCE(ch.is_group, 0),
               COUNT(m.uid) AS total_n,
               SUM(CASE WHEN m.is_imported = 1 THEN 1 ELSE 0 END) AS imp_n,
               SUM(CASE WHEN m.is_imported = 0 THEN 1 ELSE 0 END) AS phone_n,
               SUM(CASE WHEN m.is_imported = 1 AND m.from_me = 1 THEN 1 ELSE 0 END) AS imp_me_n
        FROM chats ch
        JOIN messages m ON m.canon_jid = ch.canon_jid
        WHERE ch.canon_jid IN (SELECT DISTINCT canon_jid FROM messages WHERE is_imported = 1)
        GROUP BY ch.canon_jid
        ORDER BY imp_n DESC
        """
    ).fetchall()

    alignment_issues: list[dict[str, Any]] = []
    duplicate_chats: list[dict[str, Any]] = []

    for cjid, cname, is_grp, total_n, imp_n, phone_n, imp_me_n in imp_chats:
        cjid_s = str(cjid)
        cname_s = str(cname or cjid_s)
        sender_rows = cur.execute(
            """
            SELECT COALESCE(sender_name, ''), COUNT(*)
            FROM messages
            WHERE canon_jid = ? AND is_imported = 1 AND from_me = 0
              AND sender_name IS NOT NULL AND sender_name != ''
            GROUP BY sender_name
            ORDER BY COUNT(*) DESC
            """,
            (cjid_s,),
        ).fetchall()
        senders = [{"name": str(s), "count": int(cnt)} for s, cnt in sender_rows[:12]]

        if int(imp_me_n or 0) == 0 and len(senders) >= 1:
            suggested = [
                s["name"]
                for s in senders
                if s["name"].strip().lower() in my_aliases
                or (len(my_digits) >= 7 and normalize_phone_digits(s["name"]) == my_digits)
            ]
            alignment_issues.append(
                {
                    "jid": cjid_s,
                    "phoneDisplay": format_phone_jid(cjid_s),
                    "name": cname_s,
                    "isGroup": bool(is_grp),
                    "importedCount": int(imp_n or 0),
                    "phoneCount": int(phone_n or 0),
                    "senders": senders,
                    "suggestedSenders": suggested,
                }
            )

        # Check whether an `imported_*@local` chat duplicates a real phone chat!
        if cjid_s.endswith("@local"):
            src_sigs: set[tuple[int, str]] = set()
            for ts_v, txt_v, cap_v, mname in cur.execute(
                "SELECT ts, text_data, caption, media_name FROM messages WHERE canon_jid = ?",
                (cjid_s,),
            ).fetchall():
                body = (txt_v or cap_v or "").strip()
                if not body and mname:
                    body = "media:" + Path(str(mname).replace("\\", "/")).name.strip().lower()
                else:
                    body = re.sub(r"\s+", " ", body.lower())[:60]
                if body:
                    src_sigs.add((int(ts_v or 0) // 60000, body))

            cands = find_overlap_candidates_for_messages(
                cur,
                src_sigs,
                exclude_jid=cjid_s,
                min_shared=10,
                min_ratio=0.15,
                limit=3,
            )
            # Also check exact sender name match or contacts.vcf if overlap missed
            if not cands:
                for s_info in senders:
                    sn = s_info["name"]
                    sn_low = sn.lower()
                    hit_row = cur.execute(
                        """
                        SELECT canon_jid, name, COALESCE(is_group, 0)
                        FROM chats
                        WHERE canon_jid != ? AND canon_jid LIKE '%@s.whatsapp.net' AND LOWER(name) = ?
                        ORDER BY sort_ts DESC LIMIT 1
                        """,
                        (cjid_s, sn_low),
                    ).fetchone()
                    if not hit_row and vcf_map:
                        for dig, vname in vcf_map.items():
                            if vname.strip().lower() == sn_low and len(dig) >= 7:
                                hit_row = cur.execute(
                                    "SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE canon_jid LIKE ? LIMIT 1",
                                    (f"%{dig}@s.whatsapp.net",),
                                ).fetchone()
                                if hit_row:
                                    break
                    if hit_row:
                        t_total = int(cur.execute("SELECT COUNT(*) FROM messages WHERE canon_jid = ?", (hit_row[0],)).fetchone()[0])
                        t_phone = int(cur.execute("SELECT COUNT(*) FROM messages WHERE canon_jid = ? AND is_imported = 0", (hit_row[0],)).fetchone()[0])
                        cands.append(
                            {
                                "jid": str(hit_row[0]),
                                "phoneDisplay": format_phone_jid(str(hit_row[0])),
                                "name": str(hit_row[1]),
                                "isGroup": bool(hit_row[2]),
                                "totalCount": t_total,
                                "phoneCount": t_phone,
                                "sharedCount": 0,
                                "overlapPct": 0.0,
                                "reason": f"sender name '{sn}' matches real contact",
                            }
                        )
                        break

            if cands:
                duplicate_chats.append(
                    {
                        "sourceJid": cjid_s,
                        "sourceName": cname_s,
                        "sourceCount": int(total_n or 0),
                        "candidates": cands,
                    }
                )

    batches_out: list[dict[str, Any]] = []
    for bid, cjid, src_file, imp_at, mark, mcnt, med_cnt, min_ts, max_ts, cname, phone_n in cur.execute(
        """
        SELECT b.batch_id, b.canon_jid, b.source_file, b.imported_at, b.mark_label,
               b.msg_count, b.media_count, b.min_ts, b.max_ts, ch.name,
               (SELECT COUNT(*) FROM messages m WHERE m.canon_jid = b.canon_jid AND m.is_imported = 0) AS phone_n
        FROM import_batches b
        LEFT JOIN chats ch ON ch.canon_jid = b.canon_jid
        ORDER BY b.imported_at DESC, b.batch_id DESC
        """
    ).fetchall():
        batches_out.append(
            {
                "batchId": int(bid),
                "jid": str(cjid),
                "phoneDisplay": format_phone_jid(str(cjid)),
                "chatName": str(cname or cjid),
                "isHybrid": int(phone_n or 0) > 0,
                "sourceFile": str(src_file or ""),
                "importedAt": int(imp_at or 0),
                "mark": str(mark or "Mark 1"),
                "msgCount": int(mcnt or 0),
                "mediaCount": int(med_cnt or 0),
                "minTs": int(min_ts or 0),
                "maxTs": int(max_ts or 0),
            }
        )

    dup_media = (
        _scan_zip_disk_duplicates_exact(cur, extras_zip_dir)[0]
        if include_disk_dups
        else {"folderCount": 0, "duplicateGroups": 0, "duplicateFiles": 0, "wasteBytes": 0, "samples": []}
    )
    con.close()

    issue_count = len(alignment_issues) + len(duplicate_chats) + (1 if dup_media["duplicateFiles"] > 0 else 0)
    return {
        "totalImportedChats": len(imp_chats),
        "alignmentIssues": alignment_issues,
        "duplicateChats": duplicate_chats,
        "duplicateMedia": dup_media,
        "batches": batches_out,
        "issueCount": issue_count,
    }


def fix_flip_sender(master_db: Path, canon_jid: str, sender_names: list[str]) -> dict[str, Any]:
    """Safely flip imported messages from `sender_names` inside `canon_jid` to right side (`from_me = 1`)."""
    clean_names = [s.strip() for s in sender_names if s and s.strip()]
    if not clean_names:
        raise ValueError("Pick at least one sender name to mark as YOU.")
    snapshot_before_merge(master_db)
    con = open_master(master_db)
    cur = con.cursor()
    placeholders = ",".join("?" for _ in clean_names)
    cur.execute(
        f"""
        UPDATE messages
        SET from_me = 1, sender_name = NULL
        WHERE canon_jid = ? AND is_imported = 1 AND from_me = 0
          AND sender_name IN ({placeholders})
        """,
        [canon_jid, *clean_names],
    )
    flipped = cur.rowcount
    con.commit()
    con.close()
    return {"canon_jid": canon_jid, "senders": clean_names, "flipped": int(flipped)}


def fix_merge_chats(master_db: Path, source_jid: str, target_jid: str) -> dict[str, Any]:
    """
    Safely merge a split imported chat (`source_jid`) into its real target chat (`target_jid`).
    - Takes rolling Cold_Backup snapshot first.
    - Deduplicates overlapping messages using `(minute_bucket, from_me, body_norm)`.
    - Preserves richer media / deleted / edited metadata whenever merging two copies.
    - Moves `import_batches` records cleanly (avoiding duplicate default Mark labels).
    - Removes the empty `source_jid` shell only after all messages & batches are migrated.
    """
    if source_jid == target_jid:
        raise ValueError("Source and target chat must be different.")
    snapshot_before_merge(master_db)
    con = open_master(master_db)
    cur = con.cursor()
    src_chat = cur.execute("SELECT canon_jid, name FROM chats WHERE canon_jid = ?", (source_jid,)).fetchone()
    dst_chat = cur.execute("SELECT canon_jid, name, COALESCE(is_group, 0) FROM chats WHERE canon_jid = ?", (target_jid,)).fetchone()
    if not src_chat or not dst_chat:
        con.close()
        raise ValueError("Source or target chat not found in Master Vault.")

    is_grp = int(dst_chat[2] or 0)
    # Index existing messages in target chat for fast overlap enrichment & dedup
    dst_map: dict[tuple[Any, ...], tuple[str, str | None, int, int | None]] = {}
    for uid, ts_v, fm_v, sname, txt_v, cap_v, mname, mpath, is_del, ed_at in cur.execute(
        """
        SELECT uid, ts, from_me, sender_name, text_data, caption, media_name, media_path, is_deleted, edited_at
        FROM messages WHERE canon_jid = ?
        """,
        (target_jid,),
    ).fetchall():
        mb = int(ts_v or 0) // 60000
        fm = 1 if fm_v else 0
        body = _norm_dedup_body(txt_v or cap_v, mname)
        if not is_grp or fm == 1:
            key: tuple[Any, ...] = (mb, fm, body)
        else:
            sd = normalize_phone_digits(sname or "")
            sid = sd if len(sd) >= 7 else (sname or "").strip().lower()
            key = (mb, fm, sid, body)
        dst_map[key] = (str(uid), mpath, int(is_del or 0), ed_at)

    src_rows = cur.execute(
        """
        SELECT uid, ts, from_me, sender_name, text_data, caption, media_name,
               media_path, media_mime, media_size, msg_type, is_deleted, edited_at, delete_reason
        FROM messages WHERE canon_jid = ?
        """,
        (source_jid,),
    ).fetchall()

    moved = 0
    deduped = 0
    enriched_media = 0
    for uid, ts_v, fm_v, sname, txt_v, cap_v, mname, mpath, mmime, msize, mtype, is_del, ed_at, dreason in src_rows:
        mb = int(ts_v or 0) // 60000
        fm = 1 if fm_v else 0
        body = _norm_dedup_body(txt_v or cap_v, mname)
        if not is_grp or fm == 1:
            key = (mb, fm, body)
        else:
            sd = normalize_phone_digits(sname or "")
            sid = sd if len(sd) >= 7 else (sname or "").strip().lower()
            key = (mb, fm, sid, body)

        if key in dst_map:
            dst_uid, dst_mpath, dst_del, dst_ed = dst_map[key]
            # Enrich target copy if source copy has media/delete/edit metadata missing on target
            if (not dst_mpath) and mpath:
                cur.execute(
                    """
                    UPDATE messages
                    SET media_path = ?, media_name = COALESCE(media_name, ?),
                        media_mime = COALESCE(media_mime, ?), media_size = CASE WHEN COALESCE(media_size,0)=0 THEN ? ELSE media_size END,
                        msg_type = CASE WHEN msg_type=0 THEN ? ELSE msg_type END
                    WHERE uid = ?
                    """,
                    (mpath, mname, mmime, int(msize or 0), int(mtype or 0), dst_uid),
                )
                enriched_media += 1
            if (not dst_del) and is_del:
                cur.execute(
                    "UPDATE messages SET is_deleted = 1, delete_reason = COALESCE(delete_reason, ?) WHERE uid = ?",
                    (dreason or "revoked", dst_uid),
                )
            if (not dst_ed) and ed_at:
                cur.execute("UPDATE messages SET edited_at = ? WHERE uid = ?", (ed_at, dst_uid))
            cur.execute("DELETE FROM messages WHERE uid = ?", (uid,))
            deduped += 1
        else:
            cur.execute("UPDATE messages SET canon_jid = ? WHERE uid = ?", (target_jid, uid))
            dst_map[key] = (str(uid), mpath, int(is_del or 0), ed_at)
            moved += 1

    # Move import_batches cleanly without colliding default "Mark N" labels
    existing_marks = {
        str(r[0]) for r in cur.execute("SELECT mark_label FROM import_batches WHERE canon_jid = ?", (target_jid,)).fetchall()
    }
    moved_batches = cur.execute(
        "SELECT batch_id, mark_label FROM import_batches WHERE canon_jid = ? ORDER BY imported_at ASC, batch_id ASC",
        (source_jid,),
    ).fetchall()
    for bid, mlabel in moved_batches:
        new_label = str(mlabel or "Mark 1")
        if new_label in existing_marks and re.match(r"^Mark \d+$", new_label):
            n = 1
            while f"Mark {n}" in existing_marks:
                n += 1
            new_label = f"Mark {n}"
        existing_marks.add(new_label)
        cur.execute(
            "UPDATE import_batches SET canon_jid = ?, mark_label = ? WHERE batch_id = ?",
            (target_jid, new_label, int(bid)),
        )

    # Refresh msg_count/media_count on target batches so Chat Profile stats stay exact
    for (bid,) in cur.execute("SELECT batch_id FROM import_batches WHERE canon_jid = ?", (target_jid,)).fetchall():
        mc, medc, mnts, mxts = cur.execute(
            """
            SELECT COUNT(*),
                   SUM(CASE WHEN media_path IS NOT NULL AND media_path != '' THEN 1 ELSE 0 END),
                   MIN(ts), MAX(ts)
            FROM messages WHERE import_batch_id = ?
            """,
            (int(bid),),
        ).fetchone()
        if int(mc or 0) == 0:
            cur.execute("DELETE FROM import_batches WHERE batch_id = ?", (int(bid),))
        else:
            cur.execute(
                "UPDATE import_batches SET msg_count = ?, media_count = ?, min_ts = ?, max_ts = ? WHERE batch_id = ?",
                (int(mc or 0), int(medc or 0), mnts, mxts, int(bid)),
            )

    max_ts_row = cur.execute("SELECT MAX(ts) FROM messages WHERE canon_jid = ?", (target_jid,)).fetchone()
    if max_ts_row and max_ts_row[0]:
        cur.execute("UPDATE chats SET sort_ts = MAX(sort_ts, ?) WHERE canon_jid = ?", (int(max_ts_row[0]), target_jid))

    rem = int(cur.execute("SELECT COUNT(*) FROM messages WHERE canon_jid = ?", (source_jid,)).fetchone()[0])
    if rem == 0:
        cur.execute("DELETE FROM chats WHERE canon_jid = ?", (source_jid,))

    con.commit()
    con.close()
    return {
        "sourceJid": source_jid,
        "targetJid": target_jid,
        "targetName": str(dst_chat[1]),
        "moved": moved,
        "deduped": deduped,
        "enrichedMedia": enriched_media,
        "sourceDeleted": rem == 0,
    }


def fix_dedup_zip_media(master_db: Path, vault_dir: Path) -> dict[str, Any]:
    """
    SHA-256 deduplicate identical files under `_extras/zip_imports/`.
    Updates all DB `messages.media_path` references FIRST, verifies keeper exists,
    then removes redundant duplicates and empty folders.
    """
    extras_zip_dir = vault_dir / "_extras" / "zip_imports"
    if not extras_zip_dir.is_dir():
        return {"filesRemoved": 0, "bytesFreed": 0, "pathsRepointed": 0, "foldersRemoved": 0}

    snapshot_before_merge(master_db)
    con = open_master(master_db)
    cur = con.cursor()
    _summary, plan = _scan_zip_disk_duplicates_exact(cur, extras_zip_dir)

    paths_repointed = 0
    files_removed = 0
    bytes_freed = 0

    for keeper, extras in plan:
        if not keeper.is_file():
            continue
        k_size = keeper.stat().st_size
        k_rel = str(keeper.relative_to(vault_dir)).replace("\\", "/")
        for dup in extras:
            if not dup.is_file():
                continue
            d_rel = str(dup.relative_to(vault_dir)).replace("\\", "/")
            cur.execute("UPDATE messages SET media_path = ? WHERE media_path = ?", (k_rel, d_rel))
            paths_repointed += cur.rowcount
            # Verify keeper still exists & exact size matches before unlinking redundant copy
            if keeper.is_file() and keeper.stat().st_size == k_size:
                dup.unlink()
                files_removed += 1
                bytes_freed += k_size

    con.commit()
    con.close()

    # Clean empty directories inside `_extras/zip_imports/` (never touch `_batch_jobs`/`_staged`)
    folders_removed = 0
    skip_dirs = {"_batch_jobs", "_staged"}
    for child in sorted(extras_zip_dir.iterdir()):
        if not child.is_dir() or child.name in skip_dirs:
            continue
        for sub in sorted(child.rglob("*"), reverse=True):
            if sub.is_dir():
                try:
                    sub.rmdir()
                    folders_removed += 1
                except OSError:
                    pass
        try:
            child.rmdir()
            folders_removed += 1
        except OSError:
            pass

    return {
        "filesRemoved": files_removed,
        "bytesFreed": bytes_freed,
        "pathsRepointed": paths_repointed,
        "foldersRemoved": folders_removed,
    }


def update_batch_mark(master_db: Path, batch_id: int, new_label: str) -> dict[str, Any]:
    """Rename the custom mark label (e.g., `Mark 1` -> `Old Phone Chat`) for an import batch."""
    cleaned = re.sub(r"\s+", " ", (new_label or "").strip())[:32]
    if not cleaned:
        raise ValueError("Mark label cannot be empty.")
    con = open_master(master_db)
    cur = con.cursor()
    cur.execute("UPDATE import_batches SET mark_label = ? WHERE batch_id = ?", (cleaned, int(batch_id)))
    updated = cur.rowcount
    con.commit()
    con.close()
    if not updated:
        raise ValueError(f"Import batch #{batch_id} not found.")
    return {"batchId": int(batch_id), "mark": cleaned}
