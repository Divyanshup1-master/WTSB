"""Self-healing ADB puller for WhatsApp DB, contacts VCF, and ordered Media/."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contacts_vcf import merge_vcf_files
from .diagnostics import write_json_atomic

PHONE_WA_ROOT = "/sdcard/Android/media/com.whatsapp/WhatsApp"
PHONE_MEDIA_ROOT = f"{PHONE_WA_ROOT}/Media"
PHONE_DB_FILE = f"{PHONE_WA_ROOT}/Databases/msgstore.db.crypt15"
INVALID_WIN_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_rel_path(rel: str) -> str:
    parts = []
    for seg in rel.split("/"):
        cleaned = INVALID_WIN_CHARS.sub("_", seg).rstrip(" .")
        parts.append(cleaned or "_")
    return "/".join(parts)


def _adb_cmd(serial: str | None, *args: str) -> list[str]:
    return ["adb", "-s", serial, *args] if serial else ["adb", *args]


def ensure_adb_device(auto_restart: bool = True, serial: str | None = None) -> str:
    """Ensure an authorized Android device (or specific serial) is connected; restart adb server if needed."""
    def _check() -> tuple[list[str], list[str]]:
        res = subprocess.run(
            ["adb", "devices", "-l"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )
        ready, unauth = [], []
        for line in res.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            if parts[1] == "device":
                ready.append(parts[0])
            elif parts[1] == "unauthorized":
                unauth.append(parts[0])
        return ready, unauth

    ready, unauth = _check()
    if not ready and auto_restart:
        subprocess.run(["adb", "kill-server"], capture_output=True)
        subprocess.run(["adb", "start-server"], capture_output=True)
        ready, unauth = _check()

    if serial:
        if serial in ready:
            return serial
        if serial in unauth:
            raise RuntimeError(
                f"Selected phone '{serial}' shows 'unauthorized'. Unlock it and tap Allow USB Debugging."
            )
        raise RuntimeError(
            f"Selected phone '{serial}' is not connected. Plug it in or pick another phone in Phone Sync."
        )
    if ready:
        return ready[0]
    if unauth:
        raise RuntimeError(
            f"Phone {unauth[0]} shows 'unauthorized'. Unlock your phone, tick 'Always allow from this computer', and tap Allow."
        )
    raise RuntimeError(
        "No Android phone detected via USB. Plug in your cable, pick File Transfer mode, and turn on USB Debugging."
    )


def _safe_copy_slug(copy_name: str | None) -> str:
    raw = (copy_name or "").strip()
    if not raw:
        return datetime.now().strftime("sync_%Y-%m-%d_%H%M%S")
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw).strip("._-")[:50]
    return cleaned or datetime.now().strftime("sync_%Y-%m-%d_%H%M%S")


def append_cloud_pending_ledger(vault_dir: Path, files: list[dict[str, Any]]) -> Path:
    """Append newly added/changed local files into `_extras/sync_records/cloud_pending_ledger.json`."""
    ledger_path = vault_dir / "_extras" / "sync_records" / "cloud_pending_ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    if ledger_path.is_file():
        try:
            raw = json.loads(ledger_path.read_text(encoding="utf-8"))
            for item in raw.get("pending") or []:
                rp = str(item.get("relPath") or "")
                if rp:
                    existing[rp] = item
        except Exception:
            existing = {}

    now = datetime.now(timezone.utc).isoformat()
    for f in files:
        rp = str(f.get("relPath") or "").replace("\\", "/")
        if not rp:
            continue
        existing[rp] = {
            "relPath": rp,
            "size": int(f.get("size") or 0),
            "source": str(f.get("source") or "phone_delta"),
            "copyName": str(f.get("copyName") or ""),
            "addedAt": now,
            "syncedToCloud": False,
        }

    pending_list = list(existing.values())
    payload = {
        "updatedAt": now,
        "pendingCount": len(pending_list),
        "pendingBytes": sum(int(i.get("size") or 0) for i in pending_list),
        "pending": pending_list,
    }
    write_json_atomic(ledger_path, payload, indent=2)
    return ledger_path


def write_sync_record(vault_dir: Path, copy_name: str, record: dict[str, Any]) -> Path:
    """Persist detailed file-by-file record for a sync/update run under `_extras/sync_records/`."""
    slug = _safe_copy_slug(copy_name)
    out_dir = vault_dir / "_extras" / "sync_records"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{slug}_record.json"
    payload = {
        "copyName": slug,
        "recordedAt": datetime.now(timezone.utc).isoformat(),
        **record,
    }
    write_json_atomic(out_path, payload, indent=2)
    return out_path


def archive_conflict_file(vault_dir: Path, copy_name: str, rel_path: str, local_file: Path) -> Path | None:
    """Move a non-zero local file to `_extras/media_conflicts/<copy_name>/` instead of deleting it."""
    if not local_file.is_file():
        return None
    slug = _safe_copy_slug(copy_name)
    safe_rel = sanitize_rel_path(rel_path)
    dst = vault_dir / "_extras" / "media_conflicts" / slug / safe_rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        stem, suf = dst.stem, dst.suffix
        dst = dst.with_name(f"{stem}_{int(time.time())}{suf}")
    shutil.move(str(local_file), str(dst))
    return dst


def probe_phone_backup_status(serial: str | None = None, vault_dir: Path | None = None) -> dict[str, Any]:
    """Fast single-roundtrip read-only check for phone msgstore.db.crypt15 freshness & latest Download/*.vcf."""
    out: dict[str, Any] = {
        "checked": True,
        "crypt15Exists": False,
        "phoneDbSize": 0,
        "phoneDbMtime": 0,
        "phoneDbDate": None,
        "pcDbExists": False,
        "pcDbSize": 0,
        "pcDbMtime": 0,
        "pcDbDate": None,
        "freshness": "missing_on_phone",
        "freshnessLabel": "msgstore.db.crypt15 not found on phone",
        "vcfFound": False,
        "vcfName": None,
        "vcfPath": None,
    }
    pc_crypt = (vault_dir / "Databases" / "msgstore.db.crypt15") if vault_dir else None
    if pc_crypt and pc_crypt.is_file():
        try:
            st = pc_crypt.stat()
            out["pcDbExists"] = True
            out["pcDbSize"] = int(st.st_size)
            out["pcDbMtime"] = int(st.st_mtime)
            out["pcDbDate"] = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            pass

    cmd_str = (
        f"if [ -f '{PHONE_DB_FILE}' ]; then "
        f"echo \"DB|$(stat -c '%Y|%s' '{PHONE_DB_FILE}')\"; "
        f"else echo 'DB|MISSING'; fi; "
        f"VCF=$(ls -t /sdcard/Download/*.vcf 2>/dev/null | head -n 1); "
        f"if [ -n \"$VCF\" ]; then echo \"VCF|$VCF\"; else echo 'VCF|MISSING'; fi"
    )
    try:
        res = subprocess.run(
            _adb_cmd(serial, "shell", cmd_str),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
    except Exception as exc:
        out["freshness"] = "error"
        out["freshnessLabel"] = f"Could not inspect phone backup: {exc}"
        return out

    for raw in (res.stdout or "").splitlines():
        line = raw.strip()
        if line.startswith("DB|"):
            val = line[3:]
            if val != "MISSING" and "|" in val:
                parts = val.split("|", 1)
                try:
                    p_mtime = int(parts[0].strip())
                    p_size = int(parts[1].strip())
                    out["crypt15Exists"] = True
                    out["phoneDbMtime"] = p_mtime
                    out["phoneDbSize"] = p_size
                    out["phoneDbDate"] = datetime.fromtimestamp(p_mtime).strftime("%Y-%m-%d %H:%M")
                except ValueError:
                    pass
        elif line.startswith("VCF|"):
            val = line[4:].strip()
            if val and val != "MISSING":
                out["vcfFound"] = True
                out["vcfPath"] = val
                out["vcfName"] = val.rsplit("/", 1)[-1]

    if out["crypt15Exists"]:
        p_mb = out["phoneDbSize"] / (1024 * 1024)
        if not out["pcDbExists"]:
            out["freshness"] = "no_pc_copy"
            out["freshnessLabel"] = f"Phone DB ready ({p_mb:.1f} MB • {out['phoneDbDate']}) — first copy to PC"
        elif out["phoneDbSize"] == out["pcDbSize"] and abs(out["phoneDbMtime"] - out["pcDbMtime"]) <= 5:
            out["freshness"] = "same"
            out["freshnessLabel"] = f"Matches PC copy ({p_mb:.1f} MB • {out['phoneDbDate']}) — already pulled!"
        elif out["phoneDbMtime"] > out["pcDbMtime"] + 5 or out["phoneDbSize"] != out["pcDbSize"]:
            out["freshness"] = "newer"
            out["freshnessLabel"] = f"Newer on phone ({p_mb:.1f} MB • {out['phoneDbDate']} vs PC {out['pcDbDate']})"
        else:
            out["freshness"] = "older"
            out["freshnessLabel"] = f"Warning: Phone DB ({out['phoneDbDate']}) looks older than PC ({out['pcDbDate']})"
    else:
        out["freshness"] = "missing_on_phone"
        out["freshnessLabel"] = (
            "msgstore.db.crypt15 not found on phone. In WhatsApp: Settings -> Chats -> Chat backup -> Back up."
        )
    return out


def pull_latest_vcf(
    vault_dir: Path,
    serial: str | None = None,
    copy_name: str | None = None,
) -> Path | None:
    """Pull latest `/sdcard/Download/*.vcf` if present and merge deduplicated into `contacts.vcf`."""
    target_serial = ensure_adb_device(serial=serial)
    snap_dir = vault_dir / "_extras" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_copy_slug(copy_name)
    vcf_out: Path = vault_dir / "contacts.vcf"

    ls_res = subprocess.run(
        _adb_cmd(target_serial, "shell", "ls -t /sdcard/Download/*.vcf 2>/dev/null | head -n 1"),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    remote_vcf = (ls_res.stdout or "").strip()
    if not remote_vcf:
        if vcf_out.is_file():
            sz_mb = vcf_out.stat().st_size / (1024 * 1024)
            print(
                f"  [contacts.vcf] No new *.vcf found in /sdcard/Download/ — keeping existing contacts.vcf ({sz_mb:.1f} MB).",
                flush=True,
            )
            return vcf_out
        print(
            "  [contacts.vcf] No *.vcf found in /sdcard/Download/ — names will use WhatsApp DB / phone numbers.",
            flush=True,
        )
        return None

    incoming_tmp = snap_dir / f"{slug}_contacts.vcf"
    pull_r = subprocess.run(_adb_cmd(target_serial, "pull", "-a", remote_vcf, str(incoming_tmp)), check=False)
    if pull_r.returncode == 0 and incoming_tmp.is_file():
        vcf_stats = merge_vcf_files(vcf_out if vcf_out.is_file() else None, incoming_tmp, vcf_out)
        print(
            f"  [contacts.vcf] merged cleanly: +{vcf_stats['added']} new, "
            f"{vcf_stats['updated']} updated, {vcf_stats['duplicates_skipped']} duplicates skipped "
            f"(total {vcf_stats['total']})",
            flush=True,
        )
    else:
        print(f"  [warn] Could not pull '{remote_vcf}' — keeping existing contacts.vcf.", flush=True)
    return vcf_out if vcf_out.is_file() else None


def scan_phone_media_diff(
    vault_dir: Path,
    serial: str | None = None,
    progress_cb: Any | None = None,
) -> dict[str, Any]:
    """Read-only Option A diff comparing phone Media/ (folders + loose root files) vs local Media/."""
    target_serial = ensure_adb_device(serial=serial)
    dest_root = vault_dir / "Media"
    dirs, root_files = list_phone_media_dirs_and_files(serial=target_serial)

    new_files: list[dict[str, Any]] = []
    size_changed: list[dict[str, Any]] = []
    preserved_deleted_from_phone: list[str] = []
    identical_count = 0
    folder_breakdown: dict[str, dict[str, int]] = {}
    total_steps = len(dirs) + (1 if root_files else 0)
    step_idx = 0

    # 1. Compare loose files sitting directly inside phone Media/ (e.g. IMG-20250307-WA0030.jpg)
    if root_files:
        step_idx += 1
        if progress_cb:
            progress_cb(step_idx, total_steps, "(root files)")
        root_sizes = list_phone_root_file_sizes(serial=target_serial)
        rf_new = rf_same = rf_changed = 0
        for fname in sorted(root_files):
            safe_f = sanitize_rel_path(fname)
            p_size = root_sizes.get(fname)
            local_p = dest_root / safe_f
            if not local_p.is_file():
                local_p = dest_root / fname
            if not local_p.is_file():
                rf_new += 1
                new_files.append({"relPath": f"Media/{safe_f}", "size": int(p_size or 0)})
            else:
                l_size = local_p.stat().st_size
                if p_size is not None and l_size != p_size:
                    rf_changed += 1
                    size_changed.append({"relPath": f"Media/{safe_f}", "localSize": l_size, "phoneSize": int(p_size)})
                else:
                    rf_same += 1
                    identical_count += 1
        folder_breakdown["(root files)"] = {
            "new": rf_new,
            "identical": rf_same,
            "sizeChanged": rf_changed,
            "preservedDeletedFromPhone": 0,
        }

    # 2. Compare every subfolder inside phone Media/
    for name in dirs:
        step_idx += 1
        if progress_cb:
            progress_cb(step_idx, total_steps, name)
        src = f"{PHONE_MEDIA_ROOT}/{name}"
        local_dir = dest_root / name
        phone_files = list_phone_files_in_dir(src, serial=target_serial)
        local_sizes: dict[str, int] = {}
        if local_dir.is_dir():
            for p in local_dir.rglob("*"):
                if p.is_file():
                    rel_p = str(p.relative_to(local_dir)).replace("\\", "/")
                    try:
                        local_sizes[rel_p] = p.stat().st_size
                    except OSError:
                        pass

        f_new = 0
        f_same = 0
        f_changed = 0
        f_del_phone = 0
        seen_local_keys: set[str] = set()

        for rel, p_size in sorted(phone_files.items()):
            safe_rel = sanitize_rel_path(rel)
            if rel in local_sizes:
                l_size = local_sizes[rel]
                seen_local_keys.add(rel)
            elif safe_rel in local_sizes:
                l_size = local_sizes[safe_rel]
                seen_local_keys.add(safe_rel)
            else:
                l_size = None

            full_rel = f"Media/{name}/{safe_rel}"
            if l_size is None:
                f_new += 1
                new_files.append({"relPath": full_rel, "size": int(p_size or 0)})
            elif p_size is not None and l_size != p_size:
                f_changed += 1
                size_changed.append({"relPath": full_rel, "localSize": l_size, "phoneSize": int(p_size)})
            else:
                f_same += 1
                identical_count += 1

        for l_rel in local_sizes:
            if l_rel not in seen_local_keys:
                f_del_phone += 1
                preserved_deleted_from_phone.append(f"Media/{name}/{l_rel}")

        folder_breakdown[name] = {
            "new": f_new,
            "identical": f_same,
            "sizeChanged": f_changed,
            "preservedDeletedFromPhone": f_del_phone,
        }

    # Also detect entire folders deleted from phone that stay preserved on PC
    if dest_root.is_dir():
        phone_set = set(dirs)
        for child in dest_root.iterdir():
            if child.is_dir() and child.name not in phone_set:
                for p in child.rglob("*"):
                    if p.is_file():
                        preserved_deleted_from_phone.append(f"Media/{child.name}/{p.relative_to(child).as_posix()}")

    return {
        "scannedAt": datetime.now(timezone.utc).isoformat(),
        "serial": target_serial,
        "identicalCount": identical_count,
        "newCount": len(new_files),
        "newBytes": sum(int(f["size"]) for f in new_files),
        "sizeChangedCount": len(size_changed),
        "preservedDeletedFromPhoneCount": len(preserved_deleted_from_phone),
        "newFilesSample": new_files[:40],
        "sizeChangedSample": size_changed[:40],
        "preservedDeletedSample": preserved_deleted_from_phone[:40],
        "folderBreakdown": folder_breakdown,
    }


def pull_db_and_vcf(
    vault_dir: Path,
    serial: str | None = None,
    copy_name: str | None = None,
    pull_vcf: bool = True,
) -> tuple[Path, Path | None]:
    """Pull msgstore.db.crypt15 and deduplicate/merge latest *.vcf, saving named snapshots in `_extras/snapshots/`."""
    target_serial = ensure_adb_device(serial=serial)
    db_dir = vault_dir / "Databases"
    db_dir.mkdir(parents=True, exist_ok=True)
    snap_dir = vault_dir / "_extras" / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    slug = _safe_copy_slug(copy_name)
    local_crypt = db_dir / "msgstore.db.crypt15"

    # Preserve previous crypt15 before refreshing working copy
    if local_crypt.is_file():
        prev_snap = snap_dir / f"prev_{datetime.now().strftime('%Y-%m-%d_%H%M%S')}_msgstore.db.crypt15"
        if not prev_snap.exists():
            shutil.copy2(local_crypt, prev_snap)
            print(f"  [OK] Previous backup saved -> {prev_snap}", flush=True)

    res = subprocess.run(_adb_cmd(target_serial, "pull", "-a", PHONE_DB_FILE, str(local_crypt)), text=True)
    if res.returncode != 0 or not local_crypt.is_file():
        raise RuntimeError(
            f"Could not pull {PHONE_DB_FILE}. Open WhatsApp -> Settings -> Chats -> Chat backup and tap Back up first."
        )

    # Save named snapshot copy inside _extras/snapshots/
    named_crypt = snap_dir / f"{slug}_msgstore.db.crypt15"
    shutil.copy2(local_crypt, named_crypt)
    print(f"  [OK] Named snapshot saved -> {named_crypt}", flush=True)

    if pull_vcf:
        vcf_out = pull_latest_vcf(vault_dir, serial=target_serial, copy_name=slug)
    else:
        existing_vcf = vault_dir / "contacts.vcf"
        vcf_out = existing_vcf if existing_vcf.is_file() else None
        print("  [contacts.vcf] Skipped (unchecked by user).", flush=True)
    return local_crypt, vcf_out


def list_phone_media_dirs_and_files(serial: str | None = None) -> tuple[list[str], list[str]]:
    """Split phone `Media/` root entries cleanly into `(directories, loose_files)`."""
    res = subprocess.run(
        _adb_cmd(serial, "shell", f"ls -1Ap {PHONE_MEDIA_ROOT}"),
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    dirs: list[str] = []
    files: list[str] = []
    for raw in res.stdout.splitlines():
        name = raw.rstrip("\r\n")
        if not name:
            continue
        if name.endswith("/"):
            clean = name.rstrip("/")
            if clean:
                dirs.append(clean)
        else:
            files.append(name)
    return dirs, files


def list_phone_root_file_sizes(serial: str | None = None) -> dict[str, int | None]:
    """Return `{filename: byte_size}` for loose files directly inside phone `Media/`."""
    escaped = PHONE_MEDIA_ROOT.replace("'", "'\\''")
    res = subprocess.run(
        _adb_cmd(serial, "shell", f"cd '{escaped}' && find . -maxdepth 1 -type f -exec stat -c '%n|%s' {{}} +"),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    out: dict[str, int | None] = {}
    if res.returncode == 0:
        for line in (res.stdout or "").splitlines():
            s = line.strip()
            if "|" not in s:
                continue
            rel_raw, sz_raw = s.rsplit("|", 1)
            fname = rel_raw[2:] if rel_raw.startswith("./") else rel_raw
            if fname:
                try:
                    out[fname] = int(sz_raw)
                except ValueError:
                    out[fname] = None
    return out


def list_phone_media_entries(serial: str | None = None) -> list[str]:
    """Return directory names inside phone `Media/` (excludes loose root files)."""
    dirs, _files = list_phone_media_dirs_and_files(serial=serial)
    return dirs


def list_phone_files_in_dir(phone_dir: str, serial: str | None = None) -> dict[str, int | None]:
    """Return `{rel_path: byte_size_or_None}` for all files in a phone directory."""
    escaped = phone_dir.replace("'", "'\\''")
    res = subprocess.run(
        _adb_cmd(serial, "shell", f"cd '{escaped}' && find . -type f -exec stat -c '%n|%s' {{}} +"),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    out: dict[str, int | None] = {}
    if res.returncode == 0 and res.stdout.strip():
        for line in res.stdout.splitlines():
            s = line.strip()
            if "|" in s:
                rel_raw, sz_raw = s.rsplit("|", 1)
                rel = rel_raw[2:] if rel_raw.startswith("./") else rel_raw
                if rel:
                    try:
                        out[rel] = int(sz_raw)
                    except ValueError:
                        out[rel] = None
        if out:
            return out

    # Fallback: paths only
    res2 = subprocess.run(
        _adb_cmd(serial, "shell", f"cd '{escaped}' && find . -type f"),
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    )
    for line in res2.stdout.splitlines():
        s = line.strip()
        if s.startswith("./"):
            s = s[2:]
        if s:
            out[s] = None
    return out


def count_local_files(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return 1
    return sum(1 for p in path.rglob("*") if p.is_file())


def pull_missing_individual(
    src_dir: str,
    local_dir: Path,
    issues: list[dict[str, str]],
    workers: int = 3,
    per_file_timeout: int = 180,
    serial: str | None = None,
    archive_conflicts: bool = False,
    vault_dir: Path | None = None,
    copy_name: str | None = None,
    record_bucket: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Pull missing or size-mismatched files over ADB, optionally archiving old conflicts safely."""
    phone_files = list_phone_files_in_dir(src_dir, serial=serial) if serial else list_phone_files_in_dir(src_dir)
    local_sizes: dict[str, int] = {}
    if local_dir.is_dir():
        for p in local_dir.rglob("*"):
            if p.is_file():
                rel_p = str(p.relative_to(local_dir)).replace("\\", "/")
                try:
                    local_sizes[rel_p] = p.stat().st_size
                except OSError:
                    pass

    missing: list[str] = []
    truncated_requeue = 0
    seen_local: set[str] = set()
    for rel, p_size in sorted(phone_files.items()):
        safe_rel = sanitize_rel_path(rel)
        if rel in local_sizes:
            l_size = local_sizes[rel]
            seen_local.add(rel)
        elif safe_rel in local_sizes:
            l_size = local_sizes[safe_rel]
            seen_local.add(safe_rel)
        else:
            l_size = None
        if l_size is None:
            missing.append(rel)
        elif p_size is not None and l_size != p_size:
            missing.append(rel)
            truncated_requeue += 1
        elif record_bucket is not None:
            record_bucket["identical_skipped"] = int(record_bucket.get("identical_skipped", 0)) + 1

    if record_bucket is not None:
        folder_name = local_dir.name
        for l_rel in local_sizes:
            if l_rel not in seen_local:
                record_bucket.setdefault("preserved_deleted_from_phone", []).append(f"Media/{folder_name}/{l_rel}")

    total = len(missing)
    if total == 0:
        return 0, 0
    print(
        f"  -> {len(local_sizes):,} on disk, pulling {total:,} missing/incomplete "
        f"({truncated_requeue} size-mismatch re-queued) ...",
        flush=True,
    )

    def _pull_one(rel: str) -> tuple[str, str, bool, str, str, int, str]:
        safe_rel = sanitize_rel_path(rel)
        target_path = local_dir / safe_rel
        expected_size = phone_files.get(rel)
        was_existing_mismatch = False
        archived_to = ""
        if target_path.is_file():
            try:
                cur_sz = target_path.stat().st_size
                if expected_size is None or cur_sz == expected_size:
                    return rel, safe_rel, True, "", "", cur_sz, "identical"
                was_existing_mismatch = cur_sz > 0
                if archive_conflicts and vault_dir is not None and cur_sz > 0:
                    arch = archive_conflict_file(vault_dir, copy_name or "conflict", f"{local_dir.name}/{safe_rel}", target_path)
                    archived_to = str(arch) if arch else ""
                else:
                    target_path.unlink(missing_ok=True)
            except OSError:
                pass
        target_path.parent.mkdir(parents=True, exist_ok=True)

        last_err = ""
        for attempt_args in (_adb_cmd(serial, "pull", "-a"), _adb_cmd(serial, "pull")):
            try:
                res = subprocess.run(
                    [*attempt_args, f"{src_dir}/{rel}", str(target_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=per_file_timeout,
                )
                if target_path.is_file():
                    actual_sz = target_path.stat().st_size
                    if expected_size is not None and actual_sz == expected_size:
                        kind = f"conflict_replaced:{archived_to}" if was_existing_mismatch else "added_new"
                        return rel, safe_rel, True, "", "", actual_sz, kind
                    if res.returncode == 0 and expected_size is None:
                        return rel, safe_rel, True, "", "", actual_sz, "added_new"
                last_err = (res.stderr or res.stdout or "adb failed").strip()
            except subprocess.TimeoutExpired:
                last_err = f"timeout (>{per_file_timeout}s)"
            try:
                target_path.unlink(missing_ok=True)
            except OSError as exc:
                last_err = f"{last_err} (cleanup locked: {exc})".strip()
            time.sleep(0.5)

        note = "adb_pull_error"
        if "failed to stat remote object" in last_err or "No such file or directory" in last_err:
            note = "deleted_on_phone_before_pull"
        elif "[100%]" in last_err:
            note = "av_blocked_or_quarantined"
        return rel, safe_rel, False, last_err, note, 0, "failed"

    pulled = 0
    failed = 0
    done_cnt = 0
    folder_name = local_dir.name
    with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
        futs = [pool.submit(_pull_one, rel) for rel in missing]
        for fut in as_completed(futs):
            done_cnt += 1
            rel, safe_rel, ok, err_msg, err_note, final_sz, kind = fut.result()
            if ok:
                pulled += 1
                if safe_rel != rel:
                    issues.append({"src": f"{src_dir}/{rel}", "savedAs": str(local_dir / safe_rel), "note": "sanitized_win_name"})
                if record_bucket is not None:
                    full_rel = f"Media/{folder_name}/{safe_rel}"
                    if kind.startswith("conflict_replaced:"):
                        record_bucket.setdefault("conflict_archived", []).append(
                            {"relPath": full_rel, "archivedOldCopy": kind.split(":", 1)[1], "newSize": final_sz}
                        )
                        record_bucket.setdefault("added_new", []).append({"relPath": full_rel, "size": final_sz})
                    elif kind == "added_new":
                        record_bucket.setdefault("added_new", []).append({"relPath": full_rel, "size": final_sz})
            else:
                failed += 1
                issues.append({"src": f"{src_dir}/{rel}", "error": err_msg[:300], "note": err_note})
                if record_bucket is not None:
                    record_bucket.setdefault("failed_skipped", []).append(
                        {"relPath": f"Media/{folder_name}/{safe_rel}", "reason": err_note, "error": err_msg[:200]}
                    )
                print(f"  [warn] Skipped '{rel}' ({err_note}): {err_msg[:120]}", flush=True)
            if done_cnt % 100 == 0 or done_cnt == total:
                print(f"  [progress] {done_cnt:,}/{total:,} ({pulled:,} ok, {failed:,} warn)", flush=True)
    return pulled, failed


def pull_all_media(
    vault_dir: Path,
    update_mode: bool = False,
    serial: str | None = None,
    copy_name: str | None = None,
    archive_conflicts: bool = True,
) -> dict[str, Any]:
    """
    Pull Media/ in 3 stages (additive only — files deleted from phone stay safely preserved on PC).
    In update_mode=True, scans every folder by filename + size, pulls only new/missing files,
    archives size-mismatched old copies into `_extras/media_conflicts/<copy_name>/`, and saves
    a detailed sync record + pending cloud upload ledger inside `_extras/sync_records/`.
    """
    target_serial = ensure_adb_device(serial=serial)
    slug = _safe_copy_slug(copy_name)
    dest_root = vault_dir / "Media"
    state_path = vault_dir / "pull_state.json"
    issues_path = vault_dir / "pull_issues.json"
    dest_root.mkdir(parents=True, exist_ok=True)

    state: dict[str, dict[str, object]] = {}
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
    issues: list[dict[str, str]] = []
    if issues_path.is_file():
        issues = json.loads(issues_path.read_text(encoding="utf-8"))

    record_bucket: dict[str, Any] = {
        "serial": target_serial,
        "updateMode": update_mode,
        "archiveConflicts": archive_conflicts,
        "identical_skipped": 0,
        "added_new": [],
        "conflict_archived": [],
        "preserved_deleted_from_phone": [],
        "failed_skipped": [],
    }

    entries, root_files = list_phone_media_dirs_and_files(serial=target_serial)

    # Pull loose root files sitting directly inside phone Media/ (additive + size-aware)
    if root_files:
        root_sizes = list_phone_root_file_sizes(serial=target_serial)
        rf_pulled = rf_skipped = rf_failed = 0
        for fname in sorted(root_files):
            safe_f = sanitize_rel_path(fname)
            p_size = root_sizes.get(fname)
            dst_p = dest_root / safe_f
            if dst_p.is_file():
                cur_sz = dst_p.stat().st_size
                if p_size is None or cur_sz == p_size:
                    rf_skipped += 1
                    record_bucket["identical_skipped"] = int(record_bucket.get("identical_skipped", 0)) + 1
                    continue
                if archive_conflicts and cur_sz > 0:
                    arch = archive_conflict_file(vault_dir, slug, safe_f, dst_p)
                    if arch:
                        record_bucket.setdefault("conflict_archived", []).append(
                            {"relPath": f"Media/{safe_f}", "archivedOldCopy": str(arch), "newSize": int(p_size or 0)}
                        )
                else:
                    dst_p.unlink(missing_ok=True)
            res = subprocess.run(
                _adb_cmd(target_serial, "pull", "-a", f"{PHONE_MEDIA_ROOT}/{fname}", str(dst_p)),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
            if res.returncode == 0 and dst_p.is_file():
                rf_pulled += 1
                record_bucket.setdefault("added_new", []).append(
                    {"relPath": f"Media/{safe_f}", "size": int(dst_p.stat().st_size)}
                )
            else:
                rf_failed += 1
                err_txt = (res.stderr or res.stdout or "adb pull failed").strip()[:200]
                issues.append({"src": f"{PHONE_MEDIA_ROOT}/{fname}", "error": err_txt, "note": "adb_pull_error"})
                record_bucket.setdefault("failed_skipped", []).append(
                    {"relPath": f"Media/{safe_f}", "reason": "adb_pull_error", "error": err_txt}
                )
        if rf_pulled or rf_failed:
            print(
                f"[0/{len(entries)}] [root_files] +{rf_pulled} new, {rf_skipped} identical, {rf_failed} warn",
                flush=True,
            )

    others = [e for e in entries if e not in ("WhatsApp Images", "WhatsApp Video")]
    if "WhatsApp Documents" in others:
        others.remove("WhatsApp Documents")
        others.append("WhatsApp Documents")

    ordered = [("stage1_other", e) for e in others]
    if "WhatsApp Images" in entries:
        ordered.append(("stage2_photos", "WhatsApp Images"))
    if "WhatsApp Video" in entries:
        ordered.append(("stage3_videos", "WhatsApp Video"))

    for idx, (stage, name) in enumerate(ordered, 1):
        src = f"{PHONE_MEDIA_ROOT}/{name}"
        local_target = dest_root / name
        if not update_mode and state.get(name, {}).get("done"):
            print(f"[{idx}/{len(ordered)}] SKIP (done): {name}", flush=True)
            continue

        t0 = time.time()
        w_cnt = 1 if stage == "stage3_videos" else 3
        f_tout = 600 if stage == "stage3_videos" else 180
        always_per_file = name in ("WhatsApp Images", "WhatsApp Video", "WhatsApp Documents")
        if always_per_file or (local_target.is_dir() and count_local_files(local_target) > 0):
            print(f"[{idx}/{len(ordered)}] [{stage}] Syncing missing/truncated files in '{name}' ...", flush=True)
            pulled_m, failed_m = pull_missing_individual(
                src,
                local_target,
                issues,
                workers=w_cnt,
                per_file_timeout=f_tout,
                serial=target_serial,
                archive_conflicts=archive_conflicts,
                vault_dir=vault_dir,
                copy_name=slug,
                record_bucket=record_bucket,
            )
        else:
            print(f"[{idx}/{len(ordered)}] [{stage}] Pulling '{name}' ...", flush=True)
            try:
                res = subprocess.run(
                    _adb_cmd(target_serial, "pull", "-a", src, str(dest_root)),
                    text=True, encoding="utf-8", errors="replace", timeout=600,
                )
                need_fallback = res.returncode != 0
            except subprocess.TimeoutExpired:
                need_fallback = True
            if need_fallback and local_target.is_dir():
                pulled_m, failed_m = pull_missing_individual(
                    src,
                    local_target,
                    issues,
                    workers=w_cnt,
                    per_file_timeout=f_tout,
                    serial=target_serial,
                    archive_conflicts=archive_conflicts,
                    vault_dir=vault_dir,
                    copy_name=slug,
                    record_bucket=record_bucket,
                )
            else:
                pulled_m, failed_m = 0, (0 if not need_fallback else 1)

        elapsed = time.time() - t0
        fcount = count_local_files(local_target)
        state[name] = {
            "done": True,
            "stage": stage,
            "files": fcount,
            "resumedMissingPulled": pulled_m,
            "failedCount": failed_m,
            "seconds": round(elapsed, 1),
        }
        write_json_atomic(state_path, state)
        write_json_atomic(issues_path, issues)
        print(f"[{idx}/{len(ordered)}] DONE '{name}' -> {fcount:,} files (warn {failed_m}) in {elapsed:.1f}s", flush=True)

    added_list = record_bucket["added_new"]
    if added_list:
        append_cloud_pending_ledger(
            vault_dir,
            [{**f, "source": "phone_delta", "copyName": slug} for f in added_list],
        )
    rec_path = write_sync_record(vault_dir, slug, record_bucket)
    print(
        f"[SYNC RECORD] +{len(added_list)} new | {record_bucket['identical_skipped']} identical | "
        f"{len(record_bucket['conflict_archived'])} conflict-archived | "
        f"{len(record_bucket['preserved_deleted_from_phone'])} phone-deleted kept safe -> {rec_path}",
        flush=True,
    )
    return {**record_bucket, "recordPath": str(rec_path)}
