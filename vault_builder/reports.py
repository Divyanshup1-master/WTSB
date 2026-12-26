"""Background run reports, system telemetry, and AI-ready diagnostic snapshots for WTSB.

Every WTSB web-dashboard job (succeeded, failed, or stopped) automatically persists:
  - `<reports_dir>/runs/<YYYY-MM-DD_HH-MM-SS>_<action>_<status>.json`
  - `<reports_dir>/latest_run_report.json`
  - `<reports_dir>/runs_index.jsonl` (append-only history ledger)

When `vault_dir` is configured, `<reports_dir>` is `<vault_dir>/logs/`.
Otherwise it falls back to ignored `personal_data/logs/` so zero personal data mixes into source code.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import PERSONAL_DIR, VaultConfig, run_doctor
from .diagnostics import log_line, run_vault_verification, write_json_atomic

SAFE_REPORT_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.json$")
SCHEMA_VERSION = "wtsb-run-report/1.0"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", text).strip("_")[:40] or "job"


def _windows_memory_info() -> dict[str, int] | None:
    if os.name != "nt":
        return None
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            return {
                "totalMb": int(mem.ullTotalPhys // (1024 * 1024)),
                "freeMb": int(mem.ullAvailPhys // (1024 * 1024)),
                "usedPct": int(mem.dwMemoryLoad),
            }
    except Exception:
        return None
    return None


def get_system_snapshot(vault_dir: Path | None = None) -> dict[str, Any]:
    """Return lightweight technical host snapshot (CPU, RAM, disk, Python, OS)."""
    snap: dict[str, Any] = {
        "capturedAt": _utc_now(),
        "os": platform.platform(),
        "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "pythonExe": sys.executable,
        "cpuCount": os.cpu_count() or 1,
        "memory": _windows_memory_info(),
        "disk": {},
    }
    if vault_dir and vault_dir.exists():
        try:
            u = shutil.disk_usage(vault_dir)
            snap["disk"]["vault"] = {
                "path": str(vault_dir),
                "totalGb": round(u.total / (1024**3), 2),
                "freeGb": round(u.free / (1024**3), 2),
                "usedPct": round(((u.total - u.free) / u.total) * 100, 1) if u.total else 0,
            }
        except OSError:
            pass
    try:
        u_cwd = shutil.disk_usage(Path.cwd())
        snap["disk"]["workspace"] = {
            "path": str(Path.cwd()),
            "totalGb": round(u_cwd.total / (1024**3), 2),
            "freeGb": round(u_cwd.free / (1024**3), 2),
        }
    except OSError:
        pass
    return snap


def get_db_technical_info(cfg: VaultConfig) -> dict[str, Any]:
    """Read-only SQLite internals snapshot (journal mode, page size, table counts)."""
    if not cfg.vault_dir or not cfg.master_db.is_file():
        return {"exists": False}
    info: dict[str, Any] = {
        "exists": True,
        "path": str(cfg.master_db),
        "sizeMb": round(cfg.master_db.stat().st_size / (1024**2), 2),
    }
    try:
        con = sqlite3.connect(f"file:{cfg.master_db}?mode=ro", uri=True)
        try:
            info["journalMode"] = str(con.execute("PRAGMA journal_mode").fetchone()[0])
            info["pageSize"] = int(con.execute("PRAGMA page_size").fetchone()[0])
            info["pageCount"] = int(con.execute("PRAGMA page_count").fetchone()[0])
            info["freelistCount"] = int(con.execute("PRAGMA freelist_count").fetchone()[0])
            tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            info["tables"] = sorted(t for t in tables if not t.startswith("sqlite_"))
            row_counts: dict[str, int] = {}
            for tbl in ("chats", "messages", "calls", "media", "contacts"):
                if tbl in info["tables"]:
                    row_counts[tbl] = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            info["rowCounts"] = row_counts
        finally:
            con.close()
    except Exception as exc:
        info["error"] = str(exc)
    return info


def get_logs_root(cfg: VaultConfig) -> Path:
    if cfg.vault_dir:
        root = cfg.vault_path / "logs"
    else:
        root = PERSONAL_DIR / "logs"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_runs_dir(cfg: VaultConfig) -> Path:
    rdir = get_logs_root(cfg) / "runs"
    rdir.mkdir(parents=True, exist_ok=True)
    return rdir


def write_run_report(cfg: VaultConfig, report_data: dict[str, Any]) -> Path:
    """Persist a completed job report atomically and update index + latest pointer."""
    logs_root = get_logs_root(cfg)
    runs_dir = get_runs_dir(cfg)
    ts_tag = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    action_slug = _safe_slug(str(report_data.get("action") or "job"))
    status_slug = _safe_slug(str(report_data.get("status") or "done"))
    job_id = int(report_data.get("jobId") or 0)
    filename = f"{ts_tag}_j{job_id}_{action_slug}_{status_slug}.json"
    out_path = runs_dir / filename

    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "reportFile": filename,
        "reportPath": str(out_path),
        **report_data,
    }
    write_json_atomic(out_path, payload, indent=2)
    write_json_atomic(logs_root / "latest_run_report.json", payload, indent=2)

    index_entry = {
        "reportFile": filename,
        "reportPath": str(out_path),
        "jobId": job_id,
        "action": payload.get("action"),
        "label": payload.get("label"),
        "status": payload.get("status"),
        "exitCode": payload.get("exitCode"),
        "startedAt": payload.get("startedAt"),
        "finishedAt": payload.get("finishedAt"),
        "durationSec": payload.get("durationSec"),
        "warningCount": (payload.get("telemetry") or {}).get("warningCount", 0),
        "errorCount": (payload.get("telemetry") or {}).get("errorCount", 0),
        "totalLines": (payload.get("telemetry") or {}).get("totalLines", 0),
        "progressPct": (payload.get("progress") or {}).get("pct"),
        "errorPreview": ((payload.get("telemetry") or {}).get("errors") or [None])[0],
    }
    idx_path = logs_root / "runs_index.jsonl"
    with idx_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(index_entry, ensure_ascii=False) + "\n")

    if cfg.vault_dir:
        log_line(
            cfg.vault_path,
            f"[REPORT] action={payload.get('action')} status={payload.get('status')} "
            f"rc={payload.get('exitCode')} dur={payload.get('durationSec')}s "
            f"warns={index_entry['warningCount']} errs={index_entry['errorCount']} -> {filename}",
        )
    return out_path


def list_run_reports(cfg: VaultConfig, limit: int = 80) -> list[dict[str, Any]]:
    """Return newest-first list of saved background run reports."""
    logs_root = get_logs_root(cfg)
    idx_path = logs_root / "runs_index.jsonl"
    items: list[dict[str, Any]] = []
    if idx_path.is_file():
        cap = max(1, min(200, limit))
        try:
            raw_lines = [s for ln in idx_path.read_text(encoding="utf-8", errors="replace").splitlines() if (s := ln.strip())]
            for s in raw_lines[-cap:]:
                try:
                    items.append(json.loads(s))
                except json.JSONDecodeError:
                    continue
        except OSError:
            items = []

    if not items:
        runs_dir = get_runs_dir(cfg)
        for p in sorted(runs_dir.glob("*.json"), reverse=True)[:limit]:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                items.append(
                    {
                        "reportFile": p.name,
                        "reportPath": str(p),
                        "jobId": d.get("jobId"),
                        "action": d.get("action"),
                        "label": d.get("label"),
                        "status": d.get("status"),
                        "exitCode": d.get("exitCode"),
                        "startedAt": d.get("startedAt"),
                        "finishedAt": d.get("finishedAt"),
                        "durationSec": d.get("durationSec"),
                        "warningCount": (d.get("telemetry") or {}).get("warningCount", 0),
                        "errorCount": (d.get("telemetry") or {}).get("errorCount", 0),
                        "totalLines": (d.get("telemetry") or {}).get("totalLines", 0),
                        "progressPct": (d.get("progress") or {}).get("pct"),
                        "errorPreview": ((d.get("telemetry") or {}).get("errors") or [None])[0],
                    }
                )
            except Exception:
                continue
        return items[:limit]

    items.reverse()
    return items[: max(1, min(200, limit))]


def read_run_report(cfg: VaultConfig, name: str) -> tuple[Path, dict[str, Any]]:
    """Safely load a named report (or alias `latest`, `health`) without path traversal."""
    logs_root = get_logs_root(cfg)
    if name == "latest":
        path = logs_root / "latest_run_report.json"
    elif name == "health":
        path = logs_root / "vault_health_report.json"
    else:
        if not SAFE_REPORT_NAME_RE.match(name) or ".." in name or "/" in name or "\\" in name:
            raise ValueError("Invalid report filename.")
        path = get_runs_dir(cfg) / name
    if not path.is_file():
        raise FileNotFoundError(f"Report not found: {path.name}")
    return path, json.loads(path.read_text(encoding="utf-8"))


def write_diagnostic_snapshot(
    cfg: VaultConfig,
    key_status: dict[str, Any],
    adb_status: dict[str, Any] | None = None,
    drive_status: dict[str, Any] | None = None,
    recent_job: dict[str, Any] | None = None,
) -> Path:
    """Capture a complete point-in-time JSON snapshot for instant offline debugging."""
    t0 = _utc_now()
    vault_rep: dict[str, Any] = {}
    if cfg.vault_dir:
        try:
            vault_rep = run_vault_verification(cfg)
        except Exception as exc:
            vault_rep = {"ok": False, "warnings": [f"Verification error: {exc}"]}

    log_tail: list[str] = []
    log_path = get_logs_root(cfg) / "vault_builder_latest.log"
    if log_path.is_file():
        try:
            log_tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-150:]
        except OSError:
            pass

    payload: dict[str, Any] = {
        "jobId": 0,
        "action": "diagnostic-snapshot",
        "label": "Full Diagnostic Snapshot",
        "status": "succeeded" if vault_rep.get("ok", True) else "warnings",
        "exitCode": 0,
        "startedAt": t0,
        "finishedAt": _utc_now(),
        "durationSec": 0.0,
        "command": "wtsb diagnostic-snapshot (read-only)",
        "systemSnapshot": get_system_snapshot(cfg.vault_path if cfg.vault_dir else None),
        "doctor": run_doctor(),
        "keyStatus": key_status,
        "dbTechnical": get_db_technical_info(cfg),
        "vaultHealth": vault_rep,
        "adbStatus": adb_status,
        "driveStatus": drive_status,
        "lastDashboardJob": recent_job,
        "logTail": log_tail,
        "telemetry": {
            "totalLines": len(log_tail),
            "warningCount": len(vault_rep.get("warnings") or []),
            "errorCount": 0,
            "warnings": list(vault_rep.get("warnings") or [])[:50],
            "errors": [],
        },
        "progress": {"pct": 100.0, "label": "Snapshot saved", "unit": "snapshot"},
    }
    return write_run_report(cfg, payload)
