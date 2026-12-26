<div align="center">

# WTSB — WhatsApp Vault Builder

**Offline-first, non-root Python engine & localhost web dashboard for permanent, anti-delete WhatsApp archiving.**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?style=for-the-badge&logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![Zero Electron](https://img.shields.io/badge/Zero-Electron-21C063?style=for-the-badge)](#architecture)
[![Privacy First](https://img.shields.io/badge/Privacy-Local%20Only-10B981?style=for-the-badge&logo=shield&logoColor=white)](#privacy--security)
[![MIT License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](LICENSE)

**Companion Viewer:** [WTSV — WhatsApp Archive Viewer PWA](https://github.com/Divyanshup1-master/WTSV)

</div>

---

## Why WTSB?

Standard chat exports lose deleted messages, drop edit history, choke on massive archives, and force you to trust third-party apps. **WTSB** gives you **100% local ownership** of your WhatsApp history without rooting your phone:

- **Non-Root E2E Decryption:** Decrypts official `.crypt15` / `.crypt14` backups using your 64-digit E2E key via `wa-crypt-tools` (with optional Windows Credential Manager / `keyring` DPAPI storage).
- **True Max Preservation (Anti-Delete + Edit History):** Append-only SQLite merge keyed on `(canon_jid, key_id, from_me)` — deleted/revoked messages and previous message edits are permanently preserved instead of overwritten.
- **Fast Delta Phone Updates:** Size-aware batched `adb` scan pulls **only new files** without re-copying multi-gigabyte media libraries.
- **Universal `.zip` / `.txt` Importer:** Merges nested ZIPs, deep folders, or standalone `_chat.txt` exports with 4-tier identity matching, SHA-256 disk deduplication, split-chat merge detection, and editable batch marks.
- **Compiled PWA Index:** Compiles sharded JSON message/media/search indexes plus `160px .webp` thumbnail packs ready for instant `120Hz` browsing in **[WTSV](https://github.com/Divyanshup1-master/WTSV)**.

---

## Architecture

```mermaid
flowchart LR
    A["Android Phone (USB / ADB)"] -->|"Size-aware delta pull"| B["Databases/ (.crypt15) + Media/"]
    Z["Old .zip / _chat.txt Exports"] -->|"4-tier match + SHA-256 dedup"| E["_extras/zip_imports/"]
    B -->|"64-digit key (non-root)"| C["Decryptor (wa-crypt-tools)"]
    C -->|"Append-only merge"| D[("master_vault.sqlite")]
    E -->|"Tagged Hybrid / ZIP"| D
    D -->|"Pre-merge PRAGMA check"| F["Cold_Backup/ Snapshot"]
    D --> G["Thumbnailer (4-worker WebP)"]
    G --> H["Exporter (Shards + Search + Thumb Index)"]
    H --> I["pwa_index/ → WTSV Viewer PWA"]
```

---

## Feature Matrix

| Capability | What It Does |
| :--- | :--- |
| **Localhost Web UI (`Start_Web_UI.bat`)** | Step-by-step browser dashboard on `127.0.0.1:8765` with live progress bars, inline instructions, light/dark themes, and diagnostics reports. |
| **CLI Launcher (`Start_Vault.bat`)** | Menu-driven & scriptable CLI (`doctor`, `update`, `recheck-imports`, `check-leaks`, etc.). Auto-creates `.venv/` on first run. |
| **Delta ADB Media Sync** | Batched `find ... -exec stat` phone scan, filename sanitization, byte-size verification, `workers=1` safe video pulls, auto-retry on truncated files. |
| **Atomic Safety Snapshots** | Rolling `Cold_Backup/master_vault.pre_merge.sqlite` gated on `PRAGMA quick_check == 'ok'` before every merge. |
| **Contact & `@lid` Resolution** | Merges `contacts.vcf` (deduplicated) with WhatsApp `@lid` → `@s.whatsapp.net` JID mapping so group senders never split identities. |
| **3-Tier Media Matcher & WebP Thumbnails** | Matches media by `file_path` → filename + `from_me` → `file_hash`; generates `160px .webp` packs via `ffmpeg` (`0.5s` frame with `0s` retry for micro-clips). |
| **Single-Pass PWA Compiler** | Emits `manifest.json`, `chats_list.json`, message shards & small-chat bundles, complete per-chat media shards, `thumb_index.json`, full-text search shards, `calls_list.json`, and `stats_summary.json`. |
| **Built-In Leak Guard** | `check-leaks` scans your workspace before pushing to GitHub to block personal paths, DBs, keys, or secrets. |
| **Resumable Cloud Mode (Additive)** | Optional `rclone copy` integration (never `rclone sync`) for private Google Drive backups. |

---

## Project Scale & Tech Stack

| Metric / Layer | Details |
| :--- | :--- |
| **Source Codebase** | **23 source files** · **~11,260 lines** (Python, JS, HTML, CSS) |
| **Core Engine** | Python 3.11+, SQLite3 (WAL mode), `wa-crypt-tools`, `keyring` |
| **Media & Tools** | `ffmpeg` (`libwebp` thumbnails), `adb` (Android Platform Tools), optional `rclone` |
| **Web Dashboard** | Zero-framework vanilla HTML / CSS / JS served strictly on `127.0.0.1` |
| **Testing & Hygiene** | `pytest` unit test suite (`tests/test_vault_builder.py`), built-in `check-leaks` scanner |

---

## Vault Folder Layout (Stored Externally)

Source code stays clean and read-only inside this repo. All personal data lives in your **external Vault folder**:

```text
<Vault Folder>/
├── Databases/             # Raw encrypted msgstore.db.crypt15 copies
├── Media/                 # Additive mirror of phone WhatsApp Media/
├── Cold_Backup/           # Rolling verified pre-merge SQLite snapshots
├── pwa_index/             # Compiled JSON shards, search index & WebP thumb packs
├── master_vault.sqlite    # Permanent append-only anti-delete archive
├── contacts.vcf           # Deduplicated contact directory
├── logs/                  # Automated health reports & run logs
└── _extras/
    ├── viewer_state/      # Portable WTSV edits (stars, pins, theme, prefs)
    ├── zip_imports/       # Imported .zip / _chat.txt exports
    ├── exports/           # Exported .txt / .zip chats from WTSV
    ├── media_conflicts/   # Preserved copies when filenames collide
    ├── snapshots/         # Extra safety snapshots
    └── sync_records/      # Per-run sync manifests
```

---

## Quick Start (Windows)

### Prerequisites
- **Python 3.11+**
- Optional CLI tools on `PATH` (for full phone sync & thumbnails):
  - `adb` (Android Platform Tools)
  - `ffmpeg`
  - `rclone` *(optional, for additive cloud copy)*

### Launch
1. **Web Dashboard *(Recommended)*:**
   Double-click **`Start_Web_UI.bat`** — auto-creates `.venv/`, installs `requirements.txt`, and opens `http://127.0.0.1:8765/`.
2. **CLI Menu:**
   Double-click **`Start_Vault.bat`** (or pass arguments like `Start_Vault.bat doctor`, `Start_Vault.bat recheck-imports`, `Start_Vault.bat check-leaks`).
3. **Config:**
   Copy `personal_data/config.example.json` → `personal_data/config.json` (gitignored), or configure right inside the Web UI Settings tab.

### Run Automated Tests & Leak Check
```bash
.venv\Scripts\python.exe -m pytest tests\test_vault_builder.py -v
.venv\Scripts\python.exe -m vault_builder check-leaks
```

---

## Privacy & Security

- **Strict `.gitignore`:** Blocks `personal_data/*` (except `config.example.json`), `key_history.json`, `*.db`, `*.sqlite`, `*.crypt*`, `*.vcf`, `Media/`, `pwa_index/`, `_extras/`, `Cold_Backup/`, `logs/`, and `.venv/`.
- **Localhost Only:** Web UI binds strictly to `127.0.0.1` with zero external telemetry or cloud servers required.
- **No Personal Data in Repo:** Deleting `personal_data/` leaves 100% clean vanilla source code.

---

## License

Released under the [MIT License](LICENSE). Pair with **[WTSV](https://github.com/Divyanshup1-master/WTSV)** for the full offline archive experience.
