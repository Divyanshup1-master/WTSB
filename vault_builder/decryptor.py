"""Decrypt WhatsApp .crypt14 / .crypt15 backups via wa-crypt-tools.

Supports Windows Credential Manager (DPAPI via `keyring`) for encrypted 64-digit
key storage so you do not need to rely solely on plaintext key files.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
KEYRING_SERVICE = "wa-vault-builder"
KEYRING_ACCOUNT = "crypt15_64digit_hex_key"


def load_key_from_keyring() -> str | None:
    try:
        import keyring  # type: ignore

        val = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if val:
            cleaned = re.sub(r"\s+", "", val)
            if HEX64_RE.match(cleaned):
                return cleaned.lower()
    except Exception:
        pass
    return None


def save_key_to_keyring(hex_key: str) -> bool:
    cleaned = re.sub(r"\s+", "", hex_key or "")
    if not HEX64_RE.match(cleaned):
        return False
    try:
        import keyring  # type: ignore

        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, cleaned.lower())
        return True
    except Exception:
        return False


def resolve_key_input(key_arg: str | None, key_file_cfg: str | None) -> str:
    """Return a validated 64-hex key string or existing keyfile path, checking keyring then file then prompt."""
    if key_arg:
        cleaned = re.sub(r"\s+", "", key_arg)
        if HEX64_RE.match(cleaned):
            save_key_to_keyring(cleaned.lower())
            return cleaned.lower()
        if Path(key_arg).is_file():
            return key_arg

    kr = load_key_from_keyring()
    if kr:
        return kr

    if key_file_cfg and Path(key_file_cfg).is_file():
        content = Path(key_file_cfg).read_text(encoding="utf-8").strip()
        cleaned = re.sub(r"\s+", "", content)
        if HEX64_RE.match(cleaned):
            save_key_to_keyring(cleaned.lower())
            return cleaned.lower()
        return key_file_cfg

    entered = input("Paste your 64-digit WhatsApp encryption key (spaces ok) or keyfile path: ").strip()
    cleaned = re.sub(r"\s+", "", entered)
    if HEX64_RE.match(cleaned):
        saved_kr = save_key_to_keyring(cleaned.lower())
        if saved_kr:
            print("Saved key securely in Windows Credential Manager (DPAPI).")
        elif key_file_cfg:
            Path(key_file_cfg).parent.mkdir(parents=True, exist_ok=True)
            Path(key_file_cfg).write_text(cleaned.lower(), encoding="utf-8")
        return cleaned.lower()
    if Path(entered).is_file():
        return entered
    raise ValueError("Invalid key: expected 64 hexadecimal characters or a valid key file path.")


def decrypt_backup(crypt_path: Path, out_db: Path, key_or_path: str) -> Path:
    """Decrypt crypt_path -> out_db and run PRAGMA integrity_check."""
    if not crypt_path.is_file():
        raise FileNotFoundError(f"Encrypted backup not found: {crypt_path}")
    out_db.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [sys.executable, "-m", "wa_crypt_tools.wadecrypt", "-f", key_or_path, str(crypt_path), str(out_db)],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if res.returncode != 0 or not out_db.is_file():
        raise RuntimeError(f"Decryption failed for {crypt_path} (exit {res.returncode}).")

    con = sqlite3.connect(f"file:{out_db}?mode=ro", uri=True)
    try:
        status = con.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        con.close()
    if status != "ok":
        raise RuntimeError(f"Decrypted DB failed SQLite integrity_check: {status}")
    return out_db
