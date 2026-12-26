"""Deduplicating vCard (.vcf) contact merger for WTSB.

Merges newly pulled Google Contacts `.vcf` exports into the vault's master `contacts.vcf`
without creating duplicate entries (deduplicated by normalized phone digits / last-10-digits
and fallback normalized full name).
"""

from __future__ import annotations

import os
import re
from pathlib import Path


def _norm_phone_key(raw: str) -> str:
    digits = re.sub(r"\D+", "", raw or "")
    if len(digits) >= 10:
        return digits[-10:]
    return digits


def _split_vcards(text: str) -> list[str]:
    cards: list[str] = []
    cur: list[str] = []
    inside = False
    for line in text.splitlines():
        up = line.strip().upper()
        if up == "BEGIN:VCARD":
            inside = True
            cur = [line.strip()]
        elif inside:
            cur.append(line.rstrip("\r\n"))
            if up == "END:VCARD":
                cards.append("\n".join(cur))
                cur = []
                inside = False
    return cards


def _extract_card_keys(card: str) -> tuple[set[str], str]:
    phones: set[str] = set()
    fn = ""
    for line in card.splitlines():
        if ":" not in line:
            continue
        left, val = line.split(":", 1)
        prop = left.split(";", 1)[0].strip().upper()
        v_clean = val.strip()
        if prop == "TEL" and v_clean:
            pk = _norm_phone_key(v_clean)
            if pk:
                phones.add(pk)
        elif prop == "FN" and v_clean and not fn:
            fn = re.sub(r"\s+", " ", v_clean).strip()
    return phones, fn


def _card_richness(card: str) -> int:
    return len(card) + card.upper().count("EMAIL") * 25 + card.upper().count("TEL") * 15


def merge_vcf_files(existing_vcf: Path | None, incoming_vcf: Path, out_vcf: Path) -> dict[str, int]:
    """Merge `incoming_vcf` into `existing_vcf` -> write deduplicated `out_vcf` atomically."""
    if not incoming_vcf.is_file():
        return {"existing": 0, "incoming": 0, "added": 0, "updated": 0, "duplicates_skipped": 0, "total": 0}

    old_cards = _split_vcards(existing_vcf.read_text(encoding="utf-8", errors="ignore")) if (existing_vcf and existing_vcf.is_file()) else []
    new_cards = _split_vcards(incoming_vcf.read_text(encoding="utf-8", errors="ignore"))

    merged: list[str] = []
    phone_to_idx: dict[str, int] = {}
    name_to_idx: dict[str, int] = {}

    def _register(card: str, idx: int) -> None:
        phones, fn = _extract_card_keys(card)
        for pk in phones:
            phone_to_idx[pk] = idx
        if not phones and fn:
            name_to_idx[fn.lower()] = idx

    # Seed with existing cards (deduplicating any existing duplicates too!)
    for card in old_cards:
        phones, fn = _extract_card_keys(card)
        hit = next((phone_to_idx[pk] for pk in phones if pk in phone_to_idx), None)
        if hit is None and not phones and fn:
            hit = name_to_idx.get(fn.lower())
        if hit is None:
            idx = len(merged)
            merged.append(card)
            _register(card, idx)
        elif _card_richness(card) > _card_richness(merged[hit]):
            merged[hit] = card
            _register(card, hit)

    base_count = len(merged)
    added = 0
    updated = 0
    skipped = 0

    for card in new_cards:
        phones, fn = _extract_card_keys(card)
        hit = next((phone_to_idx[pk] for pk in phones if pk in phone_to_idx), None)
        if hit is None and not phones and fn:
            hit = name_to_idx.get(fn.lower())
        if hit is None:
            idx = len(merged)
            merged.append(card)
            _register(card, idx)
            added += 1
        else:
            old_card = merged[hit]
            if card.strip() != old_card.strip() and _card_richness(card) >= _card_richness(old_card):
                merged[hit] = card
                _register(card, hit)
                updated += 1
            else:
                skipped += 1

    out_vcf.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_vcf.with_name(f"{out_vcf.name}.tmp")
    tmp.write_text("\n".join(merged) + ("\n" if merged else ""), encoding="utf-8")
    os.replace(tmp, out_vcf)

    return {
        "existing": base_count,
        "incoming": len(new_cards),
        "added": added,
        "updated": updated,
        "duplicates_skipped": skipped,
        "total": len(merged),
    }
