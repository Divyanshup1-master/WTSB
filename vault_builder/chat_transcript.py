"""Standalone offline single-chat transcript exporter (.txt / .html)."""

from __future__ import annotations

import html
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:50] or "chat"


def export_single_chat_transcript(
    master_db: Path,
    chat_query: str,
    out_dir: Path,
    fmt: str = "html",
) -> Path:
    """Export one chat (matched by JID or case-insensitive name) as standalone `.txt` or `.html`."""
    con = sqlite3.connect(f"file:{master_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute(
            """
            SELECT canon_jid, name FROM chats
            WHERE canon_jid = ? OR LOWER(name) = LOWER(?)
               OR LOWER(name) LIKE LOWER(?)
            ORDER BY CASE WHEN canon_jid = ? THEN 0 WHEN LOWER(name) = LOWER(?) THEN 1 ELSE 2 END, sort_ts DESC
            LIMIT 1
            """,
            (chat_query, chat_query, f"%{chat_query}%", chat_query, chat_query),
        ).fetchone()
        if not row:
            raise ValueError(f"No chat found matching '{chat_query}' inside {master_db}")

        canon_jid = row["canon_jid"]
        chat_name = row["name"] or canon_jid
        msgs = con.execute(
            "SELECT * FROM messages WHERE canon_jid = ? ORDER BY ts ASC, rowid ASC",
            (canon_jid,),
        ).fetchall()
    finally:
        con.close()

    out_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_slug(chat_name)
    ext = "txt" if fmt.lower() == "txt" else "html"
    out_path = out_dir / f"{slug}_{len(msgs)}msgs.{ext}"

    if ext == "txt":
        lines = [
            f"WhatsApp Vault Transcript: {chat_name} ({canon_jid})",
            f"Messages preserved: {len(msgs):,}",
            "=" * 72,
        ]
        for m in msgs:
            ts_s = datetime.fromtimestamp(int(m["ts"] or 0) / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
            who = "You" if m["from_me"] else (m["sender_name"] or chat_name)
            tags: list[str] = []
            if m["is_deleted"] or m["deleted_in_live_wa"]:
                tags.append("DELETED")
            if m["edited_at"]:
                tags.append("EDITED")
            if m["is_imported"]:
                tags.append("IMPORTED")
            if m["is_view_once"]:
                tags.append("VIEW_ONCE")
            tag_str = f" [{' '.join(tags)}]" if tags else ""
            body = (m["text_data"] or m["caption"] or "").strip()
            media_str = f" <media: {m['media_path'] or m['media_name']}>" if (m["media_path"] or m["media_name"]) else ""
            lines.append(f"[{ts_s}] {who}{tag_str}: {body}{media_str}")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path

    # Self-contained dark-mode HTML
    bubbles: list[str] = []
    for m in msgs:
        ts_s = datetime.fromtimestamp(int(m["ts"] or 0) / 1000.0).strftime("%Y-%m-%d %H:%M")
        from_me = bool(m["from_me"])
        who = "You" if from_me else (m["sender_name"] or chat_name)
        is_del = bool(m["is_deleted"] or m["deleted_in_live_wa"])
        badges = []
        if is_del:
            badges.append('<span class="badge del">DELETED / REVOKED</span>')
        if m["edited_at"]:
            badges.append('<span class="badge ed">edited</span>')
        if m["is_imported"]:
            badges.append('<span class="badge imp">imported</span>')
        q_html = ""
        if m["quote_json"]:
            try:
                qd = json.loads(m["quote_json"])
                q_html = f'<div class="quote"><b>{html.escape(str(qd.get("s","")))}</b>: {html.escape(str(qd.get("txt","")))}</div>'
            except Exception:
                pass
        media_html = ""
        if m["media_path"] or m["media_name"]:
            media_html = f'<div class="media">Attachment: {html.escape(str(m["media_path"] or m["media_name"]))}</div>'
        body = html.escape((m["text_data"] or m["caption"] or "").strip()).replace("\n", "<br/>")
        cls = "me" if from_me else "them"
        if is_del:
            cls += " revoked"
        bubbles.append(
            f'<div class="msg {cls}"><div class="meta"><b>{html.escape(who)}</b> {" ".join(badges)} <span>{ts_s}</span></div>'
            f'{q_html}{media_html}<div class="body">{body or "<i>[No text]</i>"}</div></div>'
        )

    doc = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(chat_name)} — Archive</title>
<style>
body{{background:#0e1621;color:#f5f5f5;font-family:system-ui,sans-serif;max-width:860px;margin:24px auto;padding:0 16px}}
h1{{font-size:18px;margin-bottom:4px}} .sub{{color:#8f9eab;font-size:12px;margin-bottom:20px}}
.msg{{padding:10px 14px;border-radius:14px;margin:8px 0;max-width:82%;content-visibility:auto;contain-intrinsic-size:0 72px}}
.me{{background:#2b5278;margin-left:auto}} .them{{background:#182533}} .revoked{{border:1px solid #e11d48}}
.meta{{font-size:11px;color:#b8cbe0;margin-bottom:4px}} .body{{font-size:14px;line-height:1.4;word-break:break-word}}
.quote{{border-left:3px solid #64b5f6;background:rgba(0,0,0,.22);padding:4px 8px;border-radius:6px;font-size:12px;margin-bottom:6px}}
.media{{font-size:12px;color:#9fd3ff;margin-bottom:4px}}
.badge{{padding:1px 6px;border-radius:4px;font-size:10px;margin-left:4px}}
.del{{background:#881337;color:#fecdd3}} .ed{{background:#334155}} .imp{{background:#312e81}}
</style></head>
<body><h1>{html.escape(chat_name)}</h1><div class="sub">{html.escape(canon_jid)} · {len(msgs):,} messages (Anti-Delete Offline Transcript)</div>
{"".join(bubbles)}</body></html>"""
    out_path.write_text(doc, encoding="utf-8")
    return out_path
