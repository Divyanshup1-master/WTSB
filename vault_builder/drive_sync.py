"""Safe additive Google Drive sync via rclone for WhatsApp Vault Builder.

CRITICAL SAFETY RULE:
  This module ONLY uses `rclone copy` (additive, non-destructive).
  It NEVER uses `rclone sync`, so accidental empty folders or deletions on PC
  will NEVER delete your 10.5-year archive from Google Drive.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

SMALL_FILE_FLAGS = [
    "--tpslimit", "4",
    "--tpslimit-burst", "0",
    "--drive-chunk-size", "64M",
    "--checkers", "8",
    "--fast-list",
    "--drive-stop-on-upload-limit",
    "--retries", "10",
    "--low-level-retries", "20",
]

LARGE_FILE_FLAGS = [
    "--drive-chunk-size", "64M",
    "--checkers", "8",
    "--fast-list",
    "--drive-stop-on-upload-limit",
    "--retries", "10",
    "--low-level-retries", "20",
]


def _require_rclone() -> str:
    exe = shutil.which("rclone")
    if not exe:
        raise RuntimeError(
            "rclone is not installed or not in PATH. Install via `winget install Rclone.Rclone`."
        )
    return exe


def has_remote(remote: str) -> bool:
    """Return True if `remote:` is configured in rclone."""
    exe = _require_rclone()
    res = subprocess.run([exe, "listremotes"], capture_output=True, text=True)
    if res.returncode != 0:
        return False
    remotes = [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]
    return remote.rstrip(":") in remotes


def configure_drive_interactive(remote: str = "gdrive") -> None:
    """Run interactive `rclone config` with mandatory custom Google Cloud Client ID guidance."""
    exe = _require_rclone()
    print(
        f"""
Opening rclone setup for remote '{remote}'.
IMPORTANT:
  Create a 'Desktop App' OAuth Client ID & Secret in your OWN Google Cloud project
  and paste them when rclone asks for client_id / client_secret!
  (Leaving them blank uses rclone's shared default Client ID and causes 403 rate limits.)
"""
    )
    subprocess.run([exe, "config"], check=False)


def _run_rclone(args: list[str], stream_output: bool = True) -> subprocess.CompletedProcess[str]:
    exe = _require_rclone()
    cmd = [exe, *args]
    if stream_output:
        return subprocess.run(cmd, text=True)
    return subprocess.run(cmd, capture_output=True, text=True)


def upload_media(
    vault_dir: Path,
    remote: str,
    folder: str,
    transfers: int = 4,
    only_subdir: str | None = None,
) -> None:
    """Copy local `Media/` (or a specific subfolder) to Google Drive with rate-limited, resumable pacing."""
    media_dir = vault_dir / "Media"
    src_dir = (media_dir / only_subdir) if only_subdir else media_dir
    if not src_dir.exists():
        raise FileNotFoundError(f"Media folder not found: {src_dir}")
    if not has_remote(remote):
        raise RuntimeError(
            f"rclone remote '{remote}' is not configured yet. Run option [9 -> a] first."
        )

    dest = f"{remote}:{folder.strip('/')}/Media" + (f"/{only_subdir}" if only_subdir else "")
    is_large_stage = only_subdir in ("WhatsApp Video", "WhatsApp Documents")
    flags = LARGE_FILE_FLAGS if is_large_stage else SMALL_FILE_FLAGS

    print(f"[rclone copy] {src_dir} -> {dest}")
    res = _run_rclone(
        [
            "copy",
            str(src_dir),
            dest,
            "--transfers",
            str(max(1, min(6, transfers))),
            *flags,
            "--stats",
            "5s",
            "--progress",
        ]
    )
    if res.returncode != 0:
        raise RuntimeError(f"rclone copy Media failed with exit code {res.returncode}")

    print(f"[rclone check] Verifying 0 missing/mismatched files on {dest} ...")
    chk = _run_rclone(["check", str(src_dir), dest, "--one-way", "--fast-list"])
    if chk.returncode != 0:
        raise RuntimeError("rclone check --one-way found differences! Review output above.")


def upload_cold_backups(vault_dir: Path, remote: str, folder: str) -> None:
    """Copy `Databases/` + `contacts.vcf` to `<remote>:<folder>/Cold_Backup/`."""
    if not has_remote(remote):
        raise RuntimeError(f"rclone remote '{remote}' is not configured yet.")

    dest = f"{remote}:{folder.strip('/')}/Cold_Backup"
    db_dir = vault_dir / "Databases"
    if db_dir.exists():
        r1 = _run_rclone(["copy", str(db_dir), dest, "--transfers", "2", *LARGE_FILE_FLAGS, "--progress"])
        if r1.returncode != 0:
            raise RuntimeError(f"rclone copy Cold_Backup Databases failed with exit code {r1.returncode}")
    vcf = vault_dir / "contacts.vcf"
    if vcf.exists():
        r2 = _run_rclone(["copyto", str(vcf), f"{dest}/contacts.vcf", *SMALL_FILE_FLAGS])
        if r2.returncode != 0:
            raise RuntimeError(f"rclone copyto contacts.vcf failed with exit code {r2.returncode}")


def upload_pwa_index(index_dir: Path, remote: str, folder: str, transfers: int = 4) -> Path:
    """Upload `pwa_index/` cleanly in 2 steps so mobile Drive bootstrap has `index_files_map.json`:
      1. Copy all index data bundles/shards/thumbs first (excluding `manifest.json` & `index_files_map.json`)
      2. Run `rclone lsjson` on `<remote>:<folder>/index` -> build `index_files_map.json`
      3. Upload `index_files_map.json` and `manifest.json` LAST (zero folder-walking on mobile!)
    """
    if not index_dir.exists():
        raise FileNotFoundError(f"PWA index folder not found: {index_dir}")
    if not has_remote(remote):
        raise RuntimeError(f"rclone remote '{remote}' is not configured yet.")

    dest = f"{remote}:{folder.strip('/')}/index"
    print(f"[rclone copy 1/3] Uploading index shards/bundles/thumbs -> {dest}")
    res = _run_rclone(
        [
            "copy",
            str(index_dir),
            dest,
            "--exclude",
            "/manifest.json",
            "--exclude",
            "/index_files_map.json",
            "--transfers",
            str(max(1, min(6, transfers))),
            *SMALL_FILE_FLAGS,
            "--progress",
        ]
    )
    if res.returncode != 0:
        raise RuntimeError(f"rclone copy index failed with exit code {res.returncode}")

    print(f"[rclone lsjson 2/3] Indexing Drive File IDs for bootstrap map ...")
    ls_res = _run_rclone(["lsjson", "-R", "--files-only", dest], stream_output=False)
    if ls_res.returncode != 0:
        raise RuntimeError(f"rclone lsjson on index failed:\n{ls_res.stderr}")

    raw_items = json.loads(ls_res.stdout or "[]")
    file_map: dict[str, dict[str, object]] = {}
    for item in raw_items:
        rel_p = str(item.get("Path") or "").replace("\\", "/").lstrip("/")
        fid = str(item.get("ID") or "").strip()
        if rel_p and fid and rel_p not in ("manifest.json", "index_files_map.json"):
            file_map[rel_p] = {"id": fid, "size": int(item.get("Size") or 0)}

    map_path = index_dir / "index_files_map.json"
    map_path.write_text(json.dumps(file_map, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    print(f"[rclone copy 3/3] Uploading index_files_map.json ({len(file_map)} IDs) & manifest.json last ...")
    for fname in ("index_files_map.json", "manifest.json"):
        fpath = index_dir / fname
        if fpath.is_file():
            r2 = _run_rclone(["copyto", str(fpath), f"{dest}/{fname}", *SMALL_FILE_FLAGS])
            if r2.returncode != 0:
                raise RuntimeError(f"Failed uploading {fname} to {dest}")
    return map_path


def upload_all_staged(vault_dir: Path, index_dir: Path, remote: str, folder: str) -> None:
    """Recommended 4-stage Drive upload order for shared Wi-Fi."""
    print("=== Stage 1/4: Cold_Backup ===")
    upload_cold_backups(vault_dir, remote, folder)
    print("=== Stage 2/4: pwa_index (+ index_files_map.json) ===")
    upload_pwa_index(index_dir, remote, folder)
    print("=== Stage 3/4: Media (WhatsApp Video & Documents) ===")
    for sub in ("WhatsApp Video", "WhatsApp Documents"):
        if (vault_dir / "Media" / sub).exists():
            upload_media(vault_dir, remote, folder, transfers=4, only_subdir=sub)
    print("=== Stage 4/4: Media (Photos & remaining folders) ===")
    upload_media(vault_dir, remote, folder, transfers=4)


def fetch_drive_file_ids(vault_dir: Path, remote: str, folder: str) -> Path:
    """Fetch every uploaded media file's Google Drive File ID into `drive_files_raw.json`."""
    if not has_remote(remote):
        raise RuntimeError(f"rclone remote '{remote}' is not configured yet.")

    src = f"{remote}:{folder.strip('/')}/Media"
    out_path = vault_dir / "drive_files_raw.json"
    print(f"[rclone lsjson] Indexing Drive File IDs from {src} -> {out_path} ...")
    res = _run_rclone(["lsjson", "-R", "--files-only", "--fast-list", src], stream_output=False)
    if res.returncode != 0:
        raise RuntimeError(f"rclone lsjson failed:\n{res.stderr}")
    out_path.write_text(res.stdout, encoding="utf-8")
    return out_path
