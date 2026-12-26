"""Non-secret encryption key history tracker for WTSB.

Stores ONLY safe metadata in `personal_data/key_history.json`:
  - `fingerprint`: first 10 hex chars of SHA-256(key_bytes) (never reversible!)
  - `label`, `source` (`keyring_dpapi` | `key_file` | `inline`), `status` (`active` | `old` | `failed`)
  - `addedAt`, `lastUsedOkAt`, `lastErrorAt`

Actual key material lives strictly in Windows Credential Manager (DPAPI) or `key_file`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import PERSONAL_DIR

HISTORY_PATH = PERSONAL_DIR / "key_history.json"
WRONG_KEY_MARKERS = (
    "wrong key",
    "invalid key",
    "mac check failed",
    "bad key",
    "decryption failed",
    "key mismatch",
    "padding is incorrect",
    "tag does not match",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def key_fingerprint(raw_hex_or_file: str) -> str:
    """Compute a short non-reversible SHA-256 fingerprint for safe UI display."""
    txt = (raw_hex_or_file or "").strip()
    p = Path(txt)
    if p.is_file():
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
    cleaned = re.sub(r"\s+", "", txt).lower()
    if not cleaned:
        return "unknown"
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:10]


def load_key_history() -> list[dict[str, Any]]:
    if not HISTORY_PATH.is_file():
        return []
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_key_history(entries: list[dict[str, Any]]) -> None:
    PERSONAL_DIR.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY_PATH.with_name(f"{HISTORY_PATH.name}.tmp")
    tmp.write_text(json.dumps(entries[:30], indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, HISTORY_PATH)


def record_key_event(
    raw_hex_or_file: str,
    status: str = "active",
    label: str = "",
    source: str = "inline",
) -> dict[str, Any]:
    """Record a key rotation, successful decrypt, or failed attempt (zero raw key saved!)."""
    fp = key_fingerprint(raw_hex_or_file)
    now = _utc_now()
    entries = load_key_history()

    if status == "active":
        for e in entries:
            if e.get("fingerprint") != fp and e.get("status") == "active":
                e["status"] = "old"

    hit = next((e for e in entries if e.get("fingerprint") == fp), None)
    if hit is None:
        hit = {
            "fingerprint": fp,
            "label": label or f"Key #{len(entries) + 1}",
            "source": source,
            "status": status,
            "addedAt": now,
            "lastUsedOkAt": now if status == "ok" else None,
            "lastErrorAt": now if status == "failed" else None,
        }
        entries.insert(0, hit)
    else:
        if label:
            hit["label"] = label
        if source:
            hit["source"] = source
        if status == "ok":
            hit["status"] = "active"
            hit["lastUsedOkAt"] = now
            for e in entries:
                if e.get("fingerprint") != fp and e.get("status") == "active":
                    e["status"] = "old"
        elif status == "failed":
            hit["lastErrorAt"] = now
            if hit.get("status") != "active":
                hit["status"] = "failed"
        elif status == "active":
            hit["status"] = "active"
        entries.remove(hit)
        entries.insert(0, hit)

    _save_key_history(entries)
    return hit


def is_wrong_key_error(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in WRONG_KEY_MARKERS)
