"""Configuration and environment diagnostics for standalone Vault Builder."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

BUILDER_ROOT = Path(__file__).resolve().parent.parent
PERSONAL_DIR = BUILDER_ROOT / "personal_data"
CONFIG_PATH = PERSONAL_DIR / "config.json"


@dataclass
class VaultConfig:
    vault_dir: str = ""
    key_file: str = ""
    drive_remote: str = "gdrive"
    drive_folder: str = "whatsapp_archive"
    thumb_workers: int = 4
    selected_phone_serial: str = ""
    phone_profiles: dict[str, str] = field(default_factory=dict)
    recent_vault_dirs: list[str] = field(default_factory=list)
    last_zip_dir: str = ""
    last_export_dir: str = ""
    last_copy_name: str = ""
    my_phone_number: str = ""
    my_export_names: str = "You"

    @property
    def vault_path(self) -> Path:
        return Path(self.vault_dir)

    @property
    def db_dir(self) -> Path:
        return self.vault_path / "Databases"

    @property
    def media_dir(self) -> Path:
        return self.vault_path / "Media"

    @property
    def extras_dir(self) -> Path:
        return self.vault_path / "_extras"

    @property
    def zip_imports_dir(self) -> Path:
        return self.extras_dir / "zip_imports"

    @property
    def snapshots_dir(self) -> Path:
        return self.extras_dir / "snapshots"

    @property
    def conflicts_dir(self) -> Path:
        return self.extras_dir / "media_conflicts"

    @property
    def phone_profiles_dir(self) -> Path:
        return self.extras_dir / "phone_profiles"

    @property
    def chat_exports_dir(self) -> Path:
        return self.extras_dir / "chat_exports"

    @property
    def sync_records_dir(self) -> Path:
        return self.extras_dir / "sync_records"

    @property
    def cloud_pending_path(self) -> Path:
        return self.sync_records_dir / "cloud_pending_ledger.json"

    @property
    def raw_db(self) -> Path:
        return self.vault_path / "msgstore.db"

    @property
    def master_db(self) -> Path:
        return self.vault_path / "master_vault.sqlite"

    @property
    def vcf_path(self) -> Path:
        return self.vault_path / "contacts.vcf"

    @property
    def index_dir(self) -> Path:
        return self.vault_path / "pwa_index"

    @property
    def drive_json_path(self) -> Path:
        return self.vault_path / "drive_files_raw.json"


def load_config() -> VaultConfig:
    if CONFIG_PATH.is_file():
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return VaultConfig(
            vault_dir=str(data.get("vault_dir", "")),
            key_file=str(data.get("key_file", "")),
            drive_remote=str(data.get("drive_remote", "gdrive")),
            drive_folder=str(data.get("drive_folder", "whatsapp_archive")),
            thumb_workers=int(data.get("thumb_workers", 4)),
            selected_phone_serial=str(data.get("selected_phone_serial", "")),
            phone_profiles={
                str(k): str(v) for k, v in (data.get("phone_profiles") or {}).items()
            }
            if isinstance(data.get("phone_profiles"), dict)
            else {},
            recent_vault_dirs=[str(p) for p in (data.get("recent_vault_dirs") or []) if str(p).strip()],
            last_zip_dir=str(data.get("last_zip_dir", "")),
            last_export_dir=str(data.get("last_export_dir", "")),
            last_copy_name=str(data.get("last_copy_name", "")),
            my_phone_number=str(data.get("my_phone_number", "")),
            my_export_names=str(data.get("my_export_names", "You") or "You"),
        )
    return VaultConfig()


def remember_vault_dir(cfg: VaultConfig, new_dir: str) -> None:
    clean = str(new_dir or "").strip().strip('"')
    if not clean:
        return
    dedup = [clean] + [p for p in (cfg.recent_vault_dirs or []) if p.lower() != clean.lower()]
    cfg.recent_vault_dirs = dedup[:10]


def save_config(cfg: VaultConfig) -> None:
    PERSONAL_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(asdict(cfg), indent=2), encoding="utf-8")


def ensure_vault_dir(cfg: VaultConfig) -> VaultConfig:
    if not cfg.vault_dir:
        entered = input("Enter external Vault folder path (e.g. D:\\WhatsApp_Vault): ").strip().strip('"')
        if not entered:
            raise ValueError("Vault folder path is required.")
        cfg.vault_dir = entered
        if not cfg.key_file:
            cfg.key_file = str(Path(entered) / "key_64digit.txt")
        save_config(cfg)
    cfg.vault_path.mkdir(parents=True, exist_ok=True)
    return cfg


def run_doctor() -> dict[str, str]:
    """Check required external CLI & Python prerequisites."""
    checks: dict[str, str] = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
    for tool, args in [
        ("adb", ["adb", "version"]),
        ("sqlite3", ["sqlite3", "--version"]),
        ("rclone", ["rclone", "version"]),
        ("ffmpeg", ["ffmpeg", "-version"]),
    ]:
        exe = shutil.which(tool)
        if not exe:
            checks[tool] = "MISSING"
            continue
        res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
        first_line = (res.stdout or res.stderr or "").splitlines()[0] if (res.stdout or res.stderr) else "OK"
        checks[tool] = first_line[:90]

    for mod in ("PIL", "vobject", "wa_crypt_tools"):
        try:
            __import__(mod)
            checks[f"py:{mod}"] = "OK"
        except ImportError:
            checks[f"py:{mod}"] = "MISSING"
    return checks
