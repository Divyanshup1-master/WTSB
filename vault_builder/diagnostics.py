"""Structured diagnostics, atomic file writes, and self-audit checks for Vault Builder.

Generates `<vault_dir>/logs/vault_builder_latest.log` and `<vault_dir>/logs/vault_health_report.json`
so any future issue can be diagnosed immediately in one read.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import VaultConfig, run_doctor


def write_json_atomic(path: Path, data: Any, indent: int | None = 2) -> None:
    """Write JSON atomically via temp file + os.replace so crashes never corrupt state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    text = json.dumps(data, indent=indent, ensure_ascii=False)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def log_line(vault_dir: Path, message: str) -> None:
    if not str(vault_dir):
        return
    logs_dir = vault_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "vault_builder_latest.log"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {message}\n")


def run_vault_verification(cfg: VaultConfig) -> dict[str, Any]:
    """Audit `master_vault.sqlite`, `pwa_index/`, `Media/`, and `pull_issues.json` without modifying data."""
    vdir = cfg.vault_path
    report: dict[str, Any] = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "vaultDir": str(vdir),
        "doctor": run_doctor(),
        "disk": {},
        "masterDb": {"exists": cfg.master_db.is_file()},
        "pwaIndex": {"exists": (cfg.index_dir / "manifest.json").is_file()},
        "pullIssues": {"count": 0, "byNote": {}},
        "ok": True,
        "warnings": [],
    }

    if vdir.exists():
        usage = shutil.disk_usage(vdir)
        report["disk"] = {
            "totalGb": round(usage.total / (1024**3), 2),
            "freeGb": round(usage.free / (1024**3), 2),
        }
        if usage.free < 5 * (1024**3):
            report["warnings"].append(f"Low free disk space on {vdir}: {report['disk']['freeGb']} GB")

    # Inspect master_vault.sqlite
    if cfg.master_db.is_file():
        con = sqlite3.connect(f"file:{cfg.master_db}?mode=ro", uri=True)
        try:
            qcheck = con.execute("PRAGMA quick_check").fetchone()[0]
            chats_cnt = con.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            msgs_cnt = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            del_cnt = con.execute(
                "SELECT COUNT(*) FROM messages WHERE is_deleted=1 OR deleted_in_live_wa=1"
            ).fetchone()[0]
            calls_cnt = con.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
            report["masterDb"].update(
                {
                    "sizeMb": round(cfg.master_db.stat().st_size / (1024**2), 2),
                    "quickCheck": qcheck,
                    "chats": chats_cnt,
                    "messages": msgs_cnt,
                    "deletedPreserved": del_cnt,
                    "calls": calls_cnt,
                }
            )
            if qcheck != "ok":
                report["ok"] = False
                report["warnings"].append(f"master_vault.sqlite quick_check failed: {qcheck}")
        finally:
            con.close()
    else:
        report["warnings"].append("master_vault.sqlite not built yet.")

    # Inspect pwa_index/
    manifest_p = cfg.index_dir / "manifest.json"
    if manifest_p.is_file():
        m = json.loads(manifest_p.read_text(encoding="utf-8"))
        missing_files: list[str] = []
        for rel in [
            m.get("chatsFile"),
            m.get("callsFile"),
            m.get("statsFile"),
            m.get("thumbIndexFile"),
            *(m.get("smallChatBundles") or []),
            *(m.get("mediaBundles") or []),
            *(m.get("thumbPacks") or []),
            *(s.get("file") for s in (m.get("searchShards") or [])),
        ]:
            if rel and not (cfg.index_dir / rel).is_file():
                missing_files.append(str(rel))

        # Check large shard count on disk too
        chats_file = m.get("chatsFile")
        expected_large_shards = int(m.get("shardsCount") or 0)
        actual_large_shards = (
            sum(1 for _ in (cfg.index_dir / "shards").glob("chat_*.json"))
            if (cfg.index_dir / "shards").is_dir()
            else 0
        )
        expected_media_shards = int(m.get("mediaShardsCount") or 0)
        actual_media_shards = (
            sum(1 for _ in (cfg.index_dir / "media_shards").glob("m_*.json"))
            if (cfg.index_dir / "media_shards").is_dir()
            else 0
        )
        report["pwaIndex"].update(
            {
                "version": m.get("version"),
                "generatedAt": m.get("generatedAt"),
                "totalChats": m.get("totalChats"),
                "totalMessages": m.get("totalMessages"),
                "smallChatBundles": len(m.get("smallChatBundles") or []),
                "mediaBundles": len(m.get("mediaBundles") or []),
                "thumbPacks": len(m.get("thumbPacks") or []),
                "thumbIndexPresent": bool(m.get("thumbIndexFile") and (cfg.index_dir / m["thumbIndexFile"]).is_file()),
                "expectedLargeShards": expected_large_shards,
                "actualLargeShards": actual_large_shards,
                "expectedMediaShards": expected_media_shards,
                "actualMediaShards": actual_media_shards,
                "missingReferencedFiles": missing_files[:25],
                "chatsFileExists": bool(chats_file and (cfg.index_dir / chats_file).is_file()),
            }
        )
        if missing_files or actual_large_shards < expected_large_shards or actual_media_shards < expected_media_shards:
            report["ok"] = False
            report["warnings"].append(
                f"pwa_index mismatch: missing={len(missing_files)}, shards={actual_large_shards}/{expected_large_shards}, media_shards={actual_media_shards}/{expected_media_shards}"
            )
    else:
        report["warnings"].append("pwa_index/manifest.json not exported yet.")

    # Inspect pull_issues.json & 4-bucket thumb/media breakdown
    issues_p = vdir / "pull_issues.json"
    if issues_p.is_file():
        try:
            issues = json.loads(issues_p.read_text(encoding="utf-8"))
            by_note: dict[str, int] = {}
            for it in issues:
                note = str(it.get("note") or "unspecified")
                by_note[note] = by_note.get(note, 0) + 1
            report["pullIssues"] = {"count": len(issues), "byNote": by_note, "sample": issues[:10]}
        except Exception as exc:
            report["warnings"].append(f"Could not read pull_issues.json: {exc}")

    # 4-bucket thumbnail/media diagnostic summary
    thumb_stats_p = cfg.index_dir / "thumbs" / "thumb_stats.json"
    unmatched_rep_p = vdir / "unmatched_media_report.txt"
    buckets: dict[str, int] = {
        "missing_on_disk": 0,
        "zero_byte_or_stub": 0,
        "short_video_recovered_at_0s": 0,
        "corrupt_or_unsupported_codec": 0,
    }
    if thumb_stats_p.is_file():
        try:
            t_data = json.loads(thumb_stats_p.read_text(encoding="utf-8"))
            for k, v in (t_data.get("buckets") or {}).items():
                buckets[k] = int(v or 0)
        except Exception:
            pass
    if unmatched_rep_p.is_file() and buckets["missing_on_disk"] == 0:
        try:
            for line in unmatched_rep_p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "| size=0 |" in line:
                    buckets["zero_byte_or_stub"] += 1
                elif " | chat=" in line:
                    buckets["missing_on_disk"] += 1
        except Exception:
            pass
    report["mediaAndThumbsBreakdown"] = buckets

    return report


def write_health_report(
    cfg: VaultConfig,
    action: str,
    status: str = "ok",
    error: BaseException | None = None,
    extra: dict[str, Any] | None = None,
    precomputed_report: dict[str, Any] | None = None,
    skip_verify: bool = False,
) -> Path | None:
    """Persist structured health/error diagnostics into `<vault_dir>/logs/vault_health_report.json`."""
    if not cfg.vault_dir:
        return None
    vdir = cfg.vault_path
    vdir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any]
    if precomputed_report is not None:
        report = precomputed_report
    elif skip_verify:
        report = {
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "vaultDir": str(vdir),
            "ok": status == "ok",
            "warnings": [],
            "verifySkipped": True,
        }
    else:
        try:
            report = run_vault_verification(cfg)
        except Exception as exc:
            report = {"generatedAt": datetime.now(timezone.utc).isoformat(), "ok": False, "warnings": [str(exc)]}

    report["lastRun"] = {
        "action": action,
        "status": status,
        "pythonExe": sys.executable,
        "extra": extra or {},
    }
    if error is not None:
        report["ok"] = False
        report["lastRun"]["errorType"] = type(error).__name__
        report["lastRun"]["errorMessage"] = str(error)
        report["lastRun"]["traceback"] = traceback.format_exc()
        log_line(vdir, f"[ERROR] action={action} {type(error).__name__}: {error}")
    else:
        log_line(vdir, f"[OK] action={action} status={status}")

    out_path = vdir / "logs" / "vault_health_report.json"
    write_json_atomic(out_path, report)
    return out_path
