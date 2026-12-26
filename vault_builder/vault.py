"""Standalone CLI and interactive launcher for WTSB (WhatsApp Vault Builder)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .adb_sync import ensure_adb_device, pull_all_media, pull_db_and_vcf, pull_latest_vcf, scan_phone_media_diff
from .chat_transcript import export_single_chat_transcript
from .check_leaks import scan_repo_for_leaks
from .config import BUILDER_ROOT, ensure_vault_dir, load_config, remember_vault_dir, run_doctor, save_config
from .decryptor import decrypt_backup, resolve_key_input
from .diagnostics import log_line, run_vault_verification, write_health_report
from .key_history import is_wrong_key_error, record_key_event
from .drive_sync import (
    configure_drive_interactive,
    fetch_drive_file_ids,
    upload_all_staged,
    upload_cold_backups,
    upload_media,
    upload_pwa_index,
)
from .exporter import export_pwa_index
from .import_recheck import fix_dedup_zip_media, fix_flip_sender, fix_merge_chats, recheck_imports, update_batch_mark
from .master_vault import merge_whatsapp_db, merge_zip_export
from .media_matcher import match_master_media
from .thumbnailer import build_thumbnail_packs


def _print_banner() -> None:
    print("=" * 68)
    print("  WTSB - WhatsApp Vault Builder (Standalone Local Edition)")
    print("=" * 68)


def cmd_doctor() -> None:
    print("\n--- Prerequisite Check (Doctor) ---")
    for k, v in run_doctor().items():
        print(f"  {k:12s}: {v}")


def _cmd_check_leaks(targets: list[Path]) -> bool:
    all_ok = True
    for target in targets:
        if not target.exists():
            continue
        print(f"\n--- Secret & Leak Guard ({target}) ---")
        findings = scan_repo_for_leaks(target)
        if not findings:
            print("  [PASS] 0 leaks found outside personal_data/. Workspace is clean.")
        else:
            all_ok = False
            for item in findings:
                print(f"  [LEAK] {item.path}: {item.reason}")
            print(f"  [FAIL] {len(findings)} potential leak(s) detected!")
    return all_ok


def _rebuild_index_pipeline(cfg, skip_thumbs: bool = False) -> None:
    vdir = cfg.vault_path
    report_path = vdir / "unmatched_media_report.txt"
    print("\n[Step 1/3] Running 3-tier media matcher against Media/ ...")
    mstats = match_master_media(cfg.master_db, cfg.media_dir, report_path=report_path, update_db=True)
    print(
        f"  Disk files: {mstats['disk_files']:,} | DB media rows: {mstats['total_media_rows']:,} | "
        f"Tier1={mstats['tier1_path']:,} Flip={mstats['tier1_sent_flip']:,} "
        f"Name={mstats['tier2_filename']:,} SHA={mstats['tier3_sha256']:,} "
        f"Unmatched={mstats['unmatched']:,}"
    )

    if not skip_thumbs:
        print(f"\n[Step 2/3] Generating resumable 160px .webp thumbnail packs ({cfg.thumb_workers} workers) ...")
        tstats = build_thumbnail_packs(
            master_db=cfg.master_db,
            vault_dir=vdir,
            index_dir=cfg.index_dir,
            workers=cfg.thumb_workers,
            progress_cb=lambda done, tot: print(f"  thumbnails: {done:,}/{tot:,}", flush=True),
        )
        print(
            f"  Thumbs: reused={tstats['reused_existing']:,}, new={tstats['generated_new']:,}, "
            f"packs={tstats['pack_count']:,}, skipped/missing={tstats['failed_or_missing']:,}"
        )

    print("\n[Step 3/3] Exporting bundled & sharded pwa_index/ ...")
    manifest = export_pwa_index(
        master_db=cfg.master_db,
        index_dir=cfg.index_dir,
        drive_json_path=cfg.drive_json_path if cfg.drive_json_path.exists() else None,
    )
    print(
        f"  Exported: {manifest['totalChats']:,} chats, {manifest['totalMessages']:,} messages, "
        f"{manifest['totalCalls']:,} calls | small bundles={len(manifest['smallChatBundles'])}, "
        f"large shards={manifest['shardsCount']}, thumb packs={len(manifest['thumbPacks'])}"
    )


def interactive_menu() -> None:
    cfg = load_config()
    _print_banner()
    if cfg.vault_dir:
        print(f"Vault folder : {cfg.vault_dir}")
    else:
        print("Vault folder : (not set yet - will prompt on first action)")
    print(f"Drive target : {cfg.drive_remote}:{cfg.drive_folder}\n")

    while True:
        print(
            """
Choose an action:
  [1] Doctor (verify adb, ffmpeg, rclone, sqlite3, Python libs)
  [2] First-Time Pull / Refresh DB + Contacts (.crypt15 + .vcf via ADB)
  [3] Pull / Resume All Media via ADB (safe per-file recovery on 99% stuck)
  [4] Decrypt msgstore.db.crypt15 (needs 64-digit key)
  [5] Merge DB into Master Vault (anti-delete preservation + VCF contacts)
  [6] Import Old Chat Export (.zip / _chat.txt) into Master Vault
  [7] Build / Rebuild PWA Index + 160px WebP Thumbnails + Media Match
  [8] 1-Click Phone Update (ADB Pull -> Decrypt -> Anti-Delete Merge -> Export)
  [9] Cloud Drive Mode [STAGE 3 LATER - DUMMY / PAUSED OFFLINE]
 [10] Configure Paths / Keys (saved in personal_data/config.json)
 [11] Secret & Leak Check (scan vault_builder & vault_viewer)
 [12] Verify Vault Health & Save Diagnostics Report (logs/vault_health_report.json)
 [13] Export Single Chat Offline Transcript (.html or .txt)
 [14] Launch WTSB Local Web Dashboard (Browser UI)
  [0] Exit
"""
        )
        choice = input("Select [0-14]: ").strip()
        try:
            if choice == "0":
                print("Bye!")
                break
            elif choice == "1":
                cmd_doctor()
            elif choice == "2":
                cfg = ensure_vault_dir(cfg)
                ensure_adb_device()
                crypt_path, vcf_path = pull_db_and_vcf(cfg.vault_path)
                print(f"Saved DB: {crypt_path}\nSaved VCF: {vcf_path}")
            elif choice == "3":
                cfg = ensure_vault_dir(cfg)
                ensure_adb_device()
                upd = input("Update mode (skip folders already copied, only pull missing files)? [Y/n]: ").strip().lower()
                pull_all_media(cfg.vault_path, update_mode=(upd != "n"))
            elif choice == "4":
                cfg = ensure_vault_dir(cfg)
                crypt = cfg.db_dir / "msgstore.db.crypt15"
                raw_key = input("Paste 64-digit hex key (or Enter to read personal config key_file): ").strip()
                key = resolve_key_input(raw_key or None, cfg.key_file)
                out = decrypt_backup(crypt, cfg.raw_db, key)
                print(f"Decrypted OK -> {out}")
            elif choice == "5":
                cfg = ensure_vault_dir(cfg)
                if not cfg.raw_db.exists():
                    print(f"Decrypted DB not found at {cfg.raw_db}. Run [4] Decrypt first.")
                    continue
                anti = input("Mark vanished/deleted phone msgs as DELETED without erasing history? [Y/n]: ").strip().lower()
                stats = merge_whatsapp_db(
                    master_db=cfg.master_db,
                    source_db=cfg.raw_db,
                    vcf_path=cfg.vcf_path if cfg.vcf_path.exists() else None,
                    mark_vanished_as_deleted=(anti != "n"),
                )
                print("Merge summary:", stats)
            elif choice == "6":
                cfg = ensure_vault_dir(cfg)
                zpath = Path(input("Path to WhatsApp .zip or _chat.txt export: ").strip().strip('"'))
                cname = input("Target chat name or phone JID (e.g. 910000000000@s.whatsapp.net): ").strip()
                my_name = input("Your display name inside that export [You]: ").strip() or "You"
                stats = merge_zip_export(cfg.master_db, zpath, cfg.media_dir, cname, my_name=my_name)
                print("Import summary:", stats)
            elif choice == "7":
                cfg = ensure_vault_dir(cfg)
                if not cfg.master_db.exists():
                    print(f"Master Vault not found at {cfg.master_db}. Run [5] Merge first.")
                    continue
                skip_t = input("Skip thumbnail generation? [y/N]: ").strip().lower() == "y"
                _rebuild_index_pipeline(cfg, skip_thumbs=skip_t)
            elif choice == "8":
                cfg = ensure_vault_dir(cfg)
                ensure_adb_device()
                crypt_path, _vcf = pull_db_and_vcf(cfg.vault_path)
                pull_all_media(cfg.vault_path, update_mode=True)
                raw_key = input("Paste 64-digit key (or Enter to use saved key_file): ").strip()
                key = resolve_key_input(raw_key or None, cfg.key_file)
                decrypt_backup(crypt_path, cfg.raw_db, key)
                mstats = merge_whatsapp_db(
                    master_db=cfg.master_db,
                    source_db=cfg.raw_db,
                    vcf_path=cfg.vcf_path if cfg.vcf_path.exists() else None,
                    mark_vanished_as_deleted=True,
                )
                print("Anti-delete merge:", mstats)
                _rebuild_index_pipeline(cfg, skip_thumbs=False)
            elif choice == "9":
                print("\n[Stage 3 Cloud Mode is currently PAUSED / DUMMY while focusing on 100% Offline Vault]")
                gate = input("Type 'CLOUD' to unlock Drive options anyway, or press Enter to stay Offline: ").strip().upper()
                if gate != "CLOUD":
                    continue
                cfg = ensure_vault_dir(cfg)
                print(
                    """
  [a] Configure rclone remote (use custom Desktop Client ID!)
  [b] Upload Media/ (rclone copy + check --one-way)
  [c] Upload Cold_Backup/ (Databases + contacts.vcf)
  [d] Fetch Google Drive File IDs (drive_files_raw.json) & rebuild media_map.json
  [e] Upload pwa_index/ + build index_files_map.json (uploads manifest last!)
  [f] Full 4-Stage Upload (Cold -> Index -> Video/Docs -> Photos/Other)
"""
                )
                sub = input("Choose [a-f]: ").strip().lower()
                if sub == "a":
                    configure_drive_interactive(cfg.drive_remote)
                elif sub == "b":
                    upload_media(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
                elif sub == "c":
                    upload_cold_backups(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
                elif sub == "d":
                    fetch_drive_file_ids(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
                    if cfg.master_db.exists():
                        export_pwa_index(cfg.master_db, cfg.index_dir, drive_json_path=cfg.drive_json_path)
                elif sub == "e":
                    upload_pwa_index(cfg.index_dir, cfg.drive_remote, cfg.drive_folder)
                elif sub == "f":
                    upload_all_staged(cfg.vault_path, cfg.index_dir, cfg.drive_remote, cfg.drive_folder)
            elif choice == "11":
                _cmd_check_leaks([BUILDER_ROOT, BUILDER_ROOT.parent / "vault_viewer"])
            elif choice == "12":
                cfg = ensure_vault_dir(cfg)
                rep = run_vault_verification(cfg)
                rpath = write_health_report(
                    cfg, action="menu_verify_vault", status="ok" if rep["ok"] else "warnings", precomputed_report=rep
                )
                print(f"Health OK={rep['ok']} | DB={rep['masterDb']} | Index={rep['pwaIndex']}")
                if rep["warnings"]:
                    print("Warnings:", rep["warnings"])
                print(f"Saved diagnostics report -> {rpath}")
            elif choice == "13":
                cfg = ensure_vault_dir(cfg)
                if not cfg.master_db.exists():
                    print(f"Master Vault not found at {cfg.master_db}. Run [5] Merge first.")
                    continue
                q = input("Chat name or phone JID to export: ").strip()
                fmt = input("Format [html / txt] (default html): ").strip().lower() or "html"
                out_f = export_single_chat_transcript(cfg.master_db, q, cfg.vault_path / "Chat_Exports", fmt=fmt)
                print(f"Saved transcript -> {out_f}")
            elif choice == "14":
                from .web_ui import run_web_ui

                run_web_ui(port=8765, open_browser=True)
            elif choice == "10":
                vdir = input(f"Vault folder [{cfg.vault_dir or 'D:\\WhatsApp_Vault'}]: ").strip().strip('"')
                if vdir:
                    cfg.vault_dir = vdir
                kfile = input(f"Key file [{cfg.key_file}]: ").strip().strip('"')
                if kfile:
                    cfg.key_file = kfile
                remote = input(f"rclone remote [{cfg.drive_remote}]: ").strip()
                if remote:
                    cfg.drive_remote = remote
                dfolder = input(f"Drive folder [{cfg.drive_folder}]: ").strip()
                if dfolder:
                    cfg.drive_folder = dfolder
                save_config(cfg)
                print("Saved configuration to personal_data/config.json")
            else:
                print("Unknown choice.")
        except KeyboardInterrupt:
            print("\nAction interrupted.")
        except Exception as exc:
            diag = write_health_report(cfg, action=f"menu_{choice}", status="error", error=exc)
            print(f"\n[ERROR] {exc}")
            if diag:
                print(f"Saved full crash diagnostics -> {diag}")
                print("Tip: Ask your AI assistant to read that JSON file + logs/vault_builder_latest.log to fix it!")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wtsb", description="WTSB — Standalone WhatsApp Vault Builder")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("doctor", help="Verify installed prerequisites")
    pd = sub.add_parser("pull-db", help="Pull msgstore.db.crypt15 and contacts.vcf via ADB")
    pd.add_argument("--serial", default=None, help="Target phone ADB serial (optional for multi-phone)")
    pd.add_argument("--copy-name", default=None, help="Snapshot copy name saved in _extras/snapshots/")
    pd.add_argument("--skip-contacts", action="store_true", help="Skip pulling/merging contacts.vcf")

    pmv = sub.add_parser("preview-media", help="Read-only filename+size preview comparing phone vs PC Media/")
    pmv.add_argument("--serial", default=None, help="Target phone ADB serial (optional for multi-phone)")

    pm = sub.add_parser("pull-media", help="Pull Media/ folders via ADB with per-file fallback")
    pm.add_argument("--update", action="store_true", help="Resume / copy only missing files")
    pm.add_argument("--serial", default=None, help="Target phone ADB serial (optional for multi-phone)")
    pm.add_argument("--copy-name", default=None, help="Sync record name saved in _extras/sync_records/")
    pm.add_argument("--no-archive-conflicts", action="store_true", help="Do not archive size-mismatched old files")

    dec = sub.add_parser("decrypt", help="Decrypt msgstore.db.crypt15 to msgstore.db")
    dec.add_argument("--key", default=None, help="64-digit hex key or path to key file (or env WTSB_KEY_INPUT)")
    dec.add_argument("--input", default=None, help="Path to .crypt15 file")
    dec.add_argument("--output", default=None, help="Output .db path")

    mg = sub.add_parser("merge-db", help="Merge decrypted msgstore.db into master_vault.sqlite")
    mg.add_argument("--source", default=None, help="Source decrypted msgstore.db")
    mg.add_argument("--no-anti-delete", action="store_true")
    mg.add_argument("--force-same-phone", action="store_true", help="Override same-phone similarity guard")
    mg.add_argument("--copy-name", default=None, help="Tag merged snapshot with copy name")

    iz = sub.add_parser("import-zip", help="Import WhatsApp .zip / nested .zip / _chat.txt export into _extras/zip_imports/")
    iz.add_argument("path", help="Path to .zip or _chat.txt")
    iz.add_argument("--chat", default=None, help="Optional target chat name/number (auto-detected if omitted)")
    iz.add_argument("--me", default="You", help="Your display name in the export")
    iz.add_argument("--my-phone", default=None, help="Your own phone number (required unless saved in config)")
    iz.add_argument("--rebuild-index", action="store_true", help="Rebuild thumbnails & pwa_index after import")

    izb = sub.add_parser("import-zip-batch", help="Batch-import multiple .zip/.txt exports with one index rebuild")
    izb.add_argument("--manifest", required=True, help="Path to JSON file listing [{path, chat?}] items")
    izb.add_argument("--me", default="You", help="Your display name in exports")
    izb.add_argument("--my-phone", default=None, help="Your own phone number (required unless saved in config)")
    izb.add_argument("--rebuild-index", action="store_true", help="Rebuild thumbnails & pwa_index once at the end")

    sub.add_parser("match-media", help="Run 3-tier media matcher against Media/")

    th = sub.add_parser("thumbnails", help="Build 160px .webp thumbnail packs")
    th.add_argument("--workers", type=int, default=4)
    th.add_argument("--limit", type=int, default=None)

    ex = sub.add_parser("export", help="Build pwa_index/ (optionally after matching + thumbnails)")
    ex.add_argument("--skip-thumbs", action="store_true")
    ex.add_argument("--skip-match", action="store_true")

    up = sub.add_parser("update", help="1-click phone update (pull -> decrypt -> anti-delete merge -> export)")
    up.add_argument("--skip-db", action="store_true", help="Skip pulling/decrypting/merging messages database")
    up.add_argument("--skip-contacts", action="store_true", help="Skip checking/merging contacts.vcf")
    up.add_argument("--reuse-local-db", action="store_true", help="Reuse Databases/msgstore.db.crypt15 already on PC")
    up.add_argument("--no-pull-media", action="store_true", help="Skip pulling Media/ delta via ADB")
    up.add_argument("--skip-thumbs", action="store_true", help="Skip thumbnail generation during export")
    up.add_argument("--serial", default=None, help="Target phone ADB serial (optional for multi-phone)")
    up.add_argument("--copy-name", default=None, help="Named snapshot/sync record copy name")
    up.add_argument("--force-same-phone", action="store_true", help="Override same-phone similarity guard")
    up.add_argument("--no-archive-conflicts", action="store_true", help="Do not archive size-mismatched old files")

    dr = sub.add_parser("drive", help="Safe additive Google Drive operations via rclone")
    dr.add_argument("action", choices=["media", "cold", "ids", "index", "staged", "config"])
    dr.add_argument("--rebuild-index", action="store_true", help="After `ids`, rebuild pwa_index media_map.json")

    cl = sub.add_parser("check-leaks", help="Security guard checking for leaked DBs, keys, or personal paths")
    cl.add_argument("--path", default=None, help="Directory to scan (defaults to vault_builder + sibling vault_viewer)")

    sub.add_parser("verify-vault", help="Audit master_vault.sqlite + pwa_index/ and save logs/vault_health_report.json")
    ri = sub.add_parser("recheck-imports", help="Read-only audit of imported chats (alignment, split duplicates, duplicate media)")
    ri.add_argument("--no-disk", action="store_true", help="Skip SHA-256 scan of _extras/zip_imports/")
    ri.add_argument("--json", action="store_true", help="Print JSON summary")

    ec = sub.add_parser("export-chat", help="Export a single chat as standalone offline .html or .txt")
    ec.add_argument("chat", help="Contact name or canonical phone JID")
    ec.add_argument("--format", choices=["html", "txt"], default="html")

    wb = sub.add_parser("web", help="Launch WTSB local web dashboard in your browser (127.0.0.1 only)")
    wb.add_argument("--port", type=int, default=8765, help="Local port (default 8765)")
    wb.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")

    args = parser.parse_args(argv)
    if not args.command:
        interactive_menu()
        return 0

    if args.command == "doctor":
        cmd_doctor()
        return 0
    if args.command == "web":
        from .web_ui import run_web_ui

        run_web_ui(port=int(args.port), open_browser=not args.no_browser)
        return 0
    if args.command == "check-leaks":
        targets = [Path(args.path)] if args.path else [BUILDER_ROOT, BUILDER_ROOT.parent / "vault_viewer"]
        ok = _cmd_check_leaks(targets)
        return 0 if ok else 2

    cfg = ensure_vault_dir(load_config())

    try:
        if args.command == "pull-db":
            target_serial = args.serial or cfg.selected_phone_serial or None
            ensure_adb_device(serial=target_serial)
            c, v = pull_db_and_vcf(
                cfg.vault_path,
                serial=target_serial,
                copy_name=args.copy_name,
                pull_vcf=not args.skip_contacts,
            )
            if args.copy_name:
                cfg.last_copy_name = str(args.copy_name)
                save_config(cfg)
            print(f"DB: {c}\nVCF: {v}", flush=True)
        elif args.command == "preview-media":
            target_serial = args.serial or cfg.selected_phone_serial or None
            ensure_adb_device(serial=target_serial)
            print("[Step 1/1] Scanning phone Media/ folders & loose files (0 bytes downloaded) ...", flush=True)
            diff = scan_phone_media_diff(
                cfg.vault_path,
                serial=target_serial,
                progress_cb=lambda idx, tot, name: print(f"[{idx}/{tot}] [scan] Checking '{name}' ...", flush=True),
            )
            new_mb = diff["newBytes"] / (1024 * 1024)
            print(
                f"[MEDIA PREVIEW] {diff['identicalCount']:,} identical | {diff['newCount']:,} new to pull "
                f"({new_mb:.1f} MB) | {diff['preservedDeletedFromPhoneCount']:,} phone-deleted kept safe | "
                f"{diff['sizeChangedCount']:,} size-changed",
                flush=True,
            )
            if diff["folderBreakdown"]:
                for fname, counts in sorted(diff["folderBreakdown"].items()):
                    if counts["new"] or counts["sizeChanged"]:
                        print(
                            f"  - {fname}: +{counts['new']} new, {counts['sizeChanged']} size-changed, "
                            f"{counts['identical']} same, {counts['preservedDeletedFromPhone']} kept",
                            flush=True,
                        )
        elif args.command == "pull-media":
            target_serial = args.serial or cfg.selected_phone_serial or None
            ensure_adb_device(serial=target_serial)
            pull_all_media(
                cfg.vault_path,
                update_mode=bool(args.update),
                serial=target_serial,
                copy_name=args.copy_name,
                archive_conflicts=not args.no_archive_conflicts,
            )
            if args.copy_name:
                cfg.last_copy_name = str(args.copy_name)
                save_config(cfg)
        elif args.command == "decrypt":
            key_in = args.key or os.environ.get("WTSB_KEY_INPUT") or None
            key = resolve_key_input(key_in, cfg.key_file)
            in_p = Path(args.input) if args.input else (cfg.db_dir / "msgstore.db.crypt15")
            out_p = Path(args.output) if args.output else cfg.raw_db
            try:
                res = decrypt_backup(in_p, out_p, key)
                record_key_event(key, status="ok", source="inline" if key_in else "saved")
                print(f"Decrypted -> {res}")
            except Exception as derr:
                record_key_event(key, status="failed", source="inline" if key_in else "saved")
                if is_wrong_key_error(str(derr)):
                    print(f"[WRONG_KEY] {derr}", flush=True)
                raise
        elif args.command == "merge-db":
            src = Path(args.source) if args.source else cfg.raw_db
            stats = merge_whatsapp_db(
                cfg.master_db,
                src,
                vcf_path=cfg.vcf_path if cfg.vcf_path.exists() else None,
                source_tag=args.copy_name or "phone_backup",
                mark_vanished_as_deleted=not args.no_anti_delete,
                source_device=args.copy_name or "default",
                force_same_phone=bool(args.force_same_phone),
            )
            print("Merge stats:", stats)
        elif args.command == "import-zip":
            zp = Path(args.path)
            my_phone = (args.my_phone or cfg.my_phone_number or "").strip()
            if not my_phone:
                raise ValueError(
                    "Your own phone number is required (--my-phone) so WTSB knows which messages are yours "
                    "and can auto-detect the other person's chat."
                )
            stats = merge_zip_export(
                cfg.master_db,
                zp,
                cfg.media_dir,
                args.chat or None,
                my_name=args.me,
                extras_zip_dir=cfg.zip_imports_dir,
                my_phone=my_phone,
            )
            cfg.last_zip_dir = str(zp.parent)
            cfg.my_phone_number = my_phone
            if args.me and args.me.strip():
                cfg.my_export_names = args.me.strip()
            remember_vault_dir(cfg, cfg.vault_dir)
            save_config(cfg)
            print("ZIP import stats:", stats, flush=True)
            rc_quick = recheck_imports(
                cfg.master_db,
                extras_zip_dir=cfg.zip_imports_dir,
                my_name=args.me,
                my_phone=my_phone,
                include_disk_dups=False,
            )
            if rc_quick["issueCount"] > 0:
                print(
                    f"  [recheck] Found {len(rc_quick['alignmentIssues'])} alignment & "
                    f"{len(rc_quick['duplicateChats'])} split-chat item(s) — review in Recheck Imports!",
                    flush=True,
                )
            if args.rebuild_index:
                _rebuild_index_pipeline(cfg, skip_thumbs=False)
        elif args.command == "import-zip-batch":
            import json as _json

            mf_path = Path(args.manifest)
            if not mf_path.is_file():
                raise FileNotFoundError(f"Batch manifest not found: {mf_path}")
            items = _json.loads(mf_path.read_text(encoding="utf-8"))
            if not isinstance(items, list) or not items:
                raise ValueError("Batch manifest must contain a non-empty list of files.")
            my_phone = (args.my_phone or cfg.my_phone_number or "").strip()
            if not my_phone:
                raise ValueError(
                    "Your own phone number is required (--my-phone) so WTSB knows which messages are yours "
                    "and can auto-detect each chat automatically."
                )
            cfg.my_phone_number = my_phone
            if args.me and args.me.strip():
                cfg.my_export_names = args.me.strip()
            total_items = len(items)
            tot_steps = total_items + (1 if args.rebuild_index else 0)
            totals = {"files": total_items, "added": 0, "skipped_duplicates": 0, "media_extracted": 0, "errors": 0}
            for idx, item in enumerate(items, 1):
                zp = Path(str(item.get("path") or "").strip())
                chat_q = str(item.get("chat") or "").strip() or None
                if not zp.is_file():
                    totals["errors"] += 1
                    print(f"  [warn] Skipping missing file #{idx}: '{zp}'", flush=True)
                    continue
                print(f"[Step {idx}/{tot_steps}] Importing '{zp.name}' -> '{chat_q or 'auto-detect'}' ...", flush=True)
                try:
                    st = merge_zip_export(
                        cfg.master_db,
                        zp,
                        cfg.media_dir,
                        chat_q,
                        my_name=args.me,
                        extras_zip_dir=cfg.zip_imports_dir,
                        my_phone=my_phone,
                    )
                    totals["added"] += int(st.get("added") or 0)
                    totals["skipped_duplicates"] += int(st.get("skipped_duplicates") or 0)
                    totals["media_extracted"] += int(st.get("media_extracted") or 0)
                    print(
                        f"  [OK] {zp.name} -> {st['chat_name']}: +{st['added']} new, {st['skipped_duplicates']} dups, "
                        f"{st['media_extracted']} media ({'merged' if st['matched_existing'] else 'new chat'})",
                        flush=True,
                    )
                    if zp.parent.is_dir() and "_staged" not in zp.parts:
                        cfg.last_zip_dir = str(zp.parent)
                except Exception as exc:
                    totals["errors"] += 1
                    print(f"  [warn] Failed '{zp.name}': {exc}", flush=True)
            remember_vault_dir(cfg, cfg.vault_dir)
            save_config(cfg)
            print("ZIP batch stats:", totals, flush=True)
            rc_quick = recheck_imports(
                cfg.master_db,
                extras_zip_dir=cfg.zip_imports_dir,
                my_name=args.me,
                my_phone=my_phone,
                include_disk_dups=False,
            )
            if rc_quick["issueCount"] > 0:
                print(
                    f"  [recheck] Found {len(rc_quick['alignmentIssues'])} alignment & "
                    f"{len(rc_quick['duplicateChats'])} split-chat item(s) — review in Recheck Imports!",
                    flush=True,
                )
            if args.rebuild_index and (totals["added"] > 0 or totals["errors"] < total_items):
                print(f"[Step {tot_steps}/{tot_steps}] Rebuilding thumbnails & Viewer index once for all files ...", flush=True)
                _rebuild_index_pipeline(cfg, skip_thumbs=False)
        elif args.command == "match-media":
            stats = match_master_media(
                cfg.master_db, cfg.media_dir, report_path=cfg.vault_path / "unmatched_media_report.txt"
            )
            print("Media matcher:", stats)
        elif args.command == "thumbnails":
            stats = build_thumbnail_packs(
                cfg.master_db,
                cfg.vault_path,
                cfg.index_dir,
                workers=args.workers,
                limit=args.limit,
                progress_cb=lambda done, tot: print(f"  thumbnails: {done:,}/{tot:,}", flush=True),
            )
            print("Thumbnails:", stats)
        elif args.command == "export":
            if not args.skip_match:
                match_master_media(
                    cfg.master_db, cfg.media_dir, report_path=cfg.vault_path / "unmatched_media_report.txt"
                )
            if not args.skip_thumbs:
                build_thumbnail_packs(
                    cfg.master_db,
                    cfg.vault_path,
                    cfg.index_dir,
                    workers=cfg.thumb_workers,
                    progress_cb=lambda done, tot: print(f"  thumbnails: {done:,}/{tot:,}", flush=True),
                )
            manifest = export_pwa_index(
                cfg.master_db,
                cfg.index_dir,
                drive_json_path=cfg.drive_json_path if cfg.drive_json_path.exists() else None,
            )
            print("Export manifest stats:", manifest)
        elif args.command == "update":
            target_serial = args.serial or cfg.selected_phone_serial or None
            copy_name = args.copy_name or None
            do_db = not bool(args.skip_db)
            do_contacts = not bool(args.skip_contacts)
            do_media = not bool(args.no_pull_media)
            reuse_db = bool(args.reuse_local_db)
            need_phone = (do_db and not reuse_db) or do_contacts or do_media

            total_steps = (
                (1 if (do_db or do_contacts) else 0)
                + (1 if do_media else 0)
                + (2 if do_db else 0)  # decrypt + merge
                + 1  # rebuild index/thumbs
                + 1  # verify health
            )
            cur_step = 0

            if need_phone:
                ensure_adb_device(serial=target_serial)

            crypt_path = cfg.db_dir / "msgstore.db.crypt15"
            if do_db or do_contacts:
                cur_step += 1
                if do_db and not reuse_db:
                    print(f"[Step {cur_step}/{total_steps}] Pulling encrypted database & contacts from phone ...", flush=True)
                    crypt_path, _vcf = pull_db_and_vcf(
                        cfg.vault_path,
                        serial=target_serial,
                        copy_name=copy_name,
                        pull_vcf=do_contacts,
                    )
                elif do_db and reuse_db:
                    if not crypt_path.is_file():
                        raise FileNotFoundError(
                            f"Cannot reuse local DB — {crypt_path} not found. Untick 'Reuse DB already pulled on PC'."
                        )
                    print(
                        f"[Step {cur_step}/{total_steps}] Reusing msgstore.db.crypt15 already on PC ({crypt_path.stat().st_size / (1024*1024):.1f} MB) ...",
                        flush=True,
                    )
                    if do_contacts:
                        pull_latest_vcf(cfg.vault_path, serial=target_serial, copy_name=copy_name)
                elif do_contacts:
                    print(f"[Step {cur_step}/{total_steps}] Pulling & deduplicating contacts (.vcf) ...", flush=True)
                    pull_latest_vcf(cfg.vault_path, serial=target_serial, copy_name=copy_name)

            if do_media:
                cur_step += 1
                print(f"[Step {cur_step}/{total_steps}] Pulling only new Media/ files (phone-deleted kept safe) ...", flush=True)
                pull_all_media(
                    cfg.vault_path,
                    update_mode=True,
                    serial=target_serial,
                    copy_name=copy_name,
                    archive_conflicts=not args.no_archive_conflicts,
                )

            if do_db:
                cur_step += 1
                print(f"[Step {cur_step}/{total_steps}] Unlocking msgstore.db.crypt15 with 64-digit key ...", flush=True)
                key_in = os.environ.get("WTSB_KEY_INPUT") or None
                key = resolve_key_input(key_in, cfg.key_file)
                try:
                    decrypt_backup(crypt_path, cfg.raw_db, key)
                    record_key_event(key, status="ok", source="inline" if key_in else "saved")
                except Exception as derr:
                    record_key_event(key, status="failed", source="inline" if key_in else "saved")
                    if is_wrong_key_error(str(derr)):
                        print(f"[WRONG_KEY] {derr}", flush=True)
                    raise

                cur_step += 1
                print(f"[Step {cur_step}/{total_steps}] Anti-delete merge into master_vault.sqlite ...", flush=True)
                mstats = merge_whatsapp_db(
                    master_db=cfg.master_db,
                    source_db=cfg.raw_db,
                    vcf_path=cfg.vcf_path if cfg.vcf_path.exists() else None,
                    source_tag=copy_name or "phone_update",
                    mark_vanished_as_deleted=True,
                    source_device=copy_name or "default",
                    force_same_phone=bool(args.force_same_phone),
                )
                print("Anti-delete merge:", mstats, flush=True)

            if copy_name:
                cfg.last_copy_name = str(copy_name)
                remember_vault_dir(cfg, cfg.vault_dir)
                save_config(cfg)

            cur_step += 1
            print(f"[Step {cur_step}/{total_steps}] Refreshing media matches, thumbnails & Viewer index ...", flush=True)
            _rebuild_index_pipeline(cfg, skip_thumbs=bool(args.skip_thumbs))

            cur_step += 1
            print(
                f"[Step {cur_step}/{total_steps}] Checking vault health (PRAGMA quick_check — may take 10–60s on large vaults) ...",
                flush=True,
            )
        elif args.command == "verify-vault":
            rep = run_vault_verification(cfg)
            out_r = write_health_report(
                cfg, action="verify-vault", status="ok" if rep["ok"] else "warnings", precomputed_report=rep
            )
            print("Verify Vault OK:", rep["ok"])
            print("DB:", rep["masterDb"])
            print("PWA Index:", rep["pwaIndex"])
            if rep["warnings"]:
                print("Warnings:", rep["warnings"])
            print("Report saved:", out_r)
            return 0 if rep["ok"] else 1
        elif args.command == "export-chat":
            cfg.chat_exports_dir.mkdir(parents=True, exist_ok=True)
            out_p = export_single_chat_transcript(
                cfg.master_db, args.chat, cfg.chat_exports_dir, fmt=args.format
            )
            cfg.last_export_dir = str(cfg.chat_exports_dir)
            save_config(cfg)
            print(f"Exported chat -> {out_p}")
        elif args.command == "recheck-imports":
            import json as _json

            res = recheck_imports(
                cfg.master_db,
                extras_zip_dir=cfg.zip_imports_dir,
                my_name=cfg.my_export_names,
                my_phone=cfg.my_phone_number or None,
                include_disk_dups=not bool(args.no_disk),
            )
            if args.json:
                print(_json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Recheck Imports: {res['totalImportedChats']} imported chat(s) | "
                    f"alignment issues={len(res['alignmentIssues'])} | "
                    f"duplicate/split chats={len(res['duplicateChats'])} | "
                    f"duplicate disk files={res['duplicateMedia']['duplicateFiles']} "
                    f"({res['duplicateMedia']['wasteBytes'] / (1024 * 1024):.1f} MB)"
                )
                for a in res["alignmentIssues"]:
                    print(f"  [ALIGNMENT] {a['name']} ({a['phoneDisplay']}): senders={[s['name'] for s in a['senders']]}")
                for d in res["duplicateChats"]:
                    top = d["candidates"][0]
                    print(
                        f"  [DUPLICATE] {d['sourceName']} ({d['sourceCount']}) -> "
                        f"{top['name']} ({top['phoneDisplay']}, {top['overlapPct']}% overlap)"
                    )
        elif args.command == "drive":
            if args.action == "config":
                configure_drive_interactive(cfg.drive_remote)
            elif args.action == "media":
                upload_media(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
            elif args.action == "cold":
                upload_cold_backups(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
            elif args.action == "ids":
                fetch_drive_file_ids(cfg.vault_path, cfg.drive_remote, cfg.drive_folder)
                if args.rebuild_index and cfg.master_db.exists():
                    export_pwa_index(cfg.master_db, cfg.index_dir, drive_json_path=cfg.drive_json_path)
            elif args.action == "index":
                upload_pwa_index(cfg.index_dir, cfg.drive_remote, cfg.drive_folder)
            elif args.action == "staged":
                upload_all_staged(cfg.vault_path, cfg.index_dir, cfg.drive_remote, cfg.drive_folder)

        if args.command in ("merge-db", "export", "update", "import-zip", "import-zip-batch"):
            if args.command != "update":
                print("[Verify] Checking vault health (PRAGMA quick_check) ...", flush=True)
            write_health_report(cfg, action=str(args.command), status="ok")
        else:
            log_line(cfg.vault_path, f"[OK] action={args.command} status=ok")
        return 0
    except Exception as exc:
        diag = write_health_report(cfg, action=str(args.command), status="error", error=exc, skip_verify=True)
        print(f"[ERROR] {exc}", file=sys.stderr)
        if diag:
            print(f"[DIAGNOSTICS] Saved crash report -> {diag}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
