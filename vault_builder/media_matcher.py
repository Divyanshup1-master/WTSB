"""3-tier media resolver for WhatsApp Vault Builder.

Maps database `media_path` / `media_name` / `media_hash` records against actual files
inside the external `Media/` folder using three deterministic tiers:
  1. Normalized relative path (handling legacy `Media/` prefixes and Sent/ subfolder)
  2. Exact filename match (preferring Sent/ when from_me=1, parent folder when from_me=0)
  3. SHA-256 hash match (computed lazily only for remaining unresolved rows)

Writes a human-readable `unmatched_media_report.txt` so nothing is silently lost.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


@dataclass
class MediaIndex:
    """In-memory lookup tables built once from a single walk of `media_dir`."""

    media_root: Path
    rel_map: dict[str, str] = field(default_factory=dict)  # lowercase rel_posix -> exact rel_posix (from media_root)
    name_map: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    size_map: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    total_files: int = 0
    total_bytes: int = 0
    _hash_cache: dict[str, str] = field(default_factory=dict)


def build_media_index(media_dir: Path) -> MediaIndex:
    """Scan `media_dir` once and index every file by relative path, filename, and size."""
    idx = MediaIndex(media_root=media_dir)
    if not media_dir.exists():
        return idx

    root_str = str(media_dir)
    for dirpath, _dirnames, filenames in os.walk(root_str):
        for fname in filenames:
            full = Path(dirpath) / fname
            try:
                st = full.stat()
            except OSError:
                continue
            rel = full.relative_to(media_dir).as_posix()
            idx.rel_map[rel.lower()] = rel
            idx.name_map[fname.lower()].append(rel)
            idx.size_map[st.st_size].append(rel)
            idx.total_files += 1
            idx.total_bytes += st.st_size
    return idx


def _normalize_db_rel(raw_path: str | None) -> str | None:
    if not raw_path:
        return None
    norm = raw_path.replace("\\", "/").lstrip("/")
    low = norm.lower()
    marker = "whatsapp/media/"
    if marker in low:
        pos = low.index(marker) + len(marker)
        return norm[pos:]
    if low.startswith("media/"):
        return norm[6:]
    return norm


def _normalize_hash_hex(raw_hash: str | None) -> str | None:
    """Convert WhatsApp base64 SHA-256 hashes or hex strings to lowercase hex."""
    if not raw_hash:
        return None
    s = raw_hash.strip()
    if len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s):
        return s.lower()
    try:
        decoded = base64.b64decode(s, validate=True)
        if len(decoded) == 32:
            return decoded.hex().lower()
    except Exception:
        pass
    return None


def _sha256_rel(idx: MediaIndex, rel_path: str) -> str | None:
    if rel_path in idx._hash_cache:
        return idx._hash_cache[rel_path]
    target = idx.media_root / rel_path
    h = hashlib.sha256()
    try:
        with target.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        digest = h.hexdigest().lower()
        idx._hash_cache[rel_path] = digest
        return digest
    except OSError:
        return None


def _pick_by_direction(candidates: Iterable[str], from_me: int) -> str | None:
    items = list(candidates)
    if not items:
        return None
    if len(items) == 1:
        return items[0]
    sent_items = [c for c in items if "/sent/" in c.lower()]
    recv_items = [c for c in items if "/sent/" not in c.lower()]
    if from_me and sent_items:
        return sent_items[0]
    if not from_me and recv_items:
        return recv_items[0]
    return items[0]


def resolve_single_media(
    idx: MediaIndex,
    raw_path: str | None,
    media_name: str | None,
    media_hash: str | None,
    media_size: int | None,
    from_me: int,
) -> tuple[str | None, str]:
    """Resolve one message's media to a relative path under `Media/` plus tier label.

    Returns:
        (rel_path_under_media_or_None, tier_tag)
    """
    norm_rel = _normalize_db_rel(raw_path)

    # Tier 1: Exact normalized relative path
    if norm_rel:
        hit = idx.rel_map.get(norm_rel.lower())
        if hit:
            return hit, "tier1_path"
        # Check Sent/ vs non-Sent toggle within the same media category folder
        parts = norm_rel.split("/")
        if len(parts) >= 2:
            if parts[1].lower() == "sent":
                alt = "/".join([parts[0], *parts[2:]])
            else:
                alt = "/".join([parts[0], "Sent", *parts[1:]])
            hit = idx.rel_map.get(alt.lower())
            if hit:
                return hit, "tier1_sent_flip"

    # Tier 2: Filename match biased by direction (`from_me`)
    candidate_names: list[str] = []
    if norm_rel:
        candidate_names.append(Path(norm_rel).name)
    if media_name:
        candidate_names.append(Path(media_name).name)

    for cname in candidate_names:
        cands = idx.name_map.get(cname.lower())
        if cands:
            chosen = _pick_by_direction(cands, from_me)
            if chosen:
                return chosen, "tier2_filename"

    # Tier 3: SHA-256 hash match (scoped by byte size when known to avoid hashing all files)
    target_hex = _normalize_hash_hex(media_hash)
    if target_hex:
        pool = idx.size_map.get(int(media_size), []) if media_size and media_size > 0 else []
        if not pool and target_hex:
            # Avoid scanning tens of thousands of un-sized files unless very small index
            if idx.total_files <= 2000:
                pool = list(idx.rel_map.values())
        for rel in pool:
            if _sha256_rel(idx, rel) == target_hex:
                return rel, "tier3_sha256"

    return None, "unmatched"


def match_master_media(
    master_db: Path,
    media_dir: Path,
    report_path: Path | None = None,
    update_db: bool = True,
) -> dict[str, int]:
    """Resolve all media rows in `master_vault.sqlite` against `media_dir`.

    When `update_db=True`, stores canonical relative `Media/...` paths back onto rows
    whose path moved or normalized, and returns match counts by tier.
    """
    idx = build_media_index(media_dir)
    conn = sqlite3.connect(str(master_db))
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """
        SELECT uid, canon_jid, ts, from_me, msg_type,
               media_path, media_name, media_mime, media_size, media_hash
        FROM messages
        WHERE media_path IS NOT NULL
           OR (media_hash IS NOT NULL AND media_size > 0)
           OR media_mime IS NOT NULL
        """
    ).fetchall()

    stats = {
        "total_media_rows": len(rows),
        "tier1_path": 0,
        "tier1_sent_flip": 0,
        "tier2_filename": 0,
        "tier3_sha256": 0,
        "unmatched": 0,
        "disk_files": idx.total_files,
        "disk_bytes": idx.total_bytes,
    }
    unmatched_lines: list[str] = []
    updates: list[tuple[str, str]] = []

    for row in rows:
        raw_mp = str(row["media_path"] or "").replace("\\", "/").lstrip("/")
        # Never overwrite or mark unmatched zip-imported media stored under `_extras/`!
        if raw_mp.startswith("_extras/"):
            continue
        resolved, tier = resolve_single_media(
            idx=idx,
            raw_path=row["media_path"],
            media_name=row["media_name"],
            media_hash=row["media_hash"],
            media_size=row["media_size"],
            from_me=int(row["from_me"] or 0),
        )
        stats[tier] = stats.get(tier, 0) + 1
        if resolved:
            canonical = f"Media/{resolved}"
            if update_db and row["media_path"] != canonical:
                updates.append((canonical, row["uid"]))
        else:
            unmatched_lines.append(
                f"{row['uid']} | chat={row['canon_jid']} | ts={row['ts']} | "
                f"from_me={row['from_me']} | path={row['media_path']} | name={row['media_name']} | "
                f"size={row['media_size']} | mime={row['media_mime']}"
            )

    if update_db and updates:
        with conn:
            conn.executemany(
                "UPDATE messages SET media_path = ? WHERE uid = ?",
                updates,
            )
    conn.close()

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        header = [
            "WhatsApp Vault Builder - Unmatched Media Report",
            f"Media directory: {media_dir}",
            f"Disk files indexed: {idx.total_files:,} ({idx.total_bytes / (1024**3):.2f} GB)",
            f"Database media rows: {stats['total_media_rows']:,}",
            f"Matched Tier 1 (exact path): {stats['tier1_path']:,}",
            f"Matched Tier 1b (Sent toggle): {stats['tier1_sent_flip']:,}",
            f"Matched Tier 2 (filename): {stats['tier2_filename']:,}",
            f"Matched Tier 3 (SHA-256): {stats['tier3_sha256']:,}",
            f"Unmatched: {stats['unmatched']:,}",
            "-" * 80,
        ]
        report_path.write_text("\n".join(header + unmatched_lines), encoding="utf-8")

    return stats
