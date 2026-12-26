"""Security guard ensuring zero personal secrets, paths, or databases exist outside personal_data/."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

FORBIDDEN_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".crypt14", ".crypt15", ".vcf", ".env"}
FORBIDDEN_DIR_NAMES = {"personal_data", ".venv", "node_modules", "__pycache__", ".pytest_cache", "dist"}
HEX64_PATTERN = re.compile(r"\b[0-9a-fA-F]{64}\b")
# Ignore standard SHA-256 hashes inside lockfiles/tests if needed; warn on raw keys in source/config
SENSITIVE_FILENAMES = {"key_64digit.txt", "pull_state.json", "pull_issues.json", "drive_files_raw.json"}


@dataclass
class LeakFinding:
    path: Path
    reason: str


def scan_repo_for_leaks(repo_root: Path) -> list[LeakFinding]:
    """Scan all non-gitignored public files under `repo_root` for accidental personal data."""
    findings: list[LeakFinding] = []
    if not repo_root.exists():
        return findings

    for p in repo_root.rglob("*"):
        if not p.is_file() or p.resolve() == Path(__file__).resolve():
            continue
        rel_parts = set(p.relative_to(repo_root).parts[:-1])
        if rel_parts & FORBIDDEN_DIR_NAMES:
            continue
        # Double-check forbidden dirs didn't sneak in as non-ignored files
        if p.name in SENSITIVE_FILENAMES or p.suffix.lower() in FORBIDDEN_EXTENSIONS:
            findings.append(LeakFinding(p, f"Forbidden personal/DB file: {p.name}"))
            continue
        if p.suffix.lower() in {".py", ".ts", ".tsx", ".js", ".json", ".md", ".html", ".bat"} and p.stat().st_size < 512_000:
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "E:\\whatsappfix" in text or "E:/whatsappfix" in text:
                findings.append(LeakFinding(p, "Hardcoded local vault path 'whatsappfix' found outside personal_data/"))
            # Flag potential raw 64-hex key only outside unit tests / package-lock
            if "tests" not in rel_parts and p.name != "package-lock.json":
                for m in HEX64_PATTERN.finditer(text):
                    # Check nearby context for key indicator
                    ctx = text[max(0, m.start() - 40) : m.end() + 40].lower()
                    if "key" in ctx or "crypt" in ctx or "secret" in ctx:
                        findings.append(LeakFinding(p, "Potential 64-digit encryption key literal detected"))
    return findings
