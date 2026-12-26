# WTSB — WhatsApp Vault Builder (Standalone)

Local, privacy-first Python vault builder for backing up WhatsApp via USB (`adb`), non-destructively merging `.crypt15`/`.crypt14` backups with full anti-delete preservation, importing old `.zip`/`.txt` exports, generating `160px .webp` thumbnail packs, compiling the `pwa_index/` bundle for **Vault Viewer**, and (optionally in Stage 3) copying safely to Google Drive via `rclone`.

## Quick Start (Windows)
1. **Prerequisites:** Python **3.11+**, plus optional CLI tools on `PATH`: `adb` (Android Platform Tools), `ffmpeg`, `sqlite3`, and `rclone`.
2. **Web Dashboard (recommended):** Double-click **`Start_Web_UI.bat`**. On first run it creates `.venv/`, installs `requirements.txt`, and opens `http://127.0.0.1:8765/` (strictly localhost-only).
3. **CLI Menu:** Double-click **`Start_Vault.bat`** (or pass CLI args like `Start_Vault.bat doctor` / `Start_Vault.bat recheck-imports`).
4. Copy `personal_data/config.example.json` to `personal_data/config.json` (or configure everything right inside the Web UI Settings tab).

## Privacy & GitHub-Clean Layout
All personal paths, encryption key references, and key history live strictly inside **`personal_data/`** (gitignored except `config.example.json`). Media (`50 GB+`) and databases live in your **external Vault folder** (e.g. `D:\WhatsApp_Vault\`):
```text
<Vault Folder>\
├── Databases\            # Encrypted WhatsApp msgstore.db.crypt15 copies
├── Media\                # Pure phone media (additive delta updates only)
├── Cold_Backup\          # Rolling atomic pre-merge SQLite safety snapshot
├── pwa_index\            # Compiled shards, bundles, search index & WebP thumb packs
├── master_vault.sqlite   # Permanent anti-delete archive
├── contacts.vcf          # Deduplicated contacts
├── logs\                 # Automatic run reports & health checks
└── _extras\              # zip_imports, snapshots, media_conflicts, sync_records, chat_exports
```

## Key Features
- **1-Click Delta Phone Update (`Update`):** Pre-checks USB, latest `.crypt15`, contacts, key, and disk space; copies only new files; preserves deleted & edited messages (`message_revisions`).
- **Universal `.zip` / `.txt` Importer + `Recheck Imports`:** Supports nested `.zip`, deep folders, standalone `.txt`, multi-file drag-and-drop, 4-tier matching (JID/phone → `contacts.vcf` → inner sender → message overlap), SHA-256 disk deduplication (with cached hashes for fast re-checks), alignment flip, split-chat merge, and editable batch marks (`Mark 1`, `Mark 2`, ...).
- **Fast Resumable Caching:** SQLite WAL mode, size-aware delta ADB scans, `thumb_index.json` fast thumbnail resume, and `mtime+size` SHA-256 cache for `_extras/zip_imports/`.
- **Leak Guard:** Run `Start_Vault.bat check-leaks` before pushing to GitHub.
- **Cloud Drive (Stage 3, Locked):** Additive `rclone copy` only (never `rclone sync`).

## Tests
```bash
.venv\Scripts\python.exe -m pytest tests\test_vault_builder.py -v
```
