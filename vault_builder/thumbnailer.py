"""4-worker resumable 160px .webp thumbnailer for WhatsApp Vault Builder.

Generates tiny (~2-5 KB) 160px WebP thumbnails for photos, stickers, and videos
in `Media/` using at most 4 workers (safe for spinning HDDs) and packs them into
`pwa_index/thumbs/t_NNNN.json` (1,000 thumbnails per pack) so Google Drive uploads
take ~75 requests instead of 75,000.
"""

from __future__ import annotations

import base64
import io
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from PIL import Image, ImageOps

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".3gp", ".webm", ".avi", ".m4v"}
PACK_SIZE = 1000
MAX_DIM = 160
WEBP_QUALITY = 68


def _make_pillow_thumb(src: Path) -> bytes | None:
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if getattr(im, "is_animated", False):
            im.seek(0)
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        im.thumbnail((MAX_DIM, MAX_DIM), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=WEBP_QUALITY, method=4)
        return buf.getvalue()


def _make_ffmpeg_thumb(src: Path, seek_sec: str = "00:00:00.5") -> bytes | None:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        seek_sec,
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-vf",
        f"scale='min({MAX_DIM},iw)':'min({MAX_DIM},ih)':force_original_aspect_ratio=decrease",
        "-c:v",
        "libwebp",
        "-quality",
        str(WEBP_QUALITY),
        "-f",
        "webp",
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=20)
    if res.returncode == 0 and res.stdout:
        return res.stdout
    return None


def _generate_single_thumbnail_with_status(vault_dir: Path, canon_media_path: str) -> tuple[str, str | None, str]:
    """Return `(canon_media_path, data_uri_or_None, status_bucket)` for one media file."""
    clean_p = canon_media_path.replace("\\", "/").lstrip("/")
    if clean_p.startswith("_extras/"):
        src = vault_dir / clean_p
    else:
        rel = clean_p.removeprefix("Media/") if clean_p.startswith("Media/") else clean_p
        src = vault_dir / "Media" / rel
    if not src.exists() or not src.is_file():
        return canon_media_path, None, "missing_on_disk"

    try:
        fsize = src.stat().st_size
    except OSError:
        return canon_media_path, None, "missing_on_disk"
    if fsize < 64:
        return canon_media_path, None, "zero_byte_or_stub"

    ext = src.suffix.lower()
    raw: bytes | None = None
    bucket = "ok"
    try:
        if ext in IMAGE_EXTS:
            raw = _make_pillow_thumb(src)
        elif ext in VIDEO_EXTS:
            raw = _make_ffmpeg_thumb(src, "00:00:00.5")
            if not raw:
                raw = _make_ffmpeg_thumb(src, "00:00:00")
                if raw:
                    bucket = "short_video_recovered_at_0s"
        else:
            raw = _make_pillow_thumb(src)
    except Exception:
        if ext not in VIDEO_EXTS:
            try:
                raw = _make_ffmpeg_thumb(src, "00:00:00")
                if raw:
                    bucket = "short_video_recovered_at_0s"
            except Exception:
                raw = None

    if not raw:
        return canon_media_path, None, "corrupt_or_unsupported_codec"
    b64 = base64.b64encode(raw).decode("ascii")
    return canon_media_path, f"data:image/webp;base64,{b64}", bucket


def generate_single_thumbnail(vault_dir: Path, canon_media_path: str) -> tuple[str, str | None]:
    """Return `(canon_media_path, data_uri_or_None)` for one media file."""
    path, uri, _bucket = _generate_single_thumbnail_with_status(vault_dir, canon_media_path)
    return path, uri


def _collect_existing_packs(thumbs_dir: Path) -> tuple[set[str], list[Path], dict[str, str]]:
    """Load already-generated thumbnail keys quickly so thumbnailing resumes in milliseconds.

    Uses `thumb_index.json` (~2.6 MB) plus only the tail `t_*.json` pack when valid
    (instead of re-parsing 170+ MB of base64 JSON packs every run). Falls back cleanly
    to scanning all `t_*.json` files if `thumb_index.json` is absent or stale.
    """
    pack_files = sorted(thumbs_dir.glob("t_*.json"))
    if not pack_files:
        return set(), [], {}

    idx_path = thumbs_dir / "thumb_index.json"
    last_pack = pack_files[-1]
    if idx_path.is_file():
        try:
            idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
            last_data = json.loads(last_pack.read_text(encoding="utf-8"))
            if isinstance(idx_data, dict) and isinstance(last_data, dict):
                idx_max = max((int(v) for v in idx_data.values()), default=-1)
                if idx_max <= len(pack_files) - 1:
                    already = set(idx_data.keys()) | set(last_data.keys())
                    return already, pack_files, last_data
        except Exception:
            pass

    already_full: set[str] = set()
    last_pack_data: dict[str, str] = {}
    for p in pack_files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            already_full.update(data.keys())
            if p == last_pack:
                last_pack_data = data
    return already_full, pack_files, last_pack_data


def build_thumbnail_packs(
    master_db: Path,
    vault_dir: Path,
    index_dir: Path,
    workers: int = 4,
    pack_size: int = PACK_SIZE,
    limit: int | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict[str, object]:
    """Generate missing 160px WebP thumbnails and write `pwa_index/thumbs/t_NNNN.json`.

    Resumable across runs: skips paths already present in existing `t_*.json` packs.
    """
    thumbs_dir = index_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(master_db))
    rows = conn.execute(
        """
        SELECT DISTINCT media_path, msg_type, media_mime
        FROM messages
        WHERE media_path IS NOT NULL
          AND (
              msg_type IN (1, 3, 13, 20, '1', '3', '13', '20', 'image', 'video', 'sticker', 'gif')
              OR media_mime LIKE 'image/%'
              OR media_mime LIKE 'video/%'
          )
        ORDER BY ts DESC
        """
    ).fetchall()
    conn.close()

    candidates: list[str] = []
    seen_paths: set[str] = set()
    for media_path, _mtype, _mime in rows:
        if not media_path or media_path in seen_paths:
            continue
        seen_paths.add(media_path)
        candidates.append(media_path)

    already, pack_files, last_pack_data = _collect_existing_packs(thumbs_dir)
    todo = [p for p in candidates if p not in already]
    if limit is not None and limit > 0:
        todo = todo[:limit]

    # Prepare writable pack buffer (reuse tail pack if below pack_size)
    if pack_files and len(last_pack_data) < pack_size:
        next_idx = int(pack_files[-1].stem.split("_")[1])
        current_pack: dict[str, str] = dict(last_pack_data)
    else:
        next_idx = len(pack_files)
        current_pack = {}

    generated = 0
    skipped = len(already)
    failed = 0
    buckets = {
        "missing_on_disk": 0,
        "zero_byte_or_stub": 0,
        "short_video_recovered_at_0s": 0,
        "corrupt_or_unsupported_codec": 0,
    }
    safe_workers = max(1, min(4, int(workers)))

    def flush_current(idx_num: int, data: dict[str, str]) -> None:
        if not data:
            return
        out = thumbs_dir / f"t_{idx_num:04d}.json"
        out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    total_todo = len(todo)
    if todo:
        with ThreadPoolExecutor(max_workers=safe_workers) as pool:
            futures = {pool.submit(_generate_single_thumbnail_with_status, vault_dir, p): p for p in todo}
            processed = 0
            for fut in as_completed(futures):
                processed += 1
                media_path, data_uri, bucket = fut.result()
                if bucket in buckets:
                    buckets[bucket] += 1
                if data_uri:
                    current_pack[media_path] = data_uri
                    generated += 1
                    if len(current_pack) >= pack_size:
                        flush_current(next_idx, current_pack)
                        next_idx += 1
                        current_pack = {}
                else:
                    failed += 1
                if progress_cb and (processed % 250 == 0 or processed == total_todo):
                    progress_cb(processed, total_todo)

        if current_pack:
            flush_current(next_idx, current_pack)

    final_packs = sorted(p.name for p in thumbs_dir.glob("t_*.json"))
    thumb_pack_paths = [f"thumbs/{name}" for name in final_packs]

    stats_out = {
        "total_media_candidates": len(candidates),
        "reused_existing": skipped,
        "generated_new": generated,
        "failed_or_missing": failed,
        "buckets": buckets,
        "pack_count": len(thumb_pack_paths),
        "thumbPacks": thumb_pack_paths,
    }
    (thumbs_dir / "thumb_stats.json").write_text(json.dumps(stats_out, indent=2), encoding="utf-8")
    return stats_out
