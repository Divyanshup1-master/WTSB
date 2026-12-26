"""Localhost-only zero-dependency web dashboard server for WTSB (WhatsApp Vault Builder).

Security & engineering guarantees:
- Binds strictly to `127.0.0.1` (never exposed to Wi-Fi/LAN).
- Validates `Host` header against `127.0.0.1:<port>` / `localhost:<port>` (DNS rebinding guard).
- Requires a random per-session `X-WTSB-Token` CSRF header on every POST request.
- Runs heavy CLI actions in a single subprocess (`python -u -m vault_builder ...`) with
  `stdin=DEVNULL` so jobs stream live output, can be stopped cleanly, and can never hang on `input()`.
- Real-time progress parser extracts `%`, `current/total`, throughput rate, ETA, and stage transitions
  from `adb_sync`, `thumbnailer`, `master_vault`, `exporter`, and `rclone`.
- Automatically persists a full structured background run report JSON for every job (success, failure,
  or stopped) plus on-demand diagnostic snapshots so issues can be read and fixed effortlessly later.
- Never returns encryption key contents or accepts raw 64-hex keys in CLI arguments (uses
  `WTSB_KEY_INPUT` child environment variable only).
- Enforces server-side `confirmCloud: true` for all Stage 3 Google Drive actions (`rclone copy` only).
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .config import BUILDER_ROOT, CONFIG_PATH, VaultConfig, load_config, remember_vault_dir, run_doctor, save_config
from .decryptor import HEX64_RE, load_key_from_keyring, save_key_to_keyring
from .key_history import is_wrong_key_error, load_key_history, record_key_event
from .import_recheck import fix_dedup_zip_media, fix_flip_sender, fix_merge_chats, recheck_imports, update_batch_mark
from .master_vault import preview_merge_diff, preview_zip_import
from .adb_sync import probe_phone_backup_status, scan_phone_media_diff
from .reports import (
    get_db_technical_info,
    get_logs_root,
    get_runs_dir,
    get_system_snapshot,
    list_run_reports,
    read_run_report,
    write_diagnostic_snapshot,
    write_run_report,
)

WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_LOG_LINES = 3000
MAX_JSON_BODY = 64 * 1024
MAX_STAGE_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB per dropped .zip/.txt

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

ACTIONS_REQUIRING_VAULT = {
    "pull-db",
    "pull-media",
    "preview-media",
    "decrypt",
    "merge-db",
    "import-zip",
    "import-zip-batch",
    "match-media",
    "thumbnails",
    "export",
    "update",
    "verify-vault",
    "export-chat",
    "drive",
}

DRIVE_ACTIONS = {"media", "cold", "ids", "index", "staged"}

# Real-time progress regexes matching WTSB modules & rclone output
RE_THUMBS = re.compile(r"thumbnails:\s*([\d,]+)\s*/\s*([\d,]+)", re.IGNORECASE)
RE_ADB_PROGRESS = re.compile(r"\[progress\]\s*([\d,]+)\s*/\s*([\d,]+)(?:\s*\(([^)]+)\))?", re.IGNORECASE)
RE_ADB_FOLDER = re.compile(r"^\[(\d+)/(\d+)\]\s*(?:\[([^\]]+)\]\s*)?(Syncing|Pulling|SKIP|DONE)\b(.*)$")
RE_STEP = re.compile(r"^\[Step\s+(\d+)/(\d+)\]\s*(.+)$", re.IGNORECASE)
RE_STAGE = re.compile(r"^===\s*Stage\s+(\d+)/(\d+):\s*(.+?)\s*===$", re.IGNORECASE)
RE_RCLONE_STEP = re.compile(r"^\[rclone\s+([a-z]+)\s+(\d+)/(\d+)\]\s*(.+)$", re.IGNORECASE)
RE_RCLONE_STATS = re.compile(
    r"Transferred:\s*[^,]+,\s*(\d+)%(?:,\s*([^,]+/s))?(?:,\s*ETA\s*([^\r\n,]+))?", re.IGNORECASE
)
RE_MSG_COUNTER = re.compile(r"\[(merge|export)\]\s*(processed|serialized)\s*([\d,]+)\s*messages", re.IGNORECASE)
RE_ERROR_LINE = re.compile(r"\[ERROR\]|\[FAIL\]|\[LEAK\]|Traceback|RuntimeError:|ValueError:|FileNotFoundError:|failed", re.IGNORECASE)
RE_WARN_LINE = re.compile(
    r"\[warn\]|\[WARN\]|\[GUARD\]|\bwarning:|unauthorized|mismatch|could not pull|failed to|(?<!_)skipped\s+(?:invalid|missing|corrupt)",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_hms() -> str:
    now = datetime.now()
    return now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}"


def _to_int(raw: str) -> int:
    return int(raw.replace(",", "").strip())


def _fmt_eta(seconds: float | None) -> str | None:
    if seconds is None or seconds < 0 or seconds > 86400 * 14:
        return None
    s = int(round(seconds))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m {sec:02d}s"
    h, mins = divmod(m, 60)
    return f"{h}h {mins:02d}m"


class _ProgressTracker:
    """Extracts live structured progress, throughput, ETA, stages, and warnings/errors."""

    def __init__(self, label: str, start_mono: float) -> None:
        self.start_mono = start_mono
        self.pct: float | None = None
        self.current: int | None = None
        self.total: int | None = None
        self.unit: str = ""
        self.label: str = label
        self.stage_index: int | None = None
        self.stage_total: int | None = None
        self.rate_val: float | None = None
        self.rate_label: str | None = None
        self.eta_sec: float | None = None
        self.eta_label: str | None = None
        self.peak_rate: float | None = None
        self._item_phase_start: float | None = None
        self._item_phase_key: str = ""
        self.stages: list[dict[str, Any]] = []
        self._current_stage_mono: float | None = None
        self.warning_count = 0
        self.error_count = 0
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def _enter_stage(self, stage_label: str, idx: int | None, tot: int | None, now_m: float) -> None:
        if self.stages and self._current_stage_mono is not None:
            self.stages[-1]["durationSec"] = round(max(0.0, now_m - self._current_stage_mono), 2)
        self.stages.append(
            {
                "label": stage_label[:120],
                "index": idx,
                "total": tot,
                "startedAt": _now_iso(),
                "durationSec": None,
            }
        )
        self._current_stage_mono = now_m
        self.stage_index = idx
        self.stage_total = tot
        self.label = stage_label[:120]

    def _update_item_rate(self, phase_key: str, cur: int, tot: int, unit: str, now_m: float) -> None:
        if self._item_phase_key != phase_key:
            self._item_phase_key = phase_key
            self._item_phase_start = self._current_stage_mono if self._current_stage_mono is not None else now_m
        self.current = cur
        self.total = tot
        self.unit = unit
        if tot > 0:
            self.pct = round(min(100.0, max(0.0, (cur / tot) * 100.0)), 1)
        elapsed = max(0.001, now_m - (self._item_phase_start or self.start_mono))
        if cur > 0 and elapsed >= 0.25:
            rate = cur / elapsed
            self.rate_val = round(rate, 1)
            self.rate_label = f"{rate:,.1f} {unit}/s"
            if self.peak_rate is None or rate > self.peak_rate:
                self.peak_rate = self.rate_val
            if tot > cur and rate > 0:
                self.eta_sec = round((tot - cur) / rate, 1)
                self.eta_label = _fmt_eta(self.eta_sec)
            elif tot > 0 and cur >= tot:
                self.eta_sec = 0.0
                self.eta_label = "0s"

    def ingest(self, line: str, now_m: float) -> None:
        s = line.strip()
        if not s:
            return

        if RE_ERROR_LINE.search(s):
            self.error_count += 1
            if len(self.errors) < 60:
                self.errors.append(s[:240])
        elif RE_WARN_LINE.search(s):
            self.warning_count += 1
            if len(self.warnings) < 60:
                self.warnings.append(s[:240])

        if m := RE_THUMBS.search(s):
            cur, tot = _to_int(m.group(1)), _to_int(m.group(2))
            self._update_item_rate("thumbs", cur, tot, "thumbs", now_m)
            self.label = f"Generating 160px .webp thumbnails ({cur:,}/{tot:,})"
            return

        if m := RE_ADB_PROGRESS.search(s):
            cur, tot = _to_int(m.group(1)), _to_int(m.group(2))
            extra = f" [{m.group(3)}]" if m.group(3) else ""
            self._update_item_rate(f"adb:{self.stage_index or 0}", cur, tot, "files", now_m)
            self.label = f"Pulling media files{extra}"
            return

        if m := RE_RCLONE_STATS.search(s):
            self.pct = float(m.group(1))
            self.unit = "%"
            if m.group(2):
                self.rate_label = m.group(2).strip()
            if m.group(3):
                self.eta_label = m.group(3).strip()
            return

        if m := RE_STEP.match(s):
            idx, tot, txt = int(m.group(1)), int(m.group(2)), m.group(3).strip()
            self._enter_stage(f"Step {idx}/{tot}: {txt}", idx, tot, now_m)
            if self.total is None or self._item_phase_key == "step":
                self._item_phase_key = "step"
                self.pct = round(((idx - 1) / max(1, tot)) * 100.0, 1) if idx > 1 else None
            return

        if m := RE_STAGE.match(s):
            idx, tot, txt = int(m.group(1)), int(m.group(2)), m.group(3).strip()
            self._enter_stage(f"Stage {idx}/{tot}: {txt}", idx, tot, now_m)
            self.pct = round(((idx - 1) / max(1, tot)) * 100.0, 1)
            return

        if m := RE_RCLONE_STEP.match(s):
            op, idx, tot, txt = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4).strip()
            self._enter_stage(f"rclone {op} {idx}/{tot}: {txt}", idx, tot, now_m)
            return

        if m := RE_ADB_FOLDER.match(s):
            idx, tot, stg, verb, rest = int(m.group(1)), int(m.group(2)), m.group(3) or "", m.group(4), m.group(5).strip()
            tag = f"{stg} · " if stg else ""
            self._enter_stage(f"Folder {idx}/{tot}: {tag}{verb} {rest[:50]}".strip(), idx, tot, now_m)
            self.pct = round((idx / max(1, tot)) * 100.0, 1)
            self.current = idx
            self.total = tot
            self.unit = "folders"
            return

        if m := RE_MSG_COUNTER.search(s):
            op, cnt = m.group(1).capitalize(), _to_int(m.group(3))
            elapsed = max(0.001, now_m - self.start_mono)
            rate = cnt / elapsed
            self.current = cnt
            self.total = None
            self.unit = "msgs"
            self.rate_val = round(rate, 1)
            self.rate_label = f"{rate:,.0f} msgs/s"
            self.label = f"{op}: processed {cnt:,} messages"

    def finalize(self, status: str, now_m: float) -> None:
        if self.stages and self._current_stage_mono is not None:
            self.stages[-1]["durationSec"] = round(max(0.0, now_m - self._current_stage_mono), 2)
        if status == "succeeded":
            self.pct = 100.0
            self.eta_sec = 0.0
            self.eta_label = "0s"

    def to_progress_dict(self) -> dict[str, Any]:
        return {
            "pct": self.pct,
            "current": self.current,
            "total": self.total,
            "unit": self.unit,
            "label": self.label,
            "stageIndex": self.stage_index,
            "stageTotal": self.stage_total,
            "rateLabel": self.rate_label,
            "etaSec": self.eta_sec,
            "etaLabel": self.eta_label,
            "stages": self.stages,
        }

    def to_telemetry_dict(self, total_lines: int) -> dict[str, Any]:
        return {
            "totalLines": total_lines,
            "warningCount": self.warning_count,
            "errorCount": self.error_count,
            "warnings": self.warnings,
            "errors": self.errors,
            "peakRate": self.peak_rate,
        }


def _detect_key_status(cfg: VaultConfig) -> dict[str, Any]:
    """Return key presence metadata without ever exposing the secret key value."""
    in_keyring = load_key_from_keyring() is not None
    key_file_path = Path(cfg.key_file) if cfg.key_file else None
    key_file_exists = bool(key_file_path and key_file_path.is_file())
    if in_keyring:
        source = "keyring_dpapi"
        label = "Saved in Windows Credential Manager (DPAPI)"
    elif key_file_exists:
        source = "key_file"
        label = "Key file found on disk"
    else:
        source = "missing"
        label = "No saved key detected"
    return {
        "source": source,
        "label": label,
        "available": in_keyring or key_file_exists,
        "inKeyring": in_keyring,
        "keyFileExists": key_file_exists,
    }


def _read_cached_health_report(cfg: VaultConfig) -> dict[str, Any] | None:
    if not cfg.vault_dir:
        return None
    rep_path = cfg.vault_path / "logs" / "vault_health_report.json"
    if not rep_path.is_file():
        return None
    try:
        return json.loads(rep_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _get_vault_quick_info(cfg: VaultConfig) -> dict[str, Any]:
    if not cfg.vault_dir:
        return {"configured": False, "exists": False}
    vdir = cfg.vault_path
    exists = vdir.exists()
    disk = None
    if exists:
        try:
            usage = shutil.disk_usage(vdir)
            disk = {
                "totalGb": round(usage.total / (1024**3), 2),
                "freeGb": round(usage.free / (1024**3), 2),
            }
        except OSError:
            disk = None
    return {
        "configured": True,
        "exists": exists,
        "masterDbExists": cfg.master_db.is_file(),
        "rawDbExists": cfg.raw_db.is_file(),
        "crypt15Exists": (cfg.db_dir / "msgstore.db.crypt15").is_file(),
        "vcfExists": cfg.vcf_path.is_file(),
        "indexExists": (cfg.index_dir / "manifest.json").is_file(),
        "mediaDirExists": cfg.media_dir.is_dir(),
        "driveMapExists": cfg.drive_json_path.is_file(),
        "logsExists": (vdir / "logs" / "vault_builder_latest.log").is_file(),
        "exportsDirExists": (vdir / "Chat_Exports").is_dir(),
        "disk": disk,
    }


def _probe_adb_devices() -> dict[str, Any]:
    exe = shutil.which("adb")
    if not exe:
        return {
            "adbInstalled": False,
            "ready": [],
            "unauthorized": [],
            "offline": [],
            "message": "adb is not installed or not in PATH.",
        }
    try:
        res = subprocess.run(
            [exe, "devices", "-l"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except Exception as exc:
        return {
            "adbInstalled": True,
            "ready": [],
            "unauthorized": [],
            "offline": [],
            "message": f"adb check failed: {exc}",
        }
    ready, unauth, offline = [], [], []
    for line in (res.stdout or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = next((p.split(":", 1)[1] for p in parts[2:] if p.startswith("model:")), "")
        entry = {"serial": serial, "model": model.replace("_", " ")}
        if state == "device":
            ready.append(entry)
        elif state == "unauthorized":
            unauth.append(entry)
        elif state == "offline":
            offline.append(entry)
    if ready:
        msg = f"Connected: {ready[0]['model'] or ready[0]['serial']} ({ready[0]['serial']})"
    elif unauth:
        msg = "Phone detected but unauthorized — unlock phone and tap Allow USB Debugging."
    elif offline:
        msg = "Phone detected offline — replug USB cable or toggle USB Debugging."
    else:
        msg = "No phone detected. Plug in via USB (File Transfer mode) with USB Debugging ON."
    return {
        "adbInstalled": True,
        "ready": ready,
        "unauthorized": unauth,
        "offline": offline,
        "message": msg,
    }


def _probe_drive_status(cfg: VaultConfig) -> dict[str, Any]:
    exe = shutil.which("rclone")
    if not exe:
        return {
            "rcloneInstalled": False,
            "remote": cfg.drive_remote,
            "folder": cfg.drive_folder,
            "remoteConfigured": False,
            "remotes": [],
            "message": "rclone is not installed or not in PATH.",
        }
    try:
        res = subprocess.run([exe, "listremotes"], capture_output=True, text=True, timeout=8)
        remotes = [ln.strip().rstrip(":") for ln in (res.stdout or "").splitlines() if ln.strip()]
        configured = cfg.drive_remote.rstrip(":") in remotes
        msg = (
            f"Remote '{cfg.drive_remote}:' is configured."
            if configured
            else f"Remote '{cfg.drive_remote}:' not found yet. Click Configure rclone Remote first."
        )
        return {
            "rcloneInstalled": True,
            "remote": cfg.drive_remote,
            "folder": cfg.drive_folder,
            "remoteConfigured": configured,
            "remotes": remotes,
            "message": msg,
        }
    except Exception as exc:
        return {
            "rcloneInstalled": True,
            "remote": cfg.drive_remote,
            "folder": cfg.drive_folder,
            "remoteConfigured": False,
            "remotes": [],
            "message": f"rclone check failed: {exc}",
        }


def _search_chats_readonly(cfg: VaultConfig, query: str, limit: int = 40) -> list[dict[str, Any]]:
    if not cfg.vault_dir or not cfg.master_db.is_file():
        return []
    lim = max(1, min(100, limit))
    q = (query or "").strip()
    con = sqlite3.connect(f"file:{cfg.master_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        if q:
            like = f"%{q}%"
            rows = con.execute(
                """
                SELECT c.canon_jid, COALESCE(NULLIF(c.name, ''), c.canon_jid) AS display_name,
                       c.is_group, COUNT(m.uid) AS msg_count
                FROM chats c
                LEFT JOIN messages m ON m.canon_jid = c.canon_jid
                WHERE LOWER(COALESCE(c.name, '')) LIKE LOWER(?) OR LOWER(c.canon_jid) LIKE LOWER(?)
                GROUP BY c.canon_jid
                ORDER BY msg_count DESC, c.sort_ts DESC
                LIMIT ?
                """,
                (like, like, lim),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT c.canon_jid, COALESCE(NULLIF(c.name, ''), c.canon_jid) AS display_name,
                       c.is_group, COUNT(m.uid) AS msg_count
                FROM chats c
                JOIN messages m ON m.canon_jid = c.canon_jid
                GROUP BY c.canon_jid
                ORDER BY msg_count DESC, c.sort_ts DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        return [
            {
                "jid": str(r["canon_jid"]),
                "name": str(r["display_name"]),
                "isGroup": bool(r["is_group"]),
                "msgCount": int(r["msg_count"] or 0),
            }
            for r in rows
        ]
    finally:
        con.close()


def _sibling_viewer_launcher() -> Path | None:
    cand = BUILDER_ROOT.parent / "vault_viewer" / "Start_Viewer.bat"
    return cand if cand.is_file() else None


class JobManager:
    """Thread-safe single-job subprocess runner with live progress parser & auto JSON reports."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._job_id = 0
        self._action = ""
        self._label = ""
        self._status = "idle"
        self._exit_code: int | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._start_mono: float = 0.0
        self._duration_sec: float | None = None
        self._pid: int | None = None
        self._stop_requested = False
        self._lines: deque[tuple[int, str, str]] = deque(maxlen=MAX_LOG_LINES)
        self._next_seq = 0
        self._command_preview = ""
        self._env_keys_used: list[str] = []
        self._tracker = _ProgressTracker("Idle", time.monotonic())
        self._last_report_path: str | None = None
        self._last_report_file: str | None = None

    def _append_line(self, text: str, parse: bool = True) -> None:
        cleaned = text.rstrip("\r\n")
        ts = _now_hms()
        self._lines.append((self._next_seq, ts, cleaned))
        self._next_seq += 1
        if parse:
            self._tracker.ingest(cleaned, time.monotonic())

    def is_running(self) -> bool:
        with self._lock:
            return self._status == "running"

    def snapshot(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            items = [(seq, ts, txt) for seq, ts, txt in self._lines if seq >= since]
            elapsed = (
                round(max(0.0, time.monotonic() - self._start_mono), 1)
                if self._status == "running"
                else self._duration_sec
            )
            return {
                "id": self._job_id,
                "action": self._action,
                "label": self._label,
                "command": self._command_preview,
                "envKeysUsed": list(self._env_keys_used),
                "pid": self._pid,
                "pythonExe": sys.executable,
                "cwd": str(BUILDER_ROOT),
                "status": self._status,
                "exitCode": self._exit_code,
                "startedAt": self._started_at,
                "finishedAt": self._finished_at,
                "elapsedSec": elapsed,
                "durationSec": self._duration_sec,
                "nextCursor": self._next_seq,
                "totalLines": self._next_seq,
                "lines": [txt for _seq, _ts, txt in items],
                "entries": [{"seq": seq, "ts": ts, "text": txt} for seq, ts, txt in items],
                "progress": self._tracker.to_progress_dict(),
                "telemetry": self._tracker.to_telemetry_dict(self._next_seq),
                "wrongKeyDetected": any(
                    ("[WRONG_KEY]" in txt) or is_wrong_key_error(txt) for _seq, _ts, txt in self._lines
                ),
                "lastReportPath": self._last_report_path,
                "lastReportFile": self._last_report_file,
            }

    def start(
        self,
        action: str,
        label: str,
        cli_args: list[str],
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._status == "running":
                raise RuntimeError(f"Another job is already running: {self._label or self._action}")

            self._job_id += 1
            job_id = self._job_id
            self._action = action
            self._label = label
            self._status = "running"
            self._exit_code = None
            self._started_at = _now_iso()
            self._finished_at = None
            self._start_mono = time.monotonic()
            self._duration_sec = None
            self._stop_requested = False
            self._lines.clear()
            self._next_seq = 0
            self._last_report_path = None
            self._last_report_file = None
            self._env_keys_used = sorted((extra_env or {}).keys())
            self._tracker = _ProgressTracker(label, self._start_mono)
            self._command_preview = "wtsb " + " ".join(cli_args)
            self._append_line(f"=== Starting: {label} ===", parse=False)
            self._append_line(f"$ {self._command_preview}", parse=False)

            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            if extra_env:
                env.update(extra_env)

            cmd = [sys.executable, "-u", "-m", "vault_builder", *cli_args]
            creationflags = 0
            if os.name == "nt":
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(BUILDER_ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    creationflags=creationflags,
                )
            except Exception as exc:
                self._status = "failed"
                self._exit_code = -1
                self._finished_at = _now_iso()
                self._duration_sec = round(max(0.0, time.monotonic() - self._start_mono), 2)
                self._append_line(f"[ERROR] Failed to launch job: {exc}", parse=True)
                self._persist_report_locked()
                raise

            self._proc = proc
            self._pid = proc.pid

        t = threading.Thread(target=self._reader_loop, args=(job_id, proc), daemon=True)
        t.start()
        return self.snapshot(since=0)

    def _persist_report_locked(self) -> None:
        """Build & save full background JSON report for this completed job (called while locked or with snapshot)."""
        try:
            cfg = load_config()
            tail_limit = 500 if self._status == "failed" else 250
            tail = [f"[{ts}] {txt}" for _seq, ts, txt in list(self._lines)[-tail_limit:]]
            report_payload: dict[str, Any] = {
                "jobId": self._job_id,
                "action": self._action,
                "label": self._label,
                "status": self._status,
                "exitCode": self._exit_code,
                "command": self._command_preview,
                "envKeysUsed": list(self._env_keys_used),
                "pid": self._pid,
                "pythonExe": sys.executable,
                "cwd": str(BUILDER_ROOT),
                "startedAt": self._started_at,
                "finishedAt": self._finished_at,
                "durationSec": self._duration_sec,
                "progress": self._tracker.to_progress_dict(),
                "telemetry": self._tracker.to_telemetry_dict(self._next_seq),
                "systemSnapshot": get_system_snapshot(cfg.vault_path if cfg.vault_dir else None),
                "keyStatus": _detect_key_status(cfg),
                "vaultHealthReportPath": (
                    str(cfg.vault_path / "logs" / "vault_health_report.json")
                    if cfg.vault_dir and (cfg.vault_path / "logs" / "vault_health_report.json").is_file()
                    else None
                ),
                "outputTail": tail,
            }
            out_path = write_run_report(cfg, report_payload)
            self._last_report_path = str(out_path)
            self._last_report_file = out_path.name
            self._append_line(f"[REPORT] Saved background report -> {out_path}", parse=False)
        except Exception as exc:
            self._append_line(f"[REPORT WARN] Could not write background report: {exc}", parse=False)

    def _reader_loop(self, job_id: int, proc: subprocess.Popen[str]) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                with self._lock:
                    if self._job_id != job_id:
                        break
                    self._append_line(line, parse=True)
        except Exception as exc:
            with self._lock:
                if self._job_id == job_id:
                    self._append_line(f"[STREAM ERROR] {exc}", parse=True)
        finally:
            rc = proc.wait()
            with self._lock:
                if self._job_id == job_id:
                    now_m = time.monotonic()
                    self._exit_code = rc
                    self._finished_at = _now_iso()
                    self._duration_sec = round(max(0.0, now_m - self._start_mono), 2)
                    self._proc = None
                    if self._stop_requested:
                        self._status = "stopped"
                        self._append_line("=== Job stopped by user ===", parse=False)
                    elif rc == 0:
                        self._status = "succeeded"
                        self._append_line(f"=== Finished OK (exit 0, {self._duration_sec:.2f}s) ===", parse=False)
                    else:
                        self._status = "failed"
                        self._append_line(f"=== Finished with error (exit {rc}, {self._duration_sec:.2f}s) ===", parse=False)
                    self._tracker.finalize(self._status, now_m)
                    self._persist_report_locked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if not proc or self._status != "running":
                return self.snapshot(since=max(0, self._next_seq - 20))
            self._stop_requested = True
            self._append_line("=== Stopping job... ===", parse=False)
            pid = proc.pid

        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                )
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return self.snapshot(since=max(0, self._next_seq - 20))


def _file_meta(p: Path) -> str:
    try:
        st = p.stat()
        mb = st.st_size / (1024 * 1024)
        dt = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        return f"{mb:.1f} MB • {dt}"
    except OSError:
        return "unreadable"


def _build_preflight_checks(cfg: VaultConfig, adb_info: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fast read-only per-step precondition & error checks for every dashboard action."""
    adb = adb_info if adb_info is not None else _probe_adb_devices()
    key = _detect_key_status(cfg)
    vault_ok = bool(cfg.vault_dir and cfg.vault_path.exists())
    free_gb = None
    if vault_ok:
        try:
            free_gb = round(shutil.disk_usage(cfg.vault_path).free / (1024**3), 1)
        except OSError:
            free_gb = None

    crypt_p = cfg.db_dir / "msgstore.db.crypt15" if cfg.vault_dir else None
    has_crypt = bool(crypt_p and crypt_p.is_file())
    has_raw_db = bool(cfg.vault_dir and cfg.raw_db.is_file())
    has_vcf = bool(cfg.vault_dir and cfg.vcf_path.is_file())
    has_master = bool(cfg.vault_dir and cfg.master_db.is_file())
    has_media = bool(cfg.vault_dir and cfg.media_dir.is_dir())
    has_index = bool(cfg.vault_dir and (cfg.index_dir / "manifest.json").is_file())
    has_ffmpeg = shutil.which("ffmpeg") is not None
    has_rclone = shutil.which("rclone") is not None

    ready_serials = {d["serial"] for d in (adb.get("ready") or [])}
    selected = cfg.selected_phone_serial.strip()
    phone_ready = bool(ready_serials) and (not selected or selected in ready_serials)
    phone_msg = (
        f"Ready: {selected or next(iter(ready_serials))}"
        if phone_ready
        else (
            f"Selected phone '{selected}' not connected/authorized"
            if selected
            else (adb.get("message") or "No phone connected")
        )
    )

    def _entry(level: str, summary: str, hints: list[str] | None = None) -> dict[str, Any]:
        return {"level": level, "ok": level != "block", "summary": summary, "hints": hints or []}

    # Phone sync
    pull_db_hints = []
    if not adb.get("adbInstalled"):
        pull_db = _entry("block", "adb missing from PATH", ["Install Android platform-tools and reopen WTSB."])
        pull_media = _entry("block", "adb missing from PATH", ["Install Android platform-tools."])
    elif not phone_ready:
        pull_db = _entry("block", phone_msg, ["Connect via USB (File Transfer), unlock, enable USB Debugging."])
        pull_media = _entry("block", phone_msg, ["Connect the selected phone via USB first."])
    else:
        if not vault_ok:
            pull_db_hints.append("Set vault_dir in Settings first.")
        if free_gb is not None and free_gb < 2.0:
            pull_db_hints.append(f"Low disk space ({free_gb} GB free).")
        pull_db = _entry("block" if not vault_ok else ("warn" if pull_db_hints else "ok"),
                         f"{phone_msg} • Vault {'OK' if vault_ok else 'missing'}", pull_db_hints)
        pm_hints = []
        if free_gb is not None and free_gb < 5.0:
            pm_hints.append(f"Low free disk space ({free_gb} GB free). Large video pulls may fill the drive.")
        pull_media = _entry("block" if not vault_ok else ("warn" if pm_hints else "ok"),
                            f"{phone_msg} • Free disk {free_gb if free_gb is not None else '?'} GB", pm_hints)

    # Decrypt
    dec_hints = []
    if not vault_ok:
        decrypt_c = _entry("block", "Vault folder not set", ["Set vault_dir in Settings."])
    elif not has_crypt:
        decrypt_c = _entry("block", "msgstore.db.crypt15 missing", ["Run Pull DB + Contacts or enter a custom input path."])
    elif not key["available"]:
        decrypt_c = _entry("warn", f"Backup ready ({_file_meta(crypt_p)}) • Paste key to run",
                           ["No saved key detected — paste 64-digit key override or save in Settings."])
    else:
        decrypt_c = _entry("ok", f"Backup ready ({_file_meta(crypt_p)}) • Key: {key['source']}", dec_hints)

    # Merge DB
    if not vault_ok:
        merge_c = _entry("block", "Vault folder not set", ["Set vault_dir in Settings."])
    elif not has_raw_db:
        merge_c = _entry("block", "Decrypted msgstore.db not found", ["Run Decrypt .crypt15 Backup first or pass a custom .db path."])
    else:
        m_hints = [] if has_vcf else ["contacts.vcf missing — names will fall back to WhatsApp DB / phone numbers."]
        merge_c = _entry("ok" if has_vcf else "warn",
                         f"msgstore.db ready ({_file_meta(cfg.raw_db)}) • VCF {'found' if has_vcf else 'absent'}",
                         m_hints)

    # Import ZIP
    import_c = _entry(
        "ok" if vault_ok else "block",
        "Enter .zip/_chat.txt path and target chat/JID" if vault_ok else "Vault folder not set",
        ["Unicode spaces in Indian WhatsApp exports are normalized automatically."] if vault_ok else ["Set vault_dir in Settings."],
    )

    # Media Matcher
    if not has_master or not has_media:
        missing = [x for ok, x in ((has_master, "master_vault.sqlite"), (has_media, "Media/")) if not ok]
        match_c = _entry("block", f"Missing: {', '.join(missing)}", ["Run Merge DB and Pull Media first."])
    else:
        match_c = _entry("ok", "master_vault.sqlite and Media/ ready")

    # Thumbnails
    if not has_master or not has_media:
        thumb_c = _entry("block", "Needs master_vault.sqlite + Media/", ["Complete DB merge and media pull first."])
    elif not has_ffmpeg:
        thumb_c = _entry("warn", "ffmpeg missing — photos work, videos skipped", ["Install ffmpeg to extract video frame previews."])
    else:
        thumb_c = _entry("ok", f"master_vault + Media/ + ffmpeg ready ({cfg.thumb_workers} workers)")

    # Export PWA Index
    if not has_master:
        export_c = _entry("block", "master_vault.sqlite missing", ["Merge a decrypted WhatsApp DB first."])
    else:
        eh = [] if has_media else ["Media/ not found — skip matching if exporting text-only."]
        export_c = _entry("ok" if has_media else "warn",
                          f"master_vault ready ({_file_meta(cfg.master_db)})", eh)

    # Export single chat
    export_chat_c = _entry(
        "ok" if has_master else "block",
        "Read-only export ready" if has_master else "master_vault.sqlite missing",
        [] if has_master else ["Build master_vault.sqlite before exporting transcripts."],
    )

    # Cloud Drive
    if not has_rclone:
        drive_c = _entry("block", "rclone missing from PATH", ["Install rclone before Stage 3 uploads."])
    else:
        dh = []
        if not has_index:
            dh.append("pwa_index/manifest.json not built yet.")
        if not has_media:
            dh.append("Media/ folder not found locally.")
        drive_c = _entry("warn" if dh else "ok",
                         f"rclone installed • Target {cfg.drive_remote}:{cfg.drive_folder}", dh)

    phone_backup: dict[str, Any] | None = None
    if phone_ready:
        active_serial = selected or next(iter(ready_serials))
        phone_backup = probe_phone_backup_status(serial=active_serial, vault_dir=cfg.vault_path if vault_ok else None)

    return {
        "checkedAt": _now_iso(),
        "adb": adb,
        "selectedPhoneSerial": selected,
        "phoneProfiles": dict(cfg.phone_profiles or {}),
        "phoneBackup": phone_backup,
        "keyStatus": key,
        "disk": {"freeGb": free_gb} if free_gb is not None else None,
        "checks": {
            "pullDb": pull_db,
            "pullMedia": pull_media,
            "decrypt": decrypt_c,
            "mergeDb": merge_c,
            "importZip": import_c,
            "matchMedia": match_c,
            "thumbnails": thumb_c,
            "export": export_c,
            "exportChat": export_chat_c,
            "drive": drive_c,
        },
    }


def _safe_serial(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if not re.match(r"^[A-Za-z0-9._:\-]+$", s):
        raise ValueError("Invalid phone ADB serial format.")
    return s


def build_cli_command(action: str, options: dict[str, Any], cfg: VaultConfig) -> tuple[str, list[str], dict[str, str]]:
    """Validate dashboard request and build safe `(label, cli_args, extra_env)` tuple."""
    if action in ACTIONS_REQUIRING_VAULT and not cfg.vault_dir.strip():
        raise ValueError("Vault folder is not configured yet. Set it in Settings first.")

    extra_env: dict[str, str] = {}
    key_info = _detect_key_status(cfg)

    def _attach_key_if_needed(required: bool) -> None:
        raw_key = str(options.get("key") or "").strip()
        if raw_key:
            cleaned = re.sub(r"\s+", "", raw_key)
            if HEX64_RE.match(cleaned) or Path(raw_key).is_file():
                extra_env["WTSB_KEY_INPUT"] = cleaned.lower() if HEX64_RE.match(cleaned) else raw_key
                return
            raise ValueError("Invalid key: expected 64 hexadecimal digits or an existing key file path.")
        if required and not key_info["available"]:
            raise ValueError(
                "No 64-digit encryption key saved yet. Paste it in the key field or save it in Settings."
            )

    if action == "doctor":
        return ("Doctor Check", ["doctor"], extra_env)

    if action == "verify-vault":
        return ("Verify Vault Health", ["verify-vault"], extra_env)

    if action == "check-leaks":
        custom_path = str(options.get("path") or "").strip()
        args = ["check-leaks"]
        if custom_path:
            args.extend(["--path", custom_path])
        return ("Secret & Leak Guard", args, extra_env)

    def _safe_copy_name(raw: Any) -> str:
        s = str(raw or "").strip()
        if not s:
            return ""
        cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", s).strip("._-")[:50]
        return cleaned

    if action == "pull-db":
        args = ["pull-db"]
        serial = _safe_serial(options.get("serial") or cfg.selected_phone_serial)
        if serial:
            args.extend(["--serial", serial])
        cname = _safe_copy_name(options.get("copyName"))
        if cname:
            args.extend(["--copy-name", cname])
        if options.get("skipContacts"):
            args.append("--skip-contacts")
        lbl = f"ADB Pull DB + Contacts ({cname or serial})" if (cname or serial) else "ADB Pull DB + Contacts"
        return (lbl, args, extra_env)

    if action == "preview-media":
        args = ["preview-media"]
        serial = _safe_serial(options.get("serial") or cfg.selected_phone_serial)
        if serial:
            args.extend(["--serial", serial])
        return ("Preview Media Changes (0 Bytes)", args, extra_env)

    if action == "pull-media":
        update_mode = bool(options.get("update", True))
        args = ["pull-media"]
        if update_mode:
            args.append("--update")
        serial = _safe_serial(options.get("serial") or cfg.selected_phone_serial)
        if serial:
            args.extend(["--serial", serial])
        cname = _safe_copy_name(options.get("copyName"))
        if cname:
            args.extend(["--copy-name", cname])
        if options.get("noArchiveConflicts"):
            args.append("--no-archive-conflicts")
        lbl = "ADB Pull / Resume Media (Delta)" if update_mode else "ADB Pull Media (Full Scan)"
        if cname:
            lbl += f" • {cname}"
        return (lbl, args, extra_env)

    if action == "decrypt":
        _attach_key_if_needed(required=True)
        args = ["decrypt"]
        inp = str(options.get("input") or "").strip()
        out = str(options.get("output") or "").strip()
        if inp:
            args.extend(["--input", inp])
        if out:
            args.extend(["--output", out])
        return ("Decrypt .crypt15 Backup", args, extra_env)

    if action == "merge-db":
        args = ["merge-db"]
        src = str(options.get("source") or "").strip()
        if src:
            args.extend(["--source", src])
        if options.get("noAntiDelete"):
            args.append("--no-anti-delete")
        if options.get("forceSamePhone"):
            args.append("--force-same-phone")
        cname = _safe_copy_name(options.get("copyName"))
        if cname:
            args.extend(["--copy-name", cname])
        return ("Merge DB (Anti-Delete)" if not options.get("noAntiDelete") else "Merge DB", args, extra_env)

    if action == "import-zip":
        path_val = str(options.get("path") or "").strip().strip('"')
        chat_val = str(options.get("chat") or "").strip()
        me_val = str(options.get("me") or "You").strip() or "You"
        my_phone_val = str(options.get("myPhone") or cfg.my_phone_number or "").strip()
        if not path_val:
            raise ValueError("Path to .zip or _chat.txt is required.")
        if not my_phone_val:
            raise ValueError(
                "Enter your own phone number first (required so WTSB knows which messages are yours and auto-detects the chat)."
            )
        args = ["import-zip", path_val, "--me", me_val, "--my-phone", my_phone_val]
        if chat_val:
            args.extend(["--chat", chat_val])
        if options.get("rebuildIndex"):
            args.append("--rebuild-index")
        return (f"Import Chat Export ({chat_val or 'auto-detect'})", args, extra_env)

    if action == "import-zip-batch":
        raw_items = options.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("Select or drop at least one .zip or .txt file first.")
        my_phone_val = str(options.get("myPhone") or cfg.my_phone_number or "").strip()
        if not my_phone_val:
            raise ValueError(
                "Enter your own phone number first (required so WTSB knows which messages are yours and auto-detects each chat)."
            )
        clean_items: list[dict[str, str]] = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            pv = str(it.get("path") or "").strip().strip('"')
            cv = str(it.get("chat") or "").strip()
            if not pv:
                continue
            clean_items.append({"path": pv, "chat": cv})
        if not clean_items:
            raise ValueError("Select or drop at least one valid .zip or .txt file.")
        batch_dir = cfg.zip_imports_dir / "_batch_jobs"
        batch_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        mf_path = batch_dir / f"batch_{stamp}.json"
        mf_path.write_text(json.dumps(clean_items, ensure_ascii=False, indent=2), encoding="utf-8")
        me_val = str(options.get("me") or "You").strip() or "You"
        args = ["import-zip-batch", "--manifest", str(mf_path), "--me", me_val, "--my-phone", my_phone_val]
        if options.get("rebuildIndex", True):
            args.append("--rebuild-index")
        return (f"Batch Import ({len(clean_items)} file{'s' if len(clean_items) != 1 else ''})", args, extra_env)

    if action == "match-media":
        return ("3-Tier Media Matcher", ["match-media"], extra_env)

    if action == "thumbnails":
        workers = int(options.get("workers") or cfg.thumb_workers or 4)
        workers = max(1, min(8, workers))
        args = ["thumbnails", "--workers", str(workers)]
        limit_raw = options.get("limit")
        if limit_raw is not None and str(limit_raw).strip() != "":
            lim = int(limit_raw)
            if lim <= 0:
                raise ValueError("Thumbnail limit must be a positive number.")
            args.extend(["--limit", str(lim)])
        return (f"Generate Thumbnails ({workers} workers)", args, extra_env)

    if action == "export":
        args = ["export"]
        if options.get("skipMatch"):
            args.append("--skip-match")
        if options.get("skipThumbs"):
            args.append("--skip-thumbs")
        return ("Build / Rebuild PWA Index", args, extra_env)

    if action == "update":
        skip_db = bool(options.get("skipDb"))
        skip_contacts = bool(options.get("skipContacts"))
        no_pull_media = bool(options.get("noPullMedia"))
        if skip_db and skip_contacts and no_pull_media:
            raise ValueError("Keep at least one item checked (Messages DB, Contacts, or Media).")
        if not skip_db:
            _attach_key_if_needed(required=True)
        args = ["update"]
        if skip_db:
            args.append("--skip-db")
        if skip_contacts:
            args.append("--skip-contacts")
        if options.get("reuseLocalDb"):
            args.append("--reuse-local-db")
        if no_pull_media:
            args.append("--no-pull-media")
        if options.get("skipThumbs"):
            args.append("--skip-thumbs")
        if options.get("forceSamePhone"):
            args.append("--force-same-phone")
        if options.get("noArchiveConflicts"):
            args.append("--no-archive-conflicts")
        cname = _safe_copy_name(options.get("copyName"))
        if cname:
            args.extend(["--copy-name", cname])
        serial = _safe_serial(options.get("serial") or cfg.selected_phone_serial)
        if serial:
            args.extend(["--serial", serial])
        return (f"Automatic Update ({cname})" if cname else "Automatic Update", args, extra_env)

    if action == "export-chat":
        chat_val = str(options.get("chat") or "").strip()
        fmt = str(options.get("format") or "html").strip().lower()
        if not chat_val:
            raise ValueError("Choose a chat or enter a contact name / JID.")
        if fmt not in ("html", "txt"):
            raise ValueError("Format must be 'html' or 'txt'.")
        return (f"Export Transcript ({fmt.upper()})", ["export-chat", chat_val, "--format", fmt], extra_env)

    if action == "drive":
        if options.get("confirmCloud") is not True:
            raise ValueError("Cloud Mode is locked. Type CLOUD in the Cloud Drive tab to unlock.")
        sub = str(options.get("subaction") or "").strip().lower()
        if sub not in DRIVE_ACTIONS:
            raise ValueError(f"Unsupported Drive action: {sub}")
        args = ["drive", sub]
        if sub == "ids" and options.get("rebuildIndex"):
            args.append("--rebuild-index")
        labels = {
            "cold": "Drive Upload: Cold Backup (rclone copy)",
            "media": "Drive Upload: Media/ (rclone copy + check)",
            "ids": "Drive Fetch File IDs (lsjson)",
            "index": "Drive Upload: pwa_index/ (manifest last)",
            "staged": "Drive Upload: Full 4-Stage Copy",
        }
        return (labels[sub], args, extra_env)

    raise ValueError(f"Unknown action: {action}")


def create_app_server(port: int = 8765, bind_host: str = "127.0.0.1") -> tuple[ThreadingHTTPServer, str, JobManager]:
    """Create configured `ThreadingHTTPServer` bound strictly to localhost."""
    csrf_token = secrets.token_urlsafe(24)
    jobs = JobManager()

    class WtsbHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").lower().strip()
            actual_port = self.server.server_port  # type: ignore[attr-defined]
            allowed = {
                f"127.0.0.1:{actual_port}",
                f"localhost:{actual_port}",
                "127.0.0.1",
                "localhost",
            }
            return host in allowed

        def _check_csrf(self) -> bool:
            provided = self.headers.get("X-WTSB-Token") or ""
            return hmac.compare_digest(provided, csrf_token)

        def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(raw, "application/json; charset=utf-8", status=status)

        def _read_json(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length") or "0"
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length < 0 or length > MAX_JSON_BODY:
                raise ValueError("Request body too large.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                self._send_json({"error": "Forbidden host header"}, status=HTTPStatus.FORBIDDEN)
                return

            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/favicon.ico":
                self._send_bytes(b"", "image/x-icon", status=204)
                return

            if path in STATIC_FILES:
                filename, ctype = STATIC_FILES[path]
                fpath = WEB_DIR / filename
                if not fpath.is_file():
                    self._send_json({"error": f"UI asset missing: {filename}"}, status=500)
                    return
                content = fpath.read_bytes()
                if filename == "index.html":
                    content = content.replace(b"__WTSB_CSRF_TOKEN__", csrf_token.encode("ascii"))
                self._send_bytes(content, ctype, status=200)
                return

            if path == "/api/status":
                cfg = load_config()
                viewer_bat = _sibling_viewer_launcher()
                logs_root = get_logs_root(cfg)
                self._send_json(
                    {
                        "app": "WTSB",
                        "bind": f"http://127.0.0.1:{self.server.server_port}",  # type: ignore[attr-defined]
                        "configPath": str(CONFIG_PATH),
                        "logsRoot": str(logs_root),
                        "runsDir": str(get_runs_dir(cfg)),
                        "config": asdict(cfg),
                        "keyStatus": _detect_key_status(cfg),
                        "vault": _get_vault_quick_info(cfg),
                        "healthReport": _read_cached_health_report(cfg),
                        "viewerAvailable": viewer_bat is not None,
                        "job": jobs.snapshot(since=0),
                    }
                )
                return

            if path == "/api/system":
                cfg = load_config()
                self._send_json(
                    {
                        "system": get_system_snapshot(cfg.vault_path if cfg.vault_dir else None),
                        "dbTechnical": get_db_technical_info(cfg),
                        "logsRoot": str(get_logs_root(cfg)),
                        "runsDir": str(get_runs_dir(cfg)),
                    }
                )
                return

            if path == "/api/reports":
                cfg = load_config()
                lim_raw = (qs.get("limit") or ["80"])[0]
                try:
                    lim = int(lim_raw)
                except ValueError:
                    lim = 80
                self._send_json(
                    {
                        "logsRoot": str(get_logs_root(cfg)),
                        "runsDir": str(get_runs_dir(cfg)),
                        "latestExists": (get_logs_root(cfg) / "latest_run_report.json").is_file(),
                        "healthExists": (get_logs_root(cfg) / "vault_health_report.json").is_file(),
                        "reports": list_run_reports(cfg, limit=lim),
                    }
                )
                return

            if path == "/api/reports/view":
                cfg = load_config()
                name = (qs.get("name") or ["latest"])[0]
                try:
                    rpath, data = read_run_report(cfg, name)
                    self._send_json({"name": rpath.name, "path": str(rpath), "report": data})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, status=404)
                return

            if path == "/api/doctor":
                self._send_json({"doctor": run_doctor(), "checkedAt": _now_iso()})
                return

            if path == "/api/keys/history":
                self._send_json({"history": load_key_history()})
                return

            if path == "/api/sync-records":
                cfg = load_config()
                rec_dir = cfg.sync_records_dir if cfg.vault_dir else None
                records: list[dict[str, Any]] = []
                pending = {"pendingCount": 0, "pendingBytes": 0, "updatedAt": None}
                if rec_dir and rec_dir.is_dir():
                    lp = cfg.cloud_pending_path
                    if lp.is_file():
                        try:
                            lraw = json.loads(lp.read_text(encoding="utf-8"))
                            pending = {
                                "pendingCount": int(lraw.get("pendingCount") or 0),
                                "pendingBytes": int(lraw.get("pendingBytes") or 0),
                                "updatedAt": lraw.get("updatedAt"),
                            }
                        except Exception:
                            pass
                    for p in sorted(rec_dir.glob("*_record.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:50]:
                        try:
                            d = json.loads(p.read_text(encoding="utf-8"))
                            records.append(
                                {
                                    "file": p.name,
                                    "path": str(p),
                                    "copyName": d.get("copyName"),
                                    "recordedAt": d.get("recordedAt"),
                                    "addedCount": len(d.get("added_new") or []),
                                    "identicalCount": int(d.get("identical_skipped") or 0),
                                    "conflictCount": len(d.get("conflict_archived") or []),
                                    "preservedDeletedCount": len(d.get("preserved_deleted_from_phone") or []),
                                    "failedCount": len(d.get("failed_skipped") or []),
                                }
                            )
                        except Exception:
                            continue
                self._send_json({"records": records, "cloudPending": pending, "dir": str(rec_dir or "")})
                return

            if path == "/api/sync-records/view":
                cfg = load_config()
                name = (qs.get("name") or [""])[0]
                if not name or ".." in name or "/" in name or "\\" in name or not name.endswith(".json"):
                    self._send_json({"error": "Invalid sync record filename."}, status=400)
                    return
                rp = cfg.sync_records_dir / name if cfg.vault_dir else None
                if not rp or not rp.is_file():
                    self._send_json({"error": "Sync record not found."}, status=404)
                    return
                self._send_json({"file": name, "path": str(rp), "record": json.loads(rp.read_text(encoding="utf-8"))})
                return

            if path == "/api/adb/status":
                self._send_json(_probe_adb_devices())
                return

            if path == "/api/preflight":
                cfg = load_config()
                self._send_json(_build_preflight_checks(cfg))
                return

            if path == "/api/drive/status":
                cfg = load_config()
                self._send_json(_probe_drive_status(cfg))
                return

            if path == "/api/chats":
                cfg = load_config()
                q = (qs.get("q") or [""])[0]
                lim_raw = (qs.get("limit") or ["40"])[0]
                try:
                    lim = int(lim_raw)
                except ValueError:
                    lim = 40
                self._send_json({"chats": _search_chats_readonly(cfg, q, lim)})
                return

            if path == "/api/imports/recheck":
                cfg = load_config()
                if not cfg.vault_dir or not cfg.master_db.is_file():
                    self._send_json(
                        {
                            "totalImportedChats": 0,
                            "alignmentIssues": [],
                            "duplicateChats": [],
                            "duplicateMedia": {"folderCount": 0, "duplicateGroups": 0, "duplicateFiles": 0, "wasteBytes": 0, "samples": []},
                            "batches": [],
                            "issueCount": 0,
                        }
                    )
                    return
                include_disk = ((qs.get("disk") or ["1"])[0]) != "0"
                try:
                    res = recheck_imports(
                        cfg.master_db,
                        extras_zip_dir=cfg.zip_imports_dir,
                        my_name=cfg.my_export_names,
                        my_phone=cfg.my_phone_number or None,
                        include_disk_dups=include_disk,
                    )
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/logs/tail":
                cfg = load_config()
                lines: list[str] = []
                log_path = get_logs_root(cfg) / "vault_builder_latest.log"
                if log_path.is_file():
                    try:
                        all_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                        lines = all_lines[-200:]
                    except OSError:
                        lines = []
                self._send_json({"path": str(log_path), "lines": lines})
                return

            if path == "/api/jobs/current":
                since_raw = (qs.get("since") or ["0"])[0]
                try:
                    since = max(0, int(since_raw))
                except ValueError:
                    since = 0
                self._send_json(jobs.snapshot(since=since))
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_host():
                self._send_json({"error": "Forbidden host header"}, status=HTTPStatus.FORBIDDEN)
                return
            if not self._check_csrf():
                self._send_json({"error": "Invalid or missing X-WTSB-Token CSRF header."}, status=HTTPStatus.FORBIDDEN)
                return

            path = urlparse(self.path).path

            # Raw binary streaming endpoint for drag-and-drop multi-file .zip / .txt (must precede _read_json!)
            if path == "/api/zip/stage-upload":
                cfg = load_config()
                if not cfg.vault_dir:
                    self._send_json({"error": "Set Vault folder in Settings first."}, status=400)
                    return
                raw_name = unquote(self.headers.get("X-Filename") or "export.zip")
                safe_base = Path(raw_name.replace("\\", "/")).name
                safe_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", safe_base).strip(" .") or "export.zip"
                ext = Path(safe_base).suffix.lower()
                if ext not in (".zip", ".txt"):
                    self._send_json({"error": f"Only .zip and .txt files are allowed (got '{ext or 'none'}')."}, status=400)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json({"error": "Invalid Content-Length header."}, status=400)
                    return
                if length <= 0 or length > MAX_STAGE_UPLOAD_BYTES:
                    self._send_json({"error": "File is empty or exceeds 2 GB staging limit."}, status=400)
                    return
                staged_dir = cfg.zip_imports_dir / "_staged"
                staged_dir.mkdir(parents=True, exist_ok=True)
                target = staged_dir / safe_base
                if target.exists():
                    stem, suf = target.stem, target.suffix
                    target = staged_dir / f"{stem}_{datetime.now().strftime('%H%M%S_%f')}{suf}"
                tmp_target = target.with_name(f"{target.name}.part")
                remaining = length
                try:
                    with tmp_target.open("wb") as out_f:
                        while remaining > 0:
                            chunk = self.rfile.read(min(1024 * 1024, remaining))
                            if not chunk:
                                break
                            out_f.write(chunk)
                            remaining -= len(chunk)
                    if remaining != 0:
                        tmp_target.unlink(missing_ok=True)
                        self._send_json({"error": "Upload interrupted before finishing."}, status=400)
                        return
                    os.replace(tmp_target, target)
                except Exception as exc:
                    tmp_target.unlink(missing_ok=True)
                    self._send_json({"error": f"Could not stage dropped file: {exc}"}, status=500)
                    return
                self._send_json({"path": str(target), "name": target.name, "size": int(target.stat().st_size), "staged": True})
                return

            try:
                body = self._read_json()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/jobs/run":
                cfg = load_config()
                action = str(body.get("action") or "").strip()
                options = body.get("options") or {}
                if not isinstance(options, dict):
                    self._send_json({"error": "options must be an object"}, status=400)
                    return
                try:
                    label, cli_args, extra_env = build_cli_command(action, options, cfg)
                    snap = jobs.start(action, label, cli_args, extra_env=extra_env)
                    self._send_json(snap, status=202)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=409)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/jobs/stop":
                self._send_json(jobs.stop())
                return

            if path == "/api/reports/snapshot":
                cfg = load_config()
                adb_info = _probe_adb_devices() if body.get("includeAdb", True) else None
                drive_info = _probe_drive_status(cfg) if body.get("includeDrive", False) else None
                out_p = write_diagnostic_snapshot(
                    cfg,
                    key_status=_detect_key_status(cfg),
                    adb_status=adb_info,
                    drive_status=drive_info,
                    recent_job=jobs.snapshot(since=max(0, jobs.snapshot(since=0)["totalLines"] - 50)),
                )
                self._send_json({"saved": True, "reportFile": out_p.name, "reportPath": str(out_p)})
                return

            if path == "/api/config":
                cur = load_config()
                vault_dir = str(body.get("vault_dir", cur.vault_dir)).strip().strip('"')
                key_file = str(body.get("key_file", cur.key_file)).strip().strip('"')
                drive_remote = str(body.get("drive_remote", cur.drive_remote)).strip().rstrip(":") or "gdrive"
                drive_folder = str(body.get("drive_folder", cur.drive_folder)).strip().strip("/")
                try:
                    workers = int(body.get("thumb_workers", cur.thumb_workers))
                except (TypeError, ValueError):
                    self._send_json({"error": "thumb_workers must be a number between 1 and 8."}, status=400)
                    return
                workers = max(1, min(8, workers))
                updated = VaultConfig(
                    vault_dir=vault_dir,
                    key_file=key_file,
                    drive_remote=drive_remote,
                    drive_folder=drive_folder,
                    thumb_workers=workers,
                    selected_phone_serial=cur.selected_phone_serial,
                    phone_profiles=dict(cur.phone_profiles or {}),
                    recent_vault_dirs=list(cur.recent_vault_dirs or []),
                    last_zip_dir=cur.last_zip_dir,
                    last_export_dir=cur.last_export_dir,
                    last_copy_name=cur.last_copy_name,
                    my_phone_number=str(body.get("my_phone_number", cur.my_phone_number)).strip(),
                    my_export_names=str(body.get("my_export_names", cur.my_export_names)).strip() or "You",
                )
                remember_vault_dir(updated, vault_dir)
                save_config(updated)
                self._send_json(
                    {
                        "saved": True,
                        "config": asdict(updated),
                        "keyStatus": _detect_key_status(updated),
                        "vault": _get_vault_quick_info(updated),
                    }
                )
                return

            if path == "/api/phones/profile":
                cur = load_config()
                try:
                    serial = _safe_serial(body.get("serial"))
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                label = str(body.get("label") or "").strip()[:60]
                set_active = bool(body.get("setActive", True))
                profiles = dict(cur.phone_profiles or {})
                if serial and label:
                    profiles[serial] = label
                elif serial and body.get("remove"):
                    profiles.pop(serial, None)
                updated = VaultConfig(
                    vault_dir=cur.vault_dir,
                    key_file=cur.key_file,
                    drive_remote=cur.drive_remote,
                    drive_folder=cur.drive_folder,
                    thumb_workers=cur.thumb_workers,
                    selected_phone_serial=serial if set_active else cur.selected_phone_serial,
                    phone_profiles=profiles,
                    recent_vault_dirs=list(cur.recent_vault_dirs or []),
                    last_zip_dir=cur.last_zip_dir,
                    last_export_dir=cur.last_export_dir,
                    last_copy_name=cur.last_copy_name,
                    my_phone_number=cur.my_phone_number,
                    my_export_names=cur.my_export_names,
                )
                save_config(updated)
                self._send_json(
                    {
                        "saved": True,
                        "selectedPhoneSerial": updated.selected_phone_serial,
                        "phoneProfiles": updated.phone_profiles,
                    }
                )
                return

            if path in ("/api/key/save", "/api/keys/save"):
                cfg = load_config()
                raw_key = str(body.get("key") or "")
                label = str(body.get("label") or "").strip()[:60]
                cleaned = re.sub(r"\s+", "", raw_key)
                if not HEX64_RE.match(cleaned):
                    self._send_json(
                        {"error": "Expected a 64-character hexadecimal backup key (spaces are allowed)."},
                        status=400,
                    )
                    return
                saved_kr = save_key_to_keyring(cleaned.lower())
                saved_source = "keyring_dpapi"
                if not saved_kr:
                    if cfg.key_file:
                        kf = Path(cfg.key_file)
                        kf.parent.mkdir(parents=True, exist_ok=True)
                        kf.write_text(cleaned.lower(), encoding="utf-8")
                        saved_source = "key_file"
                    else:
                        self._send_json(
                            {"error": "Windows keyring unavailable and key_file path not configured in Settings."},
                            status=500,
                        )
                        return
                entry = record_key_event(cleaned.lower(), status="active", label=label, source=saved_source)
                self._send_json(
                    {
                        "saved": True,
                        "source": saved_source,
                        "entry": entry,
                        "keyStatus": _detect_key_status(cfg),
                        "history": load_key_history(),
                    }
                )
                return

            if path == "/api/update/preview-media":
                cfg = load_config()
                if not cfg.vault_dir:
                    self._send_json({"error": "Vault folder not configured yet."}, status=400)
                    return
                try:
                    serial = _safe_serial(body.get("serial") or cfg.selected_phone_serial) or None
                    diff = scan_phone_media_diff(cfg.vault_path, serial=serial)
                    self._send_json(diff)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/update/preview-db":
                cfg = load_config()
                if not cfg.vault_dir:
                    self._send_json({"error": "Vault folder not configured yet."}, status=400)
                    return
                try:
                    src = Path(str(body.get("source") or cfg.raw_db))
                    diff = preview_merge_diff(cfg.master_db, src)
                    self._send_json(diff)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/pick-file":
                cfg = load_config()
                purpose = str(body.get("purpose") or "zip").strip().lower()
                init_dir = str(cfg.last_zip_dir or "").strip()
                if not init_dir or not Path(init_dir).is_dir():
                    dl = Path.home() / "Downloads"
                    init_dir = str(dl if dl.is_dir() else Path.home())
                if purpose == "zip":
                    ft_json = json.dumps([
                        ["WhatsApp Export (.zip / .txt)", "*.zip *.txt"],
                        ["ZIP Archives", "*.zip"],
                        ["Text Transcripts", "*.txt"],
                        ["All Files", "*.*"],
                    ])
                    dlg_title = "Open WhatsApp Export (.zip or .txt)"
                else:
                    ft_json = json.dumps([["All Files", "*.*"]])
                    dlg_title = "Select File"
                picker_code = (
                    "import json, sys, tkinter as tk; "
                    "from tkinter import filedialog; "
                    "r = tk.Tk(); r.withdraw(); "
                    "r.attributes('-topmost', True); "
                    "ps = filedialog.askopenfilenames(parent=r, title=sys.argv[1], initialdir=sys.argv[2], "
                    "filetypes=[tuple(x) for x in json.loads(sys.argv[3])]); "
                    "r.destroy(); "
                    "print(json.dumps(list(ps)), end='')"
                )
                try:
                    res = subprocess.run(
                        [sys.executable, "-c", picker_code, dlg_title, init_dir, ft_json],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=300,
                    )
                    if res.returncode != 0:
                        raise RuntimeError((res.stderr or "dialog failed").strip()[:180])
                    raw_out = (res.stdout or "[]").strip()
                    chosen_list = json.loads(raw_out) if raw_out else []
                except Exception as exc:
                    self._send_json(
                        {"error": f"Native file dialog unavailable ({exc}). Drag & drop or paste paths manually."},
                        status=400,
                    )
                    return

                if not chosen_list:
                    self._send_json({"cancelled": True, "paths": [], "files": []})
                    return
                file_items: list[dict[str, Any]] = []
                for p_str in chosen_list:
                    cp = Path(str(p_str))
                    sz = int(cp.stat().st_size) if cp.is_file() else 0
                    file_items.append({"path": str(cp), "name": cp.name, "size": sz, "staged": False})
                first_p = Path(str(chosen_list[0]))
                if purpose == "zip" and first_p.parent.is_dir():
                    cfg.last_zip_dir = str(first_p.parent)
                    save_config(cfg)
                self._send_json(
                    {
                        "cancelled": False,
                        "path": file_items[0]["path"],
                        "name": file_items[0]["name"],
                        "paths": [f["path"] for f in file_items],
                        "files": file_items,
                    }
                )
                return

            if path == "/api/zip/preview":
                cfg = load_config()
                zp = str(body.get("path") or "").strip().strip('"')
                chat_q = str(body.get("chat") or "").strip()
                me_name = str(body.get("me") or "You").strip() or "You"
                my_phone = str(body.get("myPhone") or cfg.my_phone_number or "").strip()
                if not zp:
                    self._send_json({"error": "Provide a .zip or .txt file path."}, status=400)
                    return
                if not my_phone:
                    self._send_json(
                        {"error": "Enter your own phone number first (required so WTSB knows which messages are yours and auto-detects the chat)."},
                        status=400,
                    )
                    return
                if my_phone != cfg.my_phone_number or (me_name and me_name != cfg.my_export_names):
                    cfg.my_phone_number = my_phone
                    if me_name:
                        cfg.my_export_names = me_name
                    save_config(cfg)
                try:
                    res = preview_zip_import(
                        cfg.master_db,
                        Path(zp),
                        chat_q or None,
                        my_name=me_name,
                        my_phone=my_phone,
                    )
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/imports/flip-sender":
                cfg = load_config()
                if jobs.is_running():
                    self._send_json({"error": "Wait until the running job finishes."}, status=409)
                    return
                jid = str(body.get("jid") or "").strip()
                senders = body.get("senders") or []
                if not jid or not isinstance(senders, list):
                    self._send_json({"error": "Provide jid and senders list."}, status=400)
                    return
                try:
                    res = fix_flip_sender(cfg.master_db, jid, [str(s) for s in senders])
                    if body.get("saveAliases", True):
                        cur_list = [x.strip() for x in (cfg.my_export_names or "").split(",") if x.strip()]
                        for sn in res["senders"]:
                            if not any(x.lower() == sn.lower() for x in cur_list):
                                cur_list.append(sn)
                        cfg.my_export_names = ", ".join(cur_list) or "You"
                        save_config(cfg)
                    self._send_json({**res, "myExportNames": cfg.my_export_names})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/imports/merge-chats":
                cfg = load_config()
                if jobs.is_running():
                    self._send_json({"error": "Wait until the running job finishes."}, status=409)
                    return
                src_jid = str(body.get("sourceJid") or "").strip()
                dst_jid = str(body.get("targetJid") or "").strip()
                if not src_jid or not dst_jid:
                    self._send_json({"error": "Provide both sourceJid and targetJid."}, status=400)
                    return
                try:
                    res = fix_merge_chats(cfg.master_db, src_jid, dst_jid)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/imports/dedup-media":
                cfg = load_config()
                if jobs.is_running():
                    self._send_json({"error": "Wait until the running job finishes."}, status=409)
                    return
                try:
                    res = fix_dedup_zip_media(cfg.master_db, cfg.vault_path)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/imports/rename-batch":
                cfg = load_config()
                if jobs.is_running():
                    self._send_json({"error": "Wait until the running job finishes."}, status=409)
                    return
                try:
                    bid = int(body.get("batchId"))
                    mark = str(body.get("mark") or "").strip()
                    res = update_batch_mark(cfg.master_db, bid, mark)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            if path == "/api/phones/new-vault":
                cur = load_config()
                pname = str(body.get("name") or "").strip()
                slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", pname).strip("_")[:40]
                if not slug:
                    self._send_json({"error": "Enter a name for the new phone backup (e.g. Old_Phone or Family_Phone)."}, status=400)
                    return
                custom_dir = str(body.get("vaultDir") or "").strip().strip('"')
                if custom_dir:
                    new_dir = Path(custom_dir)
                elif cur.vault_dir:
                    new_dir = cur.phone_profiles_dir / slug
                else:
                    self._send_json({"error": "Set a base Vault folder in Settings first or enter a custom folder path."}, status=400)
                    return
                new_dir.mkdir(parents=True, exist_ok=True)
                (new_dir / "Databases").mkdir(parents=True, exist_ok=True)
                (new_dir / "Media").mkdir(parents=True, exist_ok=True)
                (new_dir / "_extras").mkdir(parents=True, exist_ok=True)
                if cur.vault_dir:
                    remember_vault_dir(cur, cur.vault_dir)
                remember_vault_dir(cur, str(new_dir))
                if body.get("switchNow", True):
                    cur.vault_dir = str(new_dir)
                    cur.key_file = str(new_dir / "key_64digit.txt")
                save_config(cur)
                self._send_json({"created": str(new_dir), "switched": bool(body.get("switchNow", True)), "config": asdict(cur)})
                return

            if path == "/api/vault/switch":
                cur = load_config()
                target_dir = str(body.get("vaultDir") or "").strip().strip('"')
                if not target_dir or not Path(target_dir).exists():
                    self._send_json({"error": f"Folder not found: {target_dir}"}, status=404)
                    return
                if cur.vault_dir:
                    remember_vault_dir(cur, cur.vault_dir)
                remember_vault_dir(cur, target_dir)
                cur.vault_dir = target_dir
                save_config(cur)
                self._send_json({"switched": target_dir, "config": asdict(cur)})
                return

            if path == "/api/open-folder":
                cfg = load_config()
                target_key = str(body.get("target") or "vault").strip().lower()
                folder_map: dict[str, Path | None] = {
                    "vault": cfg.vault_path if cfg.vault_dir else None,
                    "databases": cfg.db_dir if cfg.vault_dir else None,
                    "media": cfg.media_dir if cfg.vault_dir else None,
                    "index": cfg.index_dir if cfg.vault_dir else None,
                    "extras": cfg.extras_dir if cfg.vault_dir else None,
                    "zip_imports": cfg.zip_imports_dir if cfg.vault_dir else None,
                    "snapshots": cfg.snapshots_dir if cfg.vault_dir else None,
                    "conflicts": cfg.conflicts_dir if cfg.vault_dir else None,
                    "phone_profiles": cfg.phone_profiles_dir if cfg.vault_dir else None,
                    "exports": cfg.chat_exports_dir if cfg.vault_dir else None,
                    "sync_records": cfg.sync_records_dir if cfg.vault_dir else None,
                    "logs": get_logs_root(cfg),
                    "runs": get_runs_dir(cfg),
                    "reports": get_runs_dir(cfg),
                    "builder": BUILDER_ROOT,
                }
                if target_key not in folder_map:
                    self._send_json({"error": f"Invalid folder target: {target_key}"}, status=400)
                    return
                dest = folder_map[target_key]
                if not dest:
                    self._send_json({"error": "Vault folder not configured yet."}, status=400)
                    return
                if target_key in ("extras", "zip_imports", "snapshots", "conflicts", "phone_profiles", "exports", "sync_records"):
                    dest.mkdir(parents=True, exist_ok=True)
                if not dest.exists():
                    self._send_json({"error": f"Folder does not exist yet: {dest}"}, status=404)
                    return
                if os.name == "nt":
                    os.startfile(str(dest))  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(dest)])
                else:
                    subprocess.Popen(["xdg-open", str(dest)])
                self._send_json({"opened": str(dest)})
                return

            if path == "/api/launch-viewer":
                viewer_bat = _sibling_viewer_launcher()
                if not viewer_bat:
                    self._send_json({"error": "Sibling vault_viewer/Start_Viewer.bat not found."}, status=404)
                    return
                if os.name == "nt":
                    subprocess.Popen(
                        ["cmd.exe", "/c", "start", "", str(viewer_bat)],
                        cwd=str(viewer_bat.parent),
                    )
                self._send_json({"launched": str(viewer_bat)})
                return

            if path == "/api/drive/configure":
                if body.get("confirmCloud") is not True:
                    self._send_json(
                        {"error": "Cloud Mode is locked. Type CLOUD in the Cloud Drive tab first."},
                        status=400,
                    )
                    return
                exe = shutil.which("rclone")
                if not exe:
                    self._send_json({"error": "rclone is not installed or not in PATH."}, status=400)
                    return
                cfg = load_config()
                safe_remote = re.sub(r"[^a-zA-Z0-9_-]", "", cfg.drive_remote) or "gdrive"
                if os.name == "nt":
                    cmd_str = (
                        f"echo IMPORTANT: Use your OWN Google Cloud Desktop OAuth Client ID and Secret for '{safe_remote}'! "
                        f"&& echo. && rclone config"
                    )
                    subprocess.Popen(["cmd.exe", "/k", cmd_str], creationflags=subprocess.CREATE_NEW_CONSOLE)
                self._send_json({"launched": True, "remote": safe_remote})
                return

            if path == "/api/shutdown":
                if jobs.is_running():
                    self._send_json({"error": "Stop the running job before shutting down WTSB."}, status=409)
                    return
                self._send_json({"shuttingDown": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            self._send_json({"error": "Not found"}, status=404)

    try:
        server = ThreadingHTTPServer((bind_host, port), WtsbHandler)
    except OSError:
        server = ThreadingHTTPServer((bind_host, 0), WtsbHandler)
    return server, csrf_token, jobs


def run_web_ui(port: int = 8765, open_browser: bool = True) -> None:
    mimetypes.init()
    server, _token, _jobs = create_app_server(port=port, bind_host="127.0.0.1")
    actual_port = server.server_port
    url = f"http://127.0.0.1:{actual_port}/"
    print("=" * 68)
    print("  WTSB — Local Web Dashboard (127.0.0.1 ONLY / Offline-Safe)")
    print(f"  Open in browser: {url}")
    print("  Press Ctrl+C here to stop the dashboard.")
    print("=" * 68)
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down WTSB Web Dashboard...")
    finally:
        server.server_close()
