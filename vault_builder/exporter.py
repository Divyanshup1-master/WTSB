"""PWA index bundle exporter for WhatsApp Vault Builder.

Compiles `master_vault.sqlite` into a cloud- & browser-ready `pwa_index/` bundle
matching `vault_viewer`'s compact Dexie schema while solving 8,000+ chat Drive throttling:
  - `manifest.json` (version 2, SHA-256 hashes, searchShards, thumbPacks, thumbIndexFile, smallChatBundles, mediaBundles)
  - `chats_list.json` (`ChatSummary[]` sorted by sortTs desc, including per-chat `mediaCounts` & `mediaShards`)
  - `shards/chat_<id>_pNNNN.json` (2,500-msg shards for large chats >500 msgs)
  - `small_chats/sc_NNNN.json` (~500 small/hidden chats packed per bundle)
  - `media_shards/m_<id>_pNNNN.json` (2,500-item newest-first Shared Media shards for media-heavy chats)
  - `media_bundles/mb_NNNN.json` (~300 small chats' Shared Media packed per bundle)
  - `thumbs/thumb_index.json` (`media_path -> thumbPacks index` for instant on-demand video/photo thumbnail loads)
  - `search/search_NNNN.json` (`SearchEntry[]`, 25,000 entries per chunk)
  - `calls_list.json` (`CallLogItem[]`)
  - `media_map.json` (Drive File ID lookup if `drive_files_raw.json` exists)
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SHARD_SIZE = 2500
SMALL_CHAT_MSG_THRESHOLD = 500
SMALL_CHATS_PER_BUNDLE = 500
MEDIA_SHARD_SIZE = 2500
SMALL_MEDIA_THRESHOLD = 400
SMALL_MEDIA_CHATS_PER_BUNDLE = 300
SEARCH_SHARD_SIZE = 25000
_URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json_bytes(path: Path, obj: Any) -> tuple[int, str]:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return len(raw), _sha256_bytes(raw)


def _preview_for_row(row: sqlite3.Row) -> str:
    text = (row["text_data"] or row["caption"] or "").strip()
    if text:
        return " ".join(text.split())[:90]
    mtype = int(row["msg_type"] or 0)
    if row["is_deleted"] or row["deleted_in_live_wa"] or mtype == 15:
        return "🗑 Deleted message"
    labels = {
        1: "📷 Photo",
        2: "🎵 Voice / Audio",
        3: "🎥 Video",
        4: "👤 Contact",
        5: "📍 Location",
        7: "ℹ System notice",
        9: "📄 Document",
        13: "GIF",
        16: "📍 Live Location",
        20: "🩷 Sticker",
        66: "📊 Poll",
    }
    return labels.get(mtype, f"[Type {mtype}]")


def _load_drive_lookup(drive_json_path: Path | None) -> dict[str, tuple[str, int, str]]:
    """Load `rclone lsjson` output -> {canon Media/... path: (drive_id, size, mime)}."""
    if not drive_json_path or not drive_json_path.exists():
        return {}
    raw = json.loads(drive_json_path.read_text(encoding="utf-8"))
    out: dict[str, tuple[str, int, str]] = {}
    for item in raw:
        rel_path = str(item.get("Path") or "").replace("\\", "/").lstrip("/")
        fid = str(item.get("ID") or "").strip()
        if not rel_path or not fid:
            continue
        canon = rel_path if rel_path.startswith("Media/") else f"Media/{rel_path}"
        out[canon] = (fid, int(item.get("Size") or 0), str(item.get("MimeType") or ""))
    return out


def _row_to_compact_msg(
    row: sqlite3.Row,
    chat_id: int,
    drive_lookup: dict[str, tuple[str, int, str]],
    revisions_map: dict[str, list[dict[str, Any]]] | None = None,
    batch_mark_map: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Build compact `ChatMessage` object expected by `vault_viewer`."""
    row_keys = set(row.keys())
    m: dict[str, Any] = {
        "id": int(row["rowid"]),
        "ts": int(row["ts"] or 0),
        "f": bool(row["from_me"]),
        "t": int(row["msg_type"] or 0),
    }
    if row["key_id"]:
        m["k"] = row["key_id"]
    if not m["f"] and row["sender_name"]:
        m["s"] = row["sender_name"]
    if row["text_data"]:
        m["txt"] = row["text_data"]
    if row["caption"]:
        m["cap"] = row["caption"]
    if row["transcription"]:
        m["tr"] = row["transcription"]
    if row["starred"]:
        m["star"] = True
    if row["is_deleted"] or row["deleted_in_live_wa"]:
        m["del"] = True
        if "delete_reason" in row_keys and row["delete_reason"]:
            m["delKind"] = str(row["delete_reason"])
        else:
            m["delKind"] = "vanished" if (row["deleted_in_live_wa"] and not row["is_deleted"]) else "revoked"
        if row["deleted_by"]:
            m["delBy"] = row["deleted_by"]
        if row["deleted_at"]:
            m["delAt"] = int(row["deleted_at"])
    if row["edited_at"]:
        m["ed"] = int(row["edited_at"])
    if revisions_map and "uid" in row_keys and row["uid"] in revisions_map:
        m["revs"] = revisions_map[row["uid"]]
    if row["is_view_once"]:
        m["vo"] = True
    if row["is_imported"]:
        m["imp"] = True
        if "import_batch_id" in row_keys and row["import_batch_id"]:
            bid = int(row["import_batch_id"])
            m["impB"] = bid
            if batch_mark_map and bid in batch_mark_map:
                m["impMark"] = batch_mark_map[bid]

    for col, key in (("quote_json", "q"), ("reactions_json", "rx"), ("poll_json", "poll"), ("loc_json", "loc")):
        if row[col]:
            try:
                m[key] = json.loads(row[col])
            except Exception:
                pass

    if row["media_path"] or row["media_mime"] or row["media_size"]:
        mpath = row["media_path"]
        drive_hit = drive_lookup.get(mpath) if mpath else None
        m["m"] = {
            "path": mpath,
            "name": row["media_name"],
            "mime": row["media_mime"],
            "size": int(row["media_size"] or 0),
            "dur": int(row["media_dur"] or 0),
            "w": int(row["media_w"] or 0),
            "h": int(row["media_h"] or 0),
            "hash": row["media_hash"],
            "fromMe": m["f"],
            "driveId": drive_hit[0] if drive_hit else None,
        }
    return m


def export_pwa_index(
    master_db: Path,
    index_dir: Path,
    drive_json_path: Path | None = None,
    drive_folder: str = "whatsapp_archive",
    shard_size: int = SHARD_SIZE,
    small_threshold: int = SMALL_CHAT_MSG_THRESHOLD,
) -> dict[str, Any]:
    """Export `master_vault.sqlite` into a cleanly sharded + bundled `pwa_index/`."""
    index_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("shards", "small_chats", "search", "media_shards", "media_bundles"):
        sub_dir = index_dir / sub
        if sub_dir.exists():
            shutil.rmtree(sub_dir)
        sub_dir.mkdir(parents=True, exist_ok=True)

    drive_lookup = _load_drive_lookup(drive_json_path)
    if drive_lookup:
        media_map_out = {
            k: {"id": v[0], "size": v[1], "mime": v[2]} for k, v in drive_lookup.items()
        }
        _write_json_bytes(index_dir / "media_map.json", media_map_out)

    conn = sqlite3.connect(str(master_db))
    conn.row_factory = sqlite3.Row

    chat_rows = conn.execute(
        """
        SELECT rowid AS chat_id, canon_jid, name, is_group, is_newsletter, is_hidden, is_archived, sort_ts
        FROM chats
        """
    ).fetchall()
    chat_meta = {r["canon_jid"]: r for r in chat_rows}
    jid_to_chat_id = {r["canon_jid"]: int(r["chat_id"]) for r in chat_rows}

    chats_list: list[dict[str, Any]] = []
    search_entries: list[dict[str, Any]] = []

    small_bundle_idx = 0
    small_bundle_buf: dict[str, list[dict[str, Any]]] = {}
    small_bundle_metas: dict[str, list[dict[str, Any]]] = {}
    small_bundle_files: list[str] = []

    media_bundle_idx = 0
    media_bundle_buf: dict[str, list[dict[str, Any]]] = {}
    media_bundle_metas: dict[str, list[dict[str, Any]]] = {}
    media_bundle_files: list[str] = []

    total_messages = 0
    total_deleted = 0
    total_edited = 0
    total_media = 0
    shards_count = 0
    media_shards_count = 0

    ist_tz = timezone(timedelta(hours=5, minutes=30))
    by_year: dict[str, dict[str, int]] = {}
    by_hour: list[int] = [0] * 24
    reaction_counts: Counter[str] = Counter()
    media_breakdown: dict[str, int] = {
        "photos": 0,
        "videos": 0,
        "audio": 0,
        "documents": 0,
        "stickers": 0,
        "gifs": 0,
    }
    first_msg_ts = 0
    last_msg_ts = 0

    def flush_small_bundle() -> None:
        nonlocal small_bundle_idx, small_bundle_buf, small_bundle_metas
        if not small_bundle_buf:
            return
        rel = f"small_chats/sc_{small_bundle_idx:04d}.json"
        b_len, b_sha = _write_json_bytes(index_dir / rel, small_bundle_buf)
        for sref in small_bundle_metas.get(rel, []):
            sref["bytes"] = b_len
            sref["sha256"] = b_sha
        small_bundle_files.append(rel)
        small_bundle_idx += 1
        small_bundle_buf = {}

    def flush_media_bundle() -> None:
        nonlocal media_bundle_idx, media_bundle_buf, media_bundle_metas
        if not media_bundle_buf:
            return
        rel = f"media_bundles/mb_{media_bundle_idx:04d}.json"
        b_len, b_sha = _write_json_bytes(index_dir / rel, media_bundle_buf)
        for mref in media_bundle_metas.get(rel, []):
            mref["bytes"] = b_len
            mref["sha256"] = b_sha
        media_bundle_files.append(rel)
        media_bundle_idx += 1
        media_bundle_buf = {}

    def flush_chat_group(jid: str, mrows: list[sqlite3.Row]) -> None:
        nonlocal total_messages, total_deleted, total_edited, total_media, shards_count, media_shards_count, first_msg_ts, last_msg_ts
        nonlocal media_bundle_idx, media_bundle_buf, media_bundle_metas
        if not mrows:
            return
        # Ensure exact chronological order inside chat even if uid order differed on ties
        mrows.sort(key=lambda r: (int(r["ts"] or 0), int(r["rowid"])))

        cinfo = chat_meta.get(jid)
        if cinfo:
            chat_id = int(cinfo["chat_id"])
            chat_name = cinfo["name"] or jid.split("@")[0]
        else:
            chat_id = jid_to_chat_id.setdefault(jid, len(jid_to_chat_id) + 1)
            chat_name = jid.split("@")[0]

        msgs: list[dict[str, Any]] = []
        del_cnt = 0
        ed_cnt = 0
        media_cnt = 0
        imp_cnt = 0
        phone_cnt = 0
        for r in mrows:
            compact = _row_to_compact_msg(r, chat_id, drive_lookup, revisions_map, batch_mark_map)
            msgs.append(compact)
            if compact.get("imp"):
                imp_cnt += 1
            else:
                phone_cnt += 1
            total_messages += 1
            if total_messages % 100000 == 0:
                print(f"  [export] serialized {total_messages:,} messages ...", flush=True)
            ts_val = int(compact["ts"] or 0)
            if ts_val > 0:
                if first_msg_ts == 0 or ts_val < first_msg_ts:
                    first_msg_ts = ts_val
                if ts_val > last_msg_ts:
                    last_msg_ts = ts_val
                dt_local = datetime.fromtimestamp(ts_val / 1000.0, tz=ist_tz)
                yr_key = str(dt_local.year)
                ybucket = by_year.setdefault(yr_key, {"total": 0, "deleted": 0, "media": 0, "fromMe": 0})
                ybucket["total"] += 1
                if compact["f"]:
                    ybucket["fromMe"] += 1
                by_hour[dt_local.hour] += 1
            else:
                ybucket = None

            if compact.get("del"):
                total_deleted += 1
                del_cnt += 1
                if ybucket is not None:
                    ybucket["deleted"] += 1
            if compact.get("ed"):
                total_edited += 1
                ed_cnt += 1
            if compact.get("m"):
                total_media += 1
                media_cnt += 1
                if ybucket is not None:
                    ybucket["media"] += 1
                tcode = compact["t"]
                mmime = str((compact["m"] or {}).get("mime") or "")
                if tcode == 20:
                    media_breakdown["stickers"] += 1
                elif tcode == 13:
                    media_breakdown["gifs"] += 1
                elif tcode == 3 or mmime.startswith("video/"):
                    media_breakdown["videos"] += 1
                elif tcode == 2 or mmime.startswith("audio/"):
                    media_breakdown["audio"] += 1
                elif tcode == 9 or not mmime.startswith("image/"):
                    media_breakdown["documents"] += 1
                else:
                    media_breakdown["photos"] += 1

            for rx_item in compact.get("rx") or []:
                emo = rx_item.get("e")
                if emo:
                    reaction_counts[str(emo)] += int(rx_item.get("c") or 1)

            searchable = " ".join(p for p in (compact.get("txt"), compact.get("cap"), compact.get("tr")) if p).strip()
            if searchable:
                sentry: dict[str, Any] = {
                    "id": compact["id"],
                    "c": chat_id,
                    "t": compact["ts"],
                    "f": 1 if compact["f"] else 0,
                    "s": compact.get("s") or ("You" if compact["f"] else chat_name),
                    "b": searchable[:350],
                    "d": 1 if compact.get("del") else 0,
                }
                if compact.get("star"):
                    sentry["st"] = 1
                search_entries.append(sentry)

        last_row = mrows[-1]
        last_ts = int(last_row["ts"] or 0)
        sort_ts = max(int(cinfo["sort_ts"] or 0) if cinfo else 0, last_ts)
        last_preview = _preview_for_row(last_row)

        shard_refs: list[dict[str, Any]] = []
        if len(msgs) <= small_threshold:
            if len(small_bundle_buf) >= SMALL_CHATS_PER_BUNDLE:
                flush_small_bundle()
            rel = f"small_chats/sc_{small_bundle_idx:04d}.json"
            small_bundle_buf[str(chat_id)] = msgs
            sref = {
                "id": f"chat_{chat_id}_0000",
                "file": rel,
                "bundleKey": str(chat_id),
                "count": len(msgs),
                "minTs": msgs[0]["ts"],
                "maxTs": msgs[-1]["ts"],
                "bytes": 0,
                "sha256": "",
            }
            small_bundle_metas.setdefault(rel, []).append(sref)
            shard_refs.append(sref)
        else:
            for part_idx, start in enumerate(range(0, len(msgs), shard_size)):
                chunk = msgs[start : start + shard_size]
                rel = f"shards/chat_{chat_id}_p{part_idx:04d}.json"
                s_len, s_sha = _write_json_bytes(index_dir / rel, chunk)
                shard_refs.append(
                    {
                        "id": f"chat_{chat_id}_{part_idx:04d}",
                        "file": rel,
                        "count": len(chunk),
                        "minTs": chunk[0]["ts"],
                        "maxTs": chunk[-1]["ts"],
                        "bytes": s_len,
                        "sha256": s_sha,
                    }
                )
                shards_count += 1

        # Build complete newest-first Shared Media + Starred/Deleted index across all messages in this chat
        shared_items: list[dict[str, Any]] = []
        media_counts = {"media": 0, "files": 0, "links": 0, "voice": 0, "gifs": 0, "deleted": 0, "starred": 0}
        for cm in reversed(msgs):
            cats: list[str] = []
            mm_obj = cm.get("m")
            tcode = int(cm["t"])
            if mm_obj:
                mmime = str(mm_obj.get("mime") or "")
                if tcode == 13:
                    cats.append("gifs")
                    media_counts["gifs"] += 1
                elif tcode == 2 or mmime.startswith("audio/"):
                    cats.append("voice")
                    media_counts["voice"] += 1
                elif tcode == 9 or (not mmime.startswith("image/") and not mmime.startswith("video/") and tcode != 20):
                    cats.append("files")
                    media_counts["files"] += 1
                elif tcode != 20:
                    cats.append("media")
                    media_counts["media"] += 1

            body_txt = (cm.get("txt") or cm.get("cap") or "").strip()
            urls = _URL_RE.findall(body_txt) if body_txt else []
            if urls:
                cats.append("links")
                media_counts["links"] += 1

            if cm.get("del"):
                cats.append("deleted")
                media_counts["deleted"] += 1

            if cm.get("star"):
                cats.append("starred")
                media_counts["starred"] += 1

            if not cats:
                continue

            entry: dict[str, Any] = {
                "id": cm["id"],
                "ts": cm["ts"],
                "t": tcode,
                "f": cm["f"],
                "cats": cats,
            }
            if cm.get("s"):
                entry["s"] = cm["s"]
            if mm_obj:
                entry["m"] = mm_obj
            if urls:
                entry["urls"] = urls[:5]
            if cm.get("vo"):
                entry["vo"] = True
            if cm.get("imp"):
                entry["imp"] = True
            if cm.get("star"):
                entry["star"] = True
            if cm.get("del"):
                entry["del"] = True
                if cm.get("delBy"):
                    entry["delBy"] = cm["delBy"]
                if cm.get("delAt"):
                    entry["delAt"] = cm["delAt"]
            if cm.get("tr"):
                entry["tr"] = cm["tr"]
            if cm.get("cap"):
                entry["cap"] = cm["cap"][:240]
            elif body_txt and (cm.get("del") or cm.get("star")):
                entry["txt"] = body_txt[:350]
            shared_items.append(entry)

        media_shard_refs: list[dict[str, Any]] = []
        if shared_items:
            if len(shared_items) <= SMALL_MEDIA_THRESHOLD:
                if len(media_bundle_buf) >= SMALL_MEDIA_CHATS_PER_BUNDLE:
                    flush_media_bundle()
                mrel = f"media_bundles/mb_{media_bundle_idx:04d}.json"
                media_bundle_buf[str(chat_id)] = shared_items
                mref = {
                    "id": f"m_{chat_id}_0000",
                    "file": mrel,
                    "bundleKey": str(chat_id),
                    "count": len(shared_items),
                    "bytes": 0,
                    "sha256": "",
                }
                media_bundle_metas.setdefault(mrel, []).append(mref)
                media_shard_refs.append(mref)
            else:
                for mpart_idx, mstart in enumerate(range(0, len(shared_items), MEDIA_SHARD_SIZE)):
                    mchunk = shared_items[mstart : mstart + MEDIA_SHARD_SIZE]
                    mrel = f"media_shards/m_{chat_id}_p{mpart_idx:04d}.json"
                    m_len, m_sha = _write_json_bytes(index_dir / mrel, mchunk)
                    media_shard_refs.append(
                        {
                            "id": f"m_{chat_id}_{mpart_idx:04d}",
                            "file": mrel,
                            "count": len(mchunk),
                            "bytes": m_len,
                            "sha256": m_sha,
                        }
                    )
                    media_shards_count += 1

        chat_entry: dict[str, Any] = {
            "chatId": chat_id,
            "jid": jid,
            "name": chat_name,
            "isGroup": bool(cinfo["is_group"]) if cinfo else ("@g.us" in jid),
            "isNewsletter": bool(cinfo["is_newsletter"]) if cinfo else ("@newsletter" in jid),
            "isHidden": bool(cinfo["is_hidden"]) if cinfo else False,
            "isArchived": bool(cinfo["is_archived"]) if cinfo else False,
            "sortTs": sort_ts,
            "msgCount": len(msgs),
            "deletedCount": del_cnt,
            "editedCount": ed_cnt,
            "mediaCount": media_cnt,
            "importedCount": imp_cnt,
            "phoneCount": phone_cnt,
            "lastTs": last_ts,
            "lastMsgPreview": last_preview,
            "shards": shard_refs,
            "mediaCounts": media_counts,
            "mediaShards": media_shard_refs,
        }
        if imp_cnt > 0 and jid in batches_by_jid:
            chat_entry["importBatches"] = batches_by_jid[jid]
        chats_list.append(chat_entry)

    revisions_map: dict[str, list[dict[str, Any]]] = {}
    has_rev_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_revisions'"
    ).fetchone()
    if has_rev_tbl:
        for r_uid, r_ts, r_txt, r_cap in conn.execute(
            "SELECT uid, captured_at, text_data, caption FROM message_revisions ORDER BY captured_at ASC, id ASC"
        ):
            val = (r_txt or r_cap or "").strip()
            if val:
                revisions_map.setdefault(str(r_uid), []).append({"ts": int(r_ts or 0), "txt": val})

    batches_by_jid: dict[str, list[dict[str, Any]]] = {}
    batch_mark_map: dict[int, str] = {}
    has_batch_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='import_batches'"
    ).fetchone()
    if has_batch_tbl:
        for bid, b_jid, b_src, b_at, b_mark, b_mc, b_medc, b_min, b_max in conn.execute(
            """
            SELECT batch_id, canon_jid, source_file, imported_at, mark_label,
                   msg_count, media_count, min_ts, max_ts
            FROM import_batches
            ORDER BY imported_at ASC, batch_id ASC
            """
        ):
            bid_i = int(bid)
            mark_s = str(b_mark or f"Mark {bid_i}")
            batch_mark_map[bid_i] = mark_s
            batches_by_jid.setdefault(str(b_jid), []).append(
                {
                    "id": bid_i,
                    "source": str(b_src or ""),
                    "importedAt": int(b_at or 0),
                    "mark": mark_s,
                    "msgCount": int(b_mc or 0),
                    "mediaCount": int(b_medc or 0),
                    "minTs": int(b_min or 0),
                    "maxTs": int(b_max or 0),
                }
            )

    cur_jid: str | None = None
    cur_rows: list[sqlite3.Row] = []
    for row in conn.execute("SELECT rowid, * FROM messages ORDER BY canon_jid, ts ASC"):
        r_jid = row["canon_jid"]
        if cur_jid is not None and r_jid != cur_jid:
            flush_chat_group(cur_jid, cur_rows)
            cur_rows = []
        cur_jid = r_jid
        cur_rows.append(row)
    if cur_jid is not None and cur_rows:
        flush_chat_group(cur_jid, cur_rows)

    flush_small_bundle()
    flush_media_bundle()
    chats_list.sort(key=lambda c: c["sortTs"], reverse=True)
    chats_bytes, chats_sha = _write_json_bytes(index_dir / "chats_list.json", chats_list)

    # Calls export
    call_rows = conn.execute(
        "SELECT rowid AS call_id, canon_jid, name, ts, from_me, video, duration, result, is_group FROM calls ORDER BY ts DESC"
    ).fetchall()
    calls_list = [
        {
            "id": int(r["call_id"]),
            "chatId": jid_to_chat_id.get(r["canon_jid"] or ""),
            "name": r["name"] or (r["canon_jid"] or "Unknown").split("@")[0],
            "ts": int(r["ts"] or 0),
            "fromMe": bool(r["from_me"]),
            "video": bool(r["video"]),
            "duration": int(r["duration"] or 0),
            "result": int(r["result"] or 0),
            "isGroup": bool(r["is_group"]),
        }
        for r in call_rows
    ]
    calls_bytes, calls_sha = _write_json_bytes(index_dir / "calls_list.json", calls_list)
    conn.close()

    # Search shards (newest first)
    search_entries.sort(key=lambda x: x["t"], reverse=True)
    search_shards: list[dict[str, Any]] = []
    for s_idx, start in enumerate(range(0, len(search_entries), SEARCH_SHARD_SIZE)):
        chunk = search_entries[start : start + SEARCH_SHARD_SIZE]
        rel = f"search/search_{s_idx:04d}.json"
        b_len, b_sha = _write_json_bytes(index_dir / rel, chunk)
        search_shards.append(
            {
                "id": f"search_{s_idx:04d}",
                "file": rel,
                "count": len(chunk),
                "bytes": b_len,
                "sha256": b_sha,
            }
        )

    thumbs_dir = index_dir / "thumbs"
    thumb_packs: list[str] = []
    thumb_index: dict[str, int] = {}
    if thumbs_dir.exists():
        for pack_idx, p in enumerate(sorted(thumbs_dir.glob("t_*.json"))):
            thumb_packs.append(f"thumbs/{p.name}")
            try:
                pdata = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(pdata, dict):
                    for mpath in pdata.keys():
                        thumb_index[mpath] = pack_idx
            except Exception:
                pass

    thumb_index_file: str | None = None
    thumb_index_bytes = 0
    thumb_index_sha = ""
    if thumb_index:
        thumb_index_file = "thumbs/thumb_index.json"
        thumb_index_bytes, thumb_index_sha = _write_json_bytes(index_dir / thumb_index_file, thumb_index)

    top_chats = [
        {
            "chatId": c["chatId"],
            "name": c["name"],
            "isGroup": c["isGroup"],
            "msgCount": c["msgCount"],
            "deletedCount": c["deletedCount"],
            "mediaCount": c["mediaCount"],
        }
        for c in sorted(chats_list, key=lambda x: x["msgCount"], reverse=True)[:15]
    ]
    stats_summary = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "firstMsgTs": first_msg_ts,
        "lastMsgTs": last_msg_ts,
        "totalChats": len(chats_list),
        "totalMessages": total_messages,
        "totalDeleted": total_deleted,
        "totalEdited": total_edited,
        "totalMedia": total_media,
        "totalCalls": len(calls_list),
        "byYear": {k: by_year[k] for k in sorted(by_year.keys())},
        "byHour": by_hour,
        "mediaBreakdown": media_breakdown,
        "topChats": top_chats,
        "topReactions": [{"emoji": e, "count": cnt} for e, cnt in reaction_counts.most_common(12)],
    }
    stats_bytes, stats_sha = _write_json_bytes(index_dir / "stats_summary.json", stats_summary)

    manifest = {
        "version": 2,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "driveFolder": drive_folder,
        "buildMode": "full",
        "shardSize": shard_size,
        "shardsCount": shards_count,
        "mediaShardsCount": media_shards_count,
        "smallChatBundles": small_bundle_files,
        "mediaBundles": media_bundle_files,
        "thumbPacks": thumb_packs,
        "thumbIndexFile": thumb_index_file,
        "thumbIndexBytes": thumb_index_bytes,
        "thumbIndexSha256": thumb_index_sha,
        "totalChats": len(chats_list),
        "totalMessages": total_messages,
        "totalDeleted": total_deleted,
        "totalEdited": total_edited,
        "totalMedia": total_media,
        "totalCalls": len(calls_list),
        "chatsFile": "chats_list.json",
        "chatsBytes": chats_bytes,
        "chatsSha256": chats_sha,
        "callsFile": "calls_list.json",
        "callsBytes": calls_bytes,
        "callsSha256": calls_sha,
        "statsFile": "stats_summary.json",
        "statsBytes": stats_bytes,
        "statsSha256": stats_sha,
        "searchShards": search_shards,
    }
    (index_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest
