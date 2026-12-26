"""Unicode-safe recursive WhatsApp Export (.zip / nested .zip / _chat.txt) parser & extractor.

Supports:
  - Standalone `.txt` exports (`_chat.txt`, `WhatsApp Chat with X.txt`), plus sibling media files
    in the same folder if the user already extracted the archive manually.
  - Standard `.zip` exports with files at root or inside arbitrarily deep subfolders.
  - Nested `.zip` inside `.zip` (up to `MAX_ZIP_DEPTH = 5`), ignoring `__MACOSX/` & `.DS_Store`.
  - Indian Android 12h (`\\u202f` before am/pm), 24h, dash/dot dates, bracketed iOS exports,
    `<attached: ...>`, `(file attached)`, and `UTF-8-SIG` / `UTF-8` / `UTF-16` / `CP1252`.
  - Zip-Slip path sanitization and Zip-Bomb size/member-count guards.
"""

from __future__ import annotations

import datetime
import hashlib
import mimetypes
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_ZIP_DEPTH = 5
MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB safety cap against zip bombs
MAX_ZIP_MEMBERS = 25_000
MAX_TXT_BYTES = 128 * 1024 * 1024  # 128 MiB cap for chat transcripts

# Handles Android (dd/mm/yy, dd-mm-yyyy, yyyy-mm-dd), 12h (\u202f), 24h, and bracketed iOS formats
LINE_PATTERNS = [
    # Android: 17/12/2026, 4:35 pm - Alex: hi  (supports / - . date separators)
    re.compile(
        r"^(\d{1,4}[/\-.]\d{1,2}[/\-.]\d{1,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?)\s+[-\u2013]\s+([^:]+?):\s(.*)$",
        re.IGNORECASE,
    ),
    # Bracketed iOS/Desktop: [17/12/2026, 4:35:10 pm] Alex: hi
    re.compile(
        r"^\[(\d{1,4}[/\-.]\d{1,2}[/\-.]\d{1,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?)\]\s+([^:]+?):\s(.*)$",
        re.IGNORECASE,
    ),
    # System notice (no sender colon): 17/12/2026, 4:35 pm - Messages are end-to-end encrypted.
    re.compile(
        r"^(\d{1,4}[/\-.]\d{1,2}[/\-.]\d{1,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?)\s+[-\u2013]\s+(.*)$",
        re.IGNORECASE,
    ),
]

ATTACHED_PATTERNS = [
    re.compile(r"<attached:\s*([^>]+)>", re.IGNORECASE),
    re.compile(r"^(.+?)\s*\(file attached\)\s*$", re.IGNORECASE),
]

EDITED_MARKER = re.compile(r"\s*<This message was edited>\s*$", re.IGNORECASE)
INVALID_FILE_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class ParsedZipMessage:
    ts_ms: int
    sender: str
    text: str
    is_system: bool = False
    is_edited: bool = False
    is_deleted: bool = False
    attached_file: str | None = None

    def fingerprint(self) -> str:
        minute_bucket = self.ts_ms // 60000
        sender_norm = self.sender.strip().lower()
        body_norm = re.sub(r"\s+", " ", self.text.strip().lower())[:80]
        raw = f"{minute_bucket}|{sender_norm}|{body_norm}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]


def normalize_phone_digits(raw: str | None) -> str:
    digits = re.sub(r"\D", "", raw or "")
    return digits[-10:] if len(digits) > 10 else digits


def is_sender_me(sender: str, my_name: str = "You", my_phone: str | None = None) -> bool:
    """Match whether an exported message sender is the user (by 'You', comma-separated aliases, or phone digits)."""
    s = (sender or "").strip()
    sl = s.lower()
    if sl == "you":
        return True
    aliases = [p.strip().lower() for p in (my_name or "").split(",") if p.strip()]
    if sl in aliases:
        return True
    my_digits = normalize_phone_digits(my_phone)
    if len(my_digits) >= 7:
        s_digits = normalize_phone_digits(s)
        if s_digits and s_digits == my_digits:
            return True
    return False


def count_senders(messages: list[ParsedZipMessage]) -> list[dict[str, Any]]:
    """Return non-system senders ordered by message count descending (helps user pick their alias)."""
    counts: dict[str, int] = {}
    for pm in messages:
        if pm.is_system:
            continue
        s = (pm.sender or "").strip()
        if s:
            counts[s] = counts.get(s, 0) + 1
    return [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:12]]


def infer_chat_target_from_messages(
    messages: list[ParsedZipMessage],
    source_filename: str = "",
    my_name: str = "You",
    my_phone: str | None = None,
) -> str:
    """
    Auto-detect the target chat name or phone number from parsed export messages + filename.
    - 1 unique non-me sender (1-on-1 chat): returns that exact sender (number or name) so even
      generic `_chat.txt` / `export.zip` merges into the right existing vault chat!
    - Multiple non-me senders (group chat): prefers cleaned filename (ignoring `_chat`/`export`),
      falling back to `Imported Group (<first2>)`.
    - 0 non-me senders (notes to self): uses cleaned filename or `My Notes (Imported)`.
    """
    others_order: list[str] = []
    seen_low: set[str] = set()
    for pm in messages:
        if pm.is_system:
            continue
        s = (pm.sender or "").strip()
        if not s or is_sender_me(s, my_name=my_name, my_phone=my_phone):
            continue
        sl = s.lower()
        if sl not in seen_low:
            seen_low.add(sl)
            others_order.append(s)

    if len(others_order) == 1:
        return others_order[0]

    stem = re.sub(r"\.(zip|txt)$", "", Path(source_filename).name, flags=re.IGNORECASE)
    stem = re.sub(r"^WhatsApp Chat with\s+", "", stem, flags=re.IGNORECASE).strip()
    generic = stem.lower() in ("", "_chat", "chat", "export", "whatsapp chat", "original")
    if not generic:
        return stem
    if len(others_order) >= 2:
        return f"Imported Group ({', '.join(others_order[:2])})"
    return "My Notes (Imported)"


def normalize_wa_export_line(line: str) -> str:
    """Normalize Indian Android narrow no-break spaces (\\u202f) and strip LTR/RTL/BOM marks."""
    return (
        line.replace("\u202f", " ")
        .replace("\u00a0", " ")
        .replace("\u200e", "")
        .replace("\u200f", "")
        .replace("\ufeff", "")
        .rstrip("\r\n")
    )


def _clean_filename_key(name: str) -> str:
    cleaned = normalize_wa_export_line(name).replace("\\", "/").strip()
    base = cleaned.rsplit("/", 1)[-1].strip()
    return base.lower()


def _sanitize_filename(name: str) -> str:
    base = Path(normalize_wa_export_line(name).replace("\\", "/")).name
    safe = INVALID_FILE_CHARS.sub("_", base).strip(" .")
    return safe or "attachment"


def decode_chat_bytes(raw: bytes) -> str:
    """Decode WhatsApp .txt bytes cleanly across UTF-8-SIG, UTF-8, UTF-16, and CP1252."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")


def infer_msg_type_and_mime(filename: str | None) -> tuple[int, str | None]:
    """Map an attachment filename extension to `(wa_msg_type, mime_type)`."""
    if not filename:
        return 0, None
    ext = Path(filename).suffix.lower()
    mime, _enc = mimetypes.guess_type(filename)
    if ext in {".jpg", ".jpeg", ".png", ".bmp", ".heic", ".avif"}:
        return 1, mime or "image/jpeg"
    if ext == ".webp":
        # WhatsApp stickers are typically .webp
        return 20, mime or "image/webp"
    if ext == ".gif":
        return 13, mime or "image/gif"
    if ext in {".mp4", ".mov", ".mkv", ".3gp", ".webm", ".avi", ".m4v"}:
        return 3, mime or "video/mp4"
    if ext in {".opus", ".ogg", ".mp3", ".m4a", ".aac", ".wav", ".flac", ".amr"}:
        if ext == ".opus":
            return 2, "audio/ogg; codecs=opus"
        return 2, mime or "audio/mpeg"
    return 9, mime or "application/octet-stream"


def parse_export_datetime(date_str: str, time_str: str) -> int:
    parts = [int(x) for x in re.split(r"[/\-.]", date_str.strip())]
    if len(parts[0:1]) and parts[0] > 1000:
        # YYYY-MM-DD
        year, month, day = parts[0], parts[1], parts[2]
    else:
        day, month, year = parts[0], parts[1], parts[2]
        if month > 12 and day <= 12:
            day, month = month, day
        if year < 100:
            year += 2000

    t_clean = re.sub(r"\.", "", time_str.strip().lower())
    ampm = None
    if t_clean.endswith("am") or t_clean.endswith("pm"):
        ampm = t_clean[-2:]
        t_clean = t_clean[:-2].strip()
    t_parts = [int(x) for x in t_clean.split(":")]
    hour, minute = t_parts[0], t_parts[1]
    sec = t_parts[2] if len(t_parts) > 2 else 0
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    dt = datetime.datetime(year, month, day, hour, minute, sec, tzinfo=ist)
    return int(dt.timestamp() * 1000)


def parse_chat_txt(raw_text: str) -> list[ParsedZipMessage]:
    messages: list[ParsedZipMessage] = []
    for raw_line in raw_text.splitlines():
        line = normalize_wa_export_line(raw_line)
        matched = False
        for idx, pat in enumerate(LINE_PATTERNS):
            m = pat.match(line)
            if not m:
                continue
            matched = True
            if idx in (0, 1):
                date_s, time_s, sender, body = m.groups()
                is_sys = False
            else:
                date_s, time_s, body = m.groups()
                sender = "System"
                is_sys = True

            try:
                ts_ms = parse_export_datetime(date_s, time_s)
            except ValueError:
                matched = False
                continue

            is_ed = bool(EDITED_MARKER.search(body))
            body = EDITED_MARKER.sub("", body).strip()
            is_del = body in (
                "This message was deleted",
                "You deleted this message",
                "This message was deleted.",
            )
            attached = None
            for ap in ATTACHED_PATTERNS:
                am = ap.search(body)
                if am:
                    attached = normalize_wa_export_line(am.group(1)).strip()
                    body = ap.sub("", body).strip()
                    break

            messages.append(
                ParsedZipMessage(
                    ts_ms=ts_ms,
                    sender=sender.strip(),
                    text=body,
                    is_system=is_sys,
                    is_edited=is_ed,
                    is_deleted=is_del,
                    attached_file=attached,
                )
            )
            break

        if not matched and messages and line.strip():
            cont = line
            if EDITED_MARKER.search(cont):
                messages[-1].is_edited = True
                cont = EDITED_MARKER.sub("", cont)
            messages[-1].text = (messages[-1].text + "\n" + cont).strip()

    return messages


def _is_junk_member(member_name: str) -> bool:
    norm = member_name.replace("\\", "/")
    if norm.endswith("/"):
        return True
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return True
    if "__macosx" in parts:
        return True
    if parts[-1] in (".ds_store", "thumbs.db", "desktop.ini"):
        return True
    return False


def _pick_best_txt_candidate(candidates: list[tuple[str, bytes]]) -> tuple[str, bytes]:
    """Pick the most likely chat transcript (prefer `_chat.txt` / WhatsApp Chat names, then shallow/largest)."""
    def _rank(item: tuple[str, bytes]) -> tuple[int, int, int]:
        path_s, payload = item
        base = path_s.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if base == "_chat.txt":
            pri = 0
        elif "whatsapp chat" in base or base.endswith("_chat.txt"):
            pri = 1
        elif "chat" in base:
            pri = 2
        else:
            pri = 3
        depth = path_s.replace("\\", "/").count("/")
        return (pri, -len(payload), depth)

    ordered = sorted(candidates, key=_rank)
    return ordered[0]


def _scan_zip_recursive(
    zip_path: Path,
    tmp_root: Path,
    display_prefix: str,
    depth: int,
    state: dict[str, Any],
    extract_media_to: Path | None,
    needed_keys: set[str] | None,
    media_key_map: dict[str, list[tuple[str, Path | None, int]]],
    attached_out: dict[str, tuple[str, int, str | None]],
    rel_prefix: str,
    used_out_names: set[str],
) -> None:
    if depth > MAX_ZIP_DEPTH:
        return
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            state["members"] += 1
            if state["members"] > MAX_ZIP_MEMBERS:
                raise ValueError(f"Archive exceeds maximum safe member limit ({MAX_ZIP_MEMBERS:,}).")
            mname = info.filename
            if _is_junk_member(mname):
                continue
            norm = mname.replace("\\", "/").lstrip("/")
            ext = Path(norm).suffix.lower()
            full_label = f"{display_prefix}/{norm}" if display_prefix else norm

            if ext == ".zip" and depth < MAX_ZIP_DEPTH:
                state["nested_zips"] += 1
                nested_file = tmp_root / f"nested_{state['nested_zips']}.zip"
                written = 0
                with zf.open(info, "r") as src_f, nested_file.open("wb") as dst_f:
                    while True:
                        chunk = src_f.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        state["bytes"] += len(chunk)
                        if state["bytes"] > MAX_TOTAL_BYTES:
                            raise ValueError("Archive exceeds maximum safe extracted size (4 GB).")
                        dst_f.write(chunk)
                if zipfile.is_zipfile(nested_file):
                    _scan_zip_recursive(
                        nested_file,
                        tmp_root,
                        full_label,
                        depth + 1,
                        state,
                        extract_media_to,
                        needed_keys,
                        media_key_map,
                        attached_out,
                        rel_prefix,
                        used_out_names,
                    )
                continue

            if ext == ".txt":
                if info.file_size > MAX_TXT_BYTES:
                    continue
                data = zf.read(info)
                state["bytes"] += len(data)
                if state["bytes"] > MAX_TOTAL_BYTES:
                    raise ValueError("Archive exceeds maximum safe extracted size (4 GB).")
                state["txt_candidates"].append((full_label, data))
                continue

            key = _clean_filename_key(norm)
            if not key:
                continue
            media_key_map.setdefault(key, []).append((full_label, None, int(info.file_size)))

            if extract_media_to is not None and needed_keys is not None and key in needed_keys:
                if key in attached_out:
                    continue
                extract_media_to.mkdir(parents=True, exist_ok=True)
                safe_name = _sanitize_filename(norm)
                cand_name = safe_name
                if cand_name.lower() in used_out_names:
                    stem, suf = Path(safe_name).stem, Path(safe_name).suffix
                    counter = 2
                    while f"{stem}_{counter}{suf}".lower() in used_out_names:
                        counter += 1
                    cand_name = f"{stem}_{counter}{suf}"
                used_out_names.add(cand_name.lower())
                out_file = extract_media_to / cand_name
                written = 0
                with zf.open(info, "r") as src_f, out_file.open("wb") as dst_f:
                    while True:
                        chunk = src_f.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        state["bytes"] += len(chunk)
                        if state["bytes"] > MAX_TOTAL_BYTES:
                            raise ValueError("Archive exceeds maximum safe extracted size (4 GB).")
                        dst_f.write(chunk)
                _mtype, mime = infer_msg_type_and_mime(cand_name)
                attached_out[key] = (f"{rel_prefix}/{cand_name}", written, mime)


def inspect_zip_or_txt(zip_or_txt: Path) -> tuple[list[ParsedZipMessage], dict[str, Any]]:
    """Read-only deep inspection of `.txt`, `.zip`, deep folders, or nested `.zip` inside `.zip`."""
    if not zip_or_txt.is_file():
        raise FileNotFoundError(f"Export file not found: {zip_or_txt}")

    if zip_or_txt.suffix.lower() == ".txt":
        raw_txt = decode_chat_bytes(zip_or_txt.read_bytes())
        msgs = parse_chat_txt(raw_txt)
        needed = {_clean_filename_key(m.attached_file) for m in msgs if m.attached_file}
        sibling_found = 0
        if needed:
            sib_names = {p.name.lower() for p in zip_or_txt.parent.iterdir() if p.is_file()}
            sibling_found = sum(1 for k in needed if k in sib_names)
        return msgs, {
            "archiveType": "txt",
            "txtSource": zip_or_txt.name,
            "nestedZipCount": 0,
            "mediaReferencedCount": len(needed),
            "mediaMatchedCount": sibling_found,
            "mediaMissingCount": max(0, len(needed) - sibling_found),
        }

    if not zipfile.is_zipfile(zip_or_txt):
        raise ValueError(f"File is neither a valid .zip archive nor a .txt chat transcript: {zip_or_txt.name}")

    state: dict[str, Any] = {"members": 0, "bytes": 0, "nested_zips": 0, "txt_candidates": []}
    media_key_map: dict[str, list[tuple[str, Path | None, int]]] = {}
    with tempfile.TemporaryDirectory(prefix="wtsb_zip_inspect_") as td:
        _scan_zip_recursive(
            zip_or_txt,
            Path(td),
            "",
            0,
            state,
            extract_media_to=None,
            needed_keys=None,
            media_key_map=media_key_map,
            attached_out={},
            rel_prefix="",
            used_out_names=set(),
        )
    if not state["txt_candidates"]:
        raise ValueError(f"No .txt chat transcript found inside {zip_or_txt.name} (checked folders & nested zips).")
    txt_label, txt_bytes = _pick_best_txt_candidate(state["txt_candidates"])
    msgs = parse_chat_txt(decode_chat_bytes(txt_bytes))
    needed = {_clean_filename_key(m.attached_file) for m in msgs if m.attached_file}
    matched = sum(1 for k in needed if k in media_key_map)
    return msgs, {
        "archiveType": "nested_zip" if state["nested_zips"] > 0 else "zip",
        "txtSource": txt_label,
        "nestedZipCount": state["nested_zips"],
        "mediaReferencedCount": len(needed),
        "mediaMatchedCount": matched,
        "mediaMissingCount": max(0, len(needed) - matched),
    }


def extract_zip_export(
    zip_or_txt: Path,
    media_dest_dir: Path,
    chat_slug: str,
    extras_zip_dir: Path | None = None,
    save_original_zip: bool = True,
) -> tuple[list[ParsedZipMessage], dict[str, tuple[str, int, str | None]]]:
    """
    Parse & extract a WhatsApp export `.zip` (including folders-inside-folders & nested `.zip`s)
    or standalone `.txt` (also copies sibling media files if present next to the `.txt`).

    Returns:
        `(messages, attached_map)` where `attached_map` maps exact parsed `attached_file` ->
        `(canonical_rel_path, byte_size, mime_type)`.
    """
    if not zip_or_txt.is_file():
        raise FileNotFoundError(f"Export file not found: {zip_or_txt}")

    date_tag = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    folder_name = f"{chat_slug}_{date_tag}"
    if extras_zip_dir is not None:
        slot_dir = extras_zip_dir / folder_name
        slot_dir.mkdir(parents=True, exist_ok=True)
        target_sub = slot_dir / "media"
        rel_prefix = f"_extras/zip_imports/{folder_name}/media"
    else:
        slot_dir = None
        target_sub = media_dest_dir / "Recovered_Imports" / chat_slug
        rel_prefix = f"Media/Recovered_Imports/{chat_slug}"

    # Standalone .txt (also scoops sibling attachments if already unzipped!)
    if zip_or_txt.suffix.lower() == ".txt":
        raw_txt = decode_chat_bytes(zip_or_txt.read_bytes())
        if slot_dir is not None and save_original_zip:
            dst_txt = slot_dir / _sanitize_filename(zip_or_txt.name)
            if not dst_txt.exists():
                shutil.copy2(zip_or_txt, dst_txt)
        msgs = parse_chat_txt(raw_txt)
        needed = {_clean_filename_key(m.attached_file) for m in msgs if m.attached_file}
        key_results: dict[str, tuple[str, int, str | None]] = {}
        if needed:
            sib_map = {p.name.lower(): p for p in zip_or_txt.parent.iterdir() if p.is_file()}
            for k in needed:
                src_p = sib_map.get(k)
                if src_p and src_p.is_file():
                    target_sub.mkdir(parents=True, exist_ok=True)
                    safe_name = _sanitize_filename(src_p.name)
                    out_p = target_sub / safe_name
                    if not out_p.exists():
                        shutil.copy2(src_p, out_p)
                    _mt, mime = infer_msg_type_and_mime(safe_name)
                    key_results[k] = (f"{rel_prefix}/{safe_name}", int(out_p.stat().st_size), mime)
        final_map = {
            m.attached_file: key_results[_clean_filename_key(m.attached_file)]
            for m in msgs
            if m.attached_file and _clean_filename_key(m.attached_file) in key_results
        }
        return msgs, final_map

    if not zipfile.is_zipfile(zip_or_txt):
        raise ValueError(f"File is neither a valid .zip archive nor a .txt chat transcript: {zip_or_txt.name}")

    if slot_dir is not None and save_original_zip:
        orig_dst = slot_dir / "original.zip"
        if not orig_dst.exists():
            shutil.copy2(zip_or_txt, orig_dst)

    # Pass 1: discover best .txt across all folders & nested zips
    inspect_state: dict[str, Any] = {"members": 0, "bytes": 0, "nested_zips": 0, "txt_candidates": []}
    with tempfile.TemporaryDirectory(prefix="wtsb_zip_extract_") as td:
        td_path = Path(td)
        _scan_zip_recursive(
            zip_or_txt,
            td_path,
            "",
            0,
            inspect_state,
            extract_media_to=None,
            needed_keys=None,
            media_key_map={},
            attached_out={},
            rel_prefix="",
            used_out_names=set(),
        )
        if not inspect_state["txt_candidates"]:
            raise ValueError(f"No .txt chat transcript found inside {zip_or_txt.name}.")
        txt_label, txt_bytes = _pick_best_txt_candidate(inspect_state["txt_candidates"])
        msgs = parse_chat_txt(decode_chat_bytes(txt_bytes))
        needed = {_clean_filename_key(m.attached_file) for m in msgs if m.attached_file}
        key_results: dict[str, tuple[str, int, str | None]] = {}

        # Pass 2: stream matching attachments across all folders & nested zips
        if needed:
            extract_state: dict[str, Any] = {"members": 0, "bytes": 0, "nested_zips": 0, "txt_candidates": []}
            _scan_zip_recursive(
                zip_or_txt,
                td_path,
                "",
                0,
                extract_state,
                extract_media_to=target_sub,
                needed_keys=needed,
                media_key_map={},
                attached_out=key_results,
                rel_prefix=rel_prefix,
                used_out_names=set(),
            )
            print(
                f"  [zip] source='{txt_label}' | nested_zips={inspect_state['nested_zips']} | "
                f"extracted {len(key_results)}/{len(needed)} attachments",
                flush=True,
            )

    final_map = {
        m.attached_file: key_results[_clean_filename_key(m.attached_file)]
        for m in msgs
        if m.attached_file and _clean_filename_key(m.attached_file) in key_results
    }
    return msgs, final_map
