"""Comprehensive tests for standalone WhatsApp Vault Builder."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path

from PIL import Image

from vault_builder.exporter import export_pwa_index
from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export
from vault_builder.media_matcher import match_master_media
from vault_builder.thumbnailer import build_thumbnail_packs


def _create_fake_wa_db(db_path: Path, messages: list[dict], revocations: list[tuple] | None = None) -> None:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE jid (_id INTEGER PRIMARY KEY, raw_string TEXT, user TEXT, type INTEGER);
        CREATE TABLE jid_map (lid_row_id INTEGER, jid_row_id INTEGER);
        CREATE TABLE chat (_id INTEGER PRIMARY KEY, jid_row_id INTEGER, hidden INTEGER, archived INTEGER, subject TEXT, sort_timestamp INTEGER);
        CREATE TABLE message (
            _id INTEGER PRIMARY KEY,
            chat_row_id INTEGER,
            from_me INTEGER,
            key_id TEXT,
            sender_jid_row_id INTEGER,
            timestamp INTEGER,
            message_type INTEGER,
            text_data TEXT,
            starred INTEGER DEFAULT 0
        );
        CREATE TABLE message_media (
            message_row_id INTEGER,
            file_path TEXT,
            file_size INTEGER,
            mime_type TEXT,
            media_duration INTEGER,
            width INTEGER,
            height INTEGER,
            file_hash TEXT,
            media_caption TEXT,
            raw_transcription_text TEXT,
            media_name TEXT
        );
        CREATE TABLE message_revoked (message_row_id INTEGER, admin_jid_row_id INTEGER, revoke_timestamp INTEGER);
        """
    )
    con.execute("INSERT INTO jid VALUES (1, '919876543210@s.whatsapp.net', '919876543210', 0)")
    con.execute("INSERT INTO chat VALUES (1, 1, 0, 0, NULL, 1700000005000)")

    for m in messages:
        con.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                m["id"],
                1,
                m.get("from_me", 0),
                m["key_id"],
                1,
                m["ts"],
                m.get("type", 0),
                m.get("text"),
                m.get("starred", 0),
            ),
        )
        if m.get("media"):
            mm = m["media"]
            con.execute(
                "INSERT INTO message_media VALUES (?, ?, ?, ?, 0, 100, 100, ?, NULL, NULL, ?)",
                (m["id"], mm.get("path"), mm.get("size", 0), mm.get("mime"), mm.get("hash"), mm.get("name")),
            )

    for rev in revocations or []:
        con.execute("INSERT INTO message_revoked VALUES (?, ?, ?)", rev)

    con.commit()
    con.close()


def test_master_vault_anti_delete_and_vanished_preservation(tmp_path: Path) -> None:
    master = tmp_path / "master_vault.sqlite"
    db1 = tmp_path / "backup_month1.db"
    db2 = tmp_path / "backup_month2.db"

    # Month 1: 2 normal messages exist
    _create_fake_wa_db(
        db1,
        [
            {"id": 10, "key_id": "KEY_KEEP_REVOKED", "ts": 1700000001000, "text": "Secret msg 1"},
            {"id": 11, "key_id": "KEY_VANISH", "ts": 1700000002000, "text": "Cleared from chat later"},
        ],
    )
    res1 = merge_whatsapp_db(master, db1, mark_vanished_as_deleted=True)
    assert res1["inserted_messages"] == 2

    # Month 2: WhatsApp renumbers _id! KEY_KEEP_REVOKED is revoked (type 15, text NULL), KEY_VANISH disappeared completely, plus 1 new msg
    _create_fake_wa_db(
        db2,
        [
            {"id": 500, "key_id": "KEY_KEEP_REVOKED", "ts": 1700000001000, "type": 15, "text": None},
            {"id": 501, "key_id": "KEY_NEW", "ts": 1700000003000, "text": "Fresh msg"},
        ],
        revocations=[(500, 1, 1700000002500)],
    )
    res2 = merge_whatsapp_db(master, db2, mark_vanished_as_deleted=True)
    assert res2["inserted_messages"] == 1
    assert res2["preserved_revokes"] >= 1
    assert res2["vanished_preserved"] == 1

    con = sqlite3.connect(str(master))
    con.row_factory = sqlite3.Row
    rows = {r["key_id"]: r for r in con.execute("SELECT * FROM messages").fetchall()}
    con.close()

    # Original text MUST survive on both revoked & vanished messages
    assert rows["KEY_KEEP_REVOKED"]["text_data"] == "Secret msg 1"
    assert rows["KEY_KEEP_REVOKED"]["deleted_in_live_wa"] == 1
    assert rows["KEY_VANISH"]["text_data"] == "Cleared from chat later"
    assert rows["KEY_VANISH"]["deleted_in_live_wa"] == 1
    assert rows["KEY_NEW"]["deleted_in_live_wa"] == 0


def test_indian_unicode_zip_import_and_fuzzy_dedup(tmp_path: Path) -> None:
    master = tmp_path / "master_vault.sqlite"
    db1 = tmp_path / "wa.db"
    # Existing message at 2026-12-17 16:35 IST = 11:05 UTC
    # 2026-12-17T16:35:00+05:30 epoch ms:
    import datetime

    tz_ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    ts_ms = int(datetime.datetime(2026, 12, 17, 16, 35, 10, tzinfo=tz_ist).timestamp() * 1000)

    _create_fake_wa_db(
        db1,
        [{"id": 1, "from_me": 1, "key_id": "K1", "ts": ts_ms, "text": "Already in DB"}],
    )
    merge_whatsapp_db(master, db1)

    chat_txt = (
        "\u200e17/12/2026, 4:35\u202fpm - Divyanshu: Already in DB\n"
        "17/12/2026, 4:36\u202fpm - Ananya: Line one of old deleted msg\n"
        "Line two stays together <This message was edited>\n"
        "17/12/2026, 4:37\u202fpm - Ananya: \u200eIMG-20261217-WA0001.jpg (file attached)\n"
    )
    zpath = tmp_path / "WhatsApp Chat with Ananya.zip"
    media_dir = tmp_path / "Media"
    media_dir.mkdir()
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("_chat.txt", chat_txt)
        zf.writestr("IMG-20261217-WA0001.jpg", b"fake-jpeg-bytes")

    stats = merge_zip_export(
        master,
        zpath,
        media_dir,
        chat_name_or_jid="919876543210@s.whatsapp.net",
        my_name="Divyanshu",
    )
    assert stats["skipped_duplicates"] == 1
    assert stats["added"] == 2
    assert list((media_dir / "Recovered_Imports").rglob("IMG-20261217-WA0001.jpg"))

    con = sqlite3.connect(str(master))
    texts = [r[0] for r in con.execute("SELECT text_data FROM messages WHERE is_imported=1 ORDER BY ts").fetchall()]
    con.close()
    assert any("Line two stays together" in (t or "") and "<This message was edited>" not in (t or "") for t in texts)


def test_3tier_media_matcher_thumbnailer_and_exporter(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    media = vault / "Media"
    img_dir = media / "WhatsApp Images"
    sent_dir = img_dir / "Sent"
    doc_dir = media / "WhatsApp Documents"
    sent_dir.mkdir(parents=True)
    doc_dir.mkdir(parents=True)

    # Create valid image for Tier 1 + thumbnailer
    p1 = img_dir / "IMG-1.jpg"
    Image.new("RGB", (320, 240), (220, 80, 40)).save(p1, format="JPEG")

    # Tier 1b: stored in Sent/ even though DB didn't list Sent/
    p2 = sent_dir / "IMG-SENT.jpg"
    Image.new("RGB", (200, 200), (40, 180, 90)).save(p2, format="JPEG")

    # Tier 3: moved & renamed, matched by SHA-256
    p3_bytes = b"unique-document-payload-2026"
    import hashlib

    p3_sha = hashlib.sha256(p3_bytes).hexdigest()
    (doc_dir / "renamed_final.pdf").write_bytes(p3_bytes)

    db = tmp_path / "src.db"
    _create_fake_wa_db(
        db,
        [
            {
                "id": 1,
                "key_id": "M1",
                "ts": 1700000001000,
                "type": 1,
                "media": {"path": "Media/WhatsApp Images/IMG-1.jpg", "size": p1.stat().st_size, "mime": "image/jpeg"},
            },
            {
                "id": 2,
                "from_me": 1,
                "key_id": "M2",
                "ts": 1700000002000,
                "type": 1,
                "media": {"path": "WhatsApp Images/IMG-SENT.jpg", "size": p2.stat().st_size, "mime": "image/jpeg"},
            },
            {
                "id": 3,
                "key_id": "M3",
                "ts": 1700000003000,
                "type": 9,
                "starred": 1,
                "text": "Important starred PDF note",
                "media": {"path": "WhatsApp Documents/old_name.pdf", "size": len(p3_bytes), "mime": "application/pdf", "hash": p3_sha},
            },
        ],
    )

    master = vault / "master_vault.sqlite"
    merge_whatsapp_db(master, db)

    report = vault / "unmatched_media_report.txt"
    mstats = match_master_media(master, media, report_path=report, update_db=True)
    assert mstats["tier1_path"] == 1
    assert mstats["tier1_sent_flip"] == 1
    assert mstats["tier3_sha256"] == 1
    assert mstats["unmatched"] == 0
    assert report.exists()

    index_dir = vault / "pwa_index"
    tstats = build_thumbnail_packs(master, vault, index_dir, workers=2)
    assert tstats["generated_new"] == 2
    assert (index_dir / "thumbs" / "t_0000.json").exists()

    # Fake drive map & verify small-chat bundling works (3 msgs <= 500 -> small_chats/sc_0000.json)
    drive_json = vault / "drive_files_raw.json"
    drive_json.write_text(
        json.dumps([{"Path": "WhatsApp Images/IMG-1.jpg", "ID": "DRIVE_ID_1", "Size": 123, "MimeType": "image/jpeg"}]),
        encoding="utf-8",
    )
    manifest = export_pwa_index(master, index_dir, drive_json_path=drive_json)
    assert manifest["totalMessages"] == 3
    assert len(manifest["smallChatBundles"]) == 1
    assert len(manifest["mediaBundles"]) == 1
    assert len(manifest["thumbPacks"]) == 1
    assert manifest["thumbIndexFile"] == "thumbs/thumb_index.json"
    tidx = json.loads((index_dir / manifest["thumbIndexFile"]).read_text(encoding="utf-8"))
    assert tidx["Media/WhatsApp Images/IMG-1.jpg"] == 0
    chats_list = json.loads((index_dir / manifest["chatsFile"]).read_text(encoding="utf-8"))
    assert chats_list[0]["mediaCounts"]["media"] == 2
    assert chats_list[0]["mediaCounts"]["files"] == 1
    assert chats_list[0]["mediaCounts"]["starred"] == 1
    assert len(chats_list[0]["mediaShards"]) == 1
    mb_data = json.loads((index_dir / manifest["mediaBundles"][0]).read_text(encoding="utf-8"))
    first_media_list = next(iter(mb_data.values()))
    starred_items = [x for x in first_media_list if "starred" in x["cats"]]
    assert len(starred_items) == 1
    assert starred_items[0]["txt"] == "Important starred PDF note"
    search_items = json.loads((index_dir / manifest["searchShards"][0]["file"]).read_text(encoding="utf-8"))
    assert any(s.get("st") == 1 for s in search_items)
    sc_data = json.loads((index_dir / manifest["smallChatBundles"][0]).read_text(encoding="utf-8"))
    assert len(sc_data) == 1
    first_chat_msgs = next(iter(sc_data.values()))
    assert first_chat_msgs[0]["m"]["driveId"] == "DRIVE_ID_1"


def test_adb_size_aware_truncated_recovery_and_sanitize(tmp_path: Path, monkeypatch) -> None:
    from vault_builder import adb_sync

    assert adb_sync.sanitize_rel_path("Sent/DOC-20261215-WA0017.") == "Sent/DOC-20261215-WA0017"
    assert adb_sync.sanitize_rel_path("bad:name?.mp4") == "bad_name_.mp4"

    local_dir = tmp_path / "WhatsApp Video"
    local_dir.mkdir(parents=True)
    # 1. Exact size already exists -> must NOT re-pull
    good = local_dir / "good.mp4"
    good.write_bytes(b"1234567890")
    # 2. Truncated partial file -> must re-pull
    trunc = local_dir / "trunc.mp4"
    trunc.write_bytes(b"123")

    monkeypatch.setattr(
        adb_sync,
        "list_phone_files_in_dir",
        lambda _dir: {"good.mp4": 10, "trunc.mp4": 12, "new.mp4": 8},
    )

    pulled_calls: list[str] = []

    class FakeRes:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, **_kwargs):
        src_arg = cmd[3]
        dest_arg = Path(cmd[4])
        pulled_calls.append(src_arg)
        dest_arg.parent.mkdir(parents=True, exist_ok=True)
        payload = b"123456789012" if src_arg.endswith("trunc.mp4") else b"12345678"
        dest_arg.write_bytes(payload)
        return FakeRes()

    monkeypatch.setattr(adb_sync.subprocess, "run", fake_run)
    issues: list[dict[str, str]] = []
    ok_cnt, fail_cnt = adb_sync.pull_missing_individual("/sdcard/Vid", local_dir, issues, workers=2)
    assert ok_cnt == 2
    assert fail_cnt == 0
    assert not any(c.endswith("good.mp4") for c in pulled_calls)
    assert trunc.read_bytes() == b"123456789012"
    assert (local_dir / "new.mp4").read_bytes() == b"12345678"


def test_check_leaks_and_keyring_decryptor(tmp_path: Path, monkeypatch) -> None:
    from vault_builder.check_leaks import scan_repo_for_leaks
    from vault_builder.decryptor import load_key_from_keyring, save_key_to_keyring

    clean_repo = tmp_path / "repo"
    (clean_repo / "personal_data").mkdir(parents=True)
    (clean_repo / "personal_data" / "secret.db").write_text("hidden", encoding="utf-8")
    (clean_repo / "src").mkdir()
    (clean_repo / "src" / "main.py").write_text("print('clean')", encoding="utf-8")
    assert scan_repo_for_leaks(clean_repo) == []

    # Leakage outside personal_data/ must be flagged
    (clean_repo / "src" / "accidental.sqlite").write_text("oops", encoding="utf-8")
    leaks = scan_repo_for_leaks(clean_repo)
    assert len(leaks) == 1

    store: dict[tuple[str, str], str] = {}

    class FakeKeyring:
        def set_password(self, svc, acc, val):
            store[(svc, acc)] = val

        def get_password(self, svc, acc):
            return store.get((svc, acc))

    import sys

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring())
    sample_hex = "a" * 64
    assert save_key_to_keyring(sample_hex) is True
    assert load_key_from_keyring() == sample_hex


def test_extra_newer_media_files_do_not_conflict_with_older_db(tmp_path: Path) -> None:
    """Files copied from today (Dec 18) must safely coexist with yesterday's DB (Dec 17)."""
    vault = tmp_path / "vault"
    media = vault / "Media"
    vid_dir = media / "WhatsApp Video"
    vid_dir.mkdir(parents=True)

    # DB knows only VID-OLD.mp4; VID-TODAY.mp4 sits on disk from a later copy
    (vid_dir / "VID-OLD.mp4").write_bytes(b"old-video-data")
    (vid_dir / "VID-TODAY.mp4").write_bytes(b"brand-new-dec18-video")

    db = tmp_path / "older.db"
    _create_fake_wa_db(
        db,
        [
            {
                "id": 1,
                "key_id": "K_OLD_VID",
                "ts": 1700000001000,
                "type": 3,
                "media": {"path": "Media/WhatsApp Video/VID-OLD.mp4", "size": 14, "mime": "video/mp4"},
            }
        ],
    )
    master = vault / "master_vault.sqlite"
    merge_whatsapp_db(master, db)

    mstats = match_master_media(master, media, report_path=vault / "unmatched.txt", update_db=True)
    assert mstats["tier1_path"] == 1
    assert mstats["unmatched"] == 0
    assert mstats["disk_files"] == 2
    manifest = export_pwa_index(master, vault / "pwa_index")
    assert manifest["totalMessages"] == 1


def test_diagnostics_snapshot_and_single_chat_transcript_export(tmp_path: Path) -> None:
    from vault_builder.chat_transcript import export_single_chat_transcript
    from vault_builder.config import VaultConfig
    from vault_builder.diagnostics import run_vault_verification, write_health_report

    vault = tmp_path / "v"
    cfg = VaultConfig(vault_dir=str(vault))
    db1 = tmp_path / "wa1.db"
    db2 = tmp_path / "wa2.db"
    _create_fake_wa_db(db1, [{"id": 1, "key_id": "K1", "ts": 1700000001000, "text": "Hello offline world"}])
    _create_fake_wa_db(
        db2,
        [
            {"id": 1, "key_id": "K1", "ts": 1700000001000, "text": "Hello offline world"},
            {"id": 2, "key_id": "K2", "ts": 1700000002000, "type": 15, "text": "Later revoked"},
        ],
    )
    merge_whatsapp_db(cfg.master_db, db1)
    assert not (vault / "Cold_Backup" / "master_vault.pre_merge.sqlite").exists()
    # Second merge must create Cold_Backup/pre_merge safety snapshot automatically after quick_check
    merge_whatsapp_db(cfg.master_db, db2)
    assert (vault / "Cold_Backup" / "master_vault.pre_merge.sqlite").is_file()

    manifest = export_pwa_index(cfg.master_db, cfg.index_dir)
    assert manifest.get("statsFile") == "stats_summary.json"
    assert (cfg.index_dir / "stats_summary.json").is_file()
    rep = run_vault_verification(cfg)
    assert rep["ok"] is True
    assert rep["masterDb"]["messages"] == 2
    assert "mediaAndThumbsBreakdown" in rep

    # Write error crash report & confirm atomic creation
    rpath = write_health_report(cfg, action="test_crash", status="error", error=RuntimeError("simulated fault"))
    assert rpath is not None and rpath.is_file()
    loaded = json.loads(rpath.read_text(encoding="utf-8"))
    assert loaded["ok"] is False
    assert loaded["lastRun"]["errorMessage"] == "simulated fault"

    # Standalone HTML & TXT transcript exports
    html_p = export_single_chat_transcript(cfg.master_db, "919876543210", vault / "Chat_Exports", fmt="html")
    txt_p = export_single_chat_transcript(cfg.master_db, "919876543210", vault / "Chat_Exports", fmt="txt")
    assert html_p.is_file() and "Hello offline world" in html_p.read_text(encoding="utf-8")
    assert txt_p.is_file() and "Later revoked" in txt_p.read_text(encoding="utf-8")


def test_web_ui_security_gates_and_job_runner(tmp_path: Path) -> None:
    import http.client
    import threading
    import time

    from vault_builder.config import VaultConfig
    from vault_builder.web_ui import build_cli_command, create_app_server

    cfg = VaultConfig(vault_dir=str(tmp_path))

    # 1. Cloud Drive action MUST be blocked without explicit confirmCloud=True
    try:
        build_cli_command("drive", {"subaction": "media"}, cfg)
        raise AssertionError("Expected Cloud Drive gate rejection")
    except ValueError as exc:
        assert "locked" in str(exc).lower()

    lbl, args, env = build_cli_command("drive", {"subaction": "ids", "confirmCloud": True, "rebuildIndex": True}, cfg)
    assert args == ["drive", "ids", "--rebuild-index"]
    assert "IDs" in lbl
    assert env == {}

    # 2. Inline 64-hex key goes ONLY into env WTSB_KEY_INPUT, never into CLI args
    fake_hex = "ab" * 32
    _lbl, d_args, d_env = build_cli_command("decrypt", {"key": fake_hex}, cfg)
    assert d_args == ["decrypt"]
    assert fake_hex not in " ".join(d_args)
    assert d_env["WTSB_KEY_INPUT"] == fake_hex

    # 3. Live localhost server checks (CSRF, Host, static HTML token injection, doctor subprocess)
    server, csrf, _jobs = create_app_server(port=0, bind_host="127.0.0.1")
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/")
        resp = conn.getresponse()
        html_body = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "__WTSB_CSRF_TOKEN__" not in html_body
        assert csrf in html_body

        # DNS rebinding guard: bad Host rejected
        conn.request("GET", "/api/status", headers={"Host": "evil.example.com"})
        assert conn.getresponse().status == 403
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        # Missing CSRF rejected
        conn.request("POST", "/api/jobs/run", body=json.dumps({"action": "doctor"}), headers={"Content-Type": "application/json"})
        assert conn.getresponse().status == 403
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/status")
        st_resp = conn.getresponse()
        status_data = json.loads(st_resp.read().decode("utf-8"))
        assert st_resp.status == 200
        assert "keyStatus" in status_data
        assert fake_hex not in json.dumps(status_data)

        # Valid CSRF triggers doctor subprocess and completes OK
        conn.request(
            "POST",
            "/api/jobs/run",
            body=json.dumps({"action": "doctor", "options": {}}),
            headers={"Content-Type": "application/json", "X-WTSB-Token": csrf},
        )
        run_resp = conn.getresponse()
        assert run_resp.status == 202
        _ = run_resp.read()

        final = None
        for _ in range(40):
            conn.request("GET", "/api/jobs/current?since=0")
            jr = conn.getresponse()
            final = json.loads(jr.read().decode("utf-8"))
            if final["status"] != "running":
                break
            time.sleep(0.15)
        assert final is not None
        assert final["status"] == "succeeded", final
        assert any("python" in ln.lower() for ln in final["lines"])
        assert final.get("lastReportFile"), "Expected auto-saved background run report"
        assert final.get("entries") and final["entries"][0].get("ts")
        conn.close()
    finally:
        server.shutdown()
        server.server_close()


def test_progress_tracker_and_background_reports(tmp_path: Path) -> None:
    from vault_builder.config import VaultConfig
    from vault_builder.reports import list_run_reports, read_run_report, write_run_report
    from vault_builder.web_ui import _ProgressTracker

    pt = _ProgressTracker("Export", start_mono=10.0)
    pt.ingest("[Step 1/3] Running 3-tier media matcher", 10.5)
    pt.ingest("[Step 2/3] Generating thumbnails", 12.0)
    pt.ingest("  thumbnails: 500/2,000", 14.0)
    p = pt.to_progress_dict()
    assert p["pct"] == 25.0
    assert p["current"] == 500 and p["total"] == 2000
    assert p["unit"] == "thumbs"
    assert p["rateLabel"] and "thumbs/s" in p["rateLabel"]
    assert p["etaLabel"] is not None
    assert len(p["stages"]) == 2
    assert p["stages"][0]["durationSec"] == 1.5

    pt.ingest("Transferred: 12.3 GiB / 53.4 GiB, 42%, 4.50 MiB/s, ETA 2h15m", 16.0)
    pt.ingest("  [warn] Skipped stub file", 16.2)
    pt.ingest("[ERROR] Simulated codec error", 16.5)
    pt.finalize("failed", 17.0)
    pf = pt.to_progress_dict()
    assert pf["pct"] == 42.0
    assert pf["rateLabel"] == "4.50 MiB/s"
    assert pf["etaLabel"] == "2h15m"
    tel = pt.to_telemetry_dict(total_lines=6)
    assert tel["warningCount"] == 1
    assert tel["errorCount"] == 1

    # Background run report persistence + path traversal block
    cfg = VaultConfig(vault_dir=str(tmp_path))
    rp = write_run_report(
        cfg,
        {
            "jobId": 7,
            "action": "test-job",
            "label": "Test Job",
            "status": "succeeded",
            "exitCode": 0,
            "progress": pf,
            "telemetry": tel,
        },
    )
    assert rp.is_file()
    items = list_run_reports(cfg)
    assert len(items) == 1 and items[0]["reportFile"] == rp.name
    _loaded_p, loaded = read_run_report(cfg, rp.name)
    assert loaded["schemaVersion"] == "wtsb-run-report/1.0"
    _latest_p, latest = read_run_report(cfg, "latest")
    assert latest["jobId"] == 7
    try:
        read_run_report(cfg, "../secret.json")
        raise AssertionError("Expected path traversal rejection")
    except ValueError:
        pass


def test_preflight_checks_and_multi_phone_serial(tmp_path: Path) -> None:
    from vault_builder.adb_sync import _adb_cmd
    from vault_builder.config import VaultConfig
    from vault_builder.web_ui import _build_preflight_checks, build_cli_command

    assert _adb_cmd("ABC123", "devices") == ["adb", "-s", "ABC123", "devices"]
    assert _adb_cmd(None, "devices") == ["adb", "devices"]

    cfg = VaultConfig(vault_dir=str(tmp_path), selected_phone_serial="SER_01", phone_profiles={"SER_01": "Main"})
    pf = _build_preflight_checks(
        cfg,
        adb_info={"adbInstalled": True, "ready": [{"serial": "SER_01", "model": "Test"}], "unauthorized": [], "offline": [], "message": "ok"},
    )
    assert pf["checks"]["pullDb"]["level"] == "ok"
    assert pf["checks"]["decrypt"]["level"] == "block"
    assert pf["checks"]["mergeDb"]["level"] == "block"
    assert pf["checks"]["matchMedia"]["level"] == "block"

    _lbl, args, _env = build_cli_command("pull-media", {"update": True}, cfg)
    assert "--serial" in args and "SER_01" in args

    try:
        build_cli_command("pull-db", {"serial": "bad;rm -rf"}, cfg)
        raise AssertionError("Expected invalid serial rejection")
    except ValueError:
        pass


def test_vcf_dedup_key_history_conflict_archive_and_edit_revisions(tmp_path: Path, monkeypatch) -> None:
    from vault_builder import key_history
    from vault_builder.adb_sync import append_cloud_pending_ledger, archive_conflict_file, write_sync_record
    from vault_builder.contacts_vcf import merge_vcf_files
    from vault_builder.exporter import export_pwa_index
    from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export, preview_merge_diff, preview_zip_import

    # 1. VCF deduplication by last 10 digits
    v_old = tmp_path / "old.vcf"
    v_new = tmp_path / "new.vcf"
    v_out = tmp_path / "merged.vcf"
    v_old.write_text("BEGIN:VCARD\nFN:Alex\nTEL:+91 98765 43210\nEND:VCARD\n", encoding="utf-8")
    v_new.write_text(
        "BEGIN:VCARD\nFN:Alex Kumar\nTEL:9876543210\nEMAIL:alex@example.com\nEND:VCARD\n"
        "BEGIN:VCARD\nFN:Sam\nTEL:9111122222\nEND:VCARD\n",
        encoding="utf-8",
    )
    vs = merge_vcf_files(v_old, v_new, v_out)
    assert vs["added"] == 1 and vs["updated"] == 1 and vs["total"] == 2
    assert "Alex Kumar" in v_out.read_text(encoding="utf-8")

    # 2. Key history stores ONLY SHA-256 fingerprint (never raw key!)
    monkeypatch.setattr(key_history, "HISTORY_PATH", tmp_path / "key_history.json")
    k1 = "11" * 32
    k2 = "22" * 32
    key_history.record_key_event(k1, status="active", label="First", source="key_file")
    key_history.record_key_event(k2, status="active", label="Second", source="keyring_dpapi")
    raw_hist = (tmp_path / "key_history.json").read_text(encoding="utf-8")
    assert k1 not in raw_hist and k2 not in raw_hist
    hist = key_history.load_key_history()
    assert hist[0]["status"] == "active" and hist[1]["status"] == "old"
    assert key_history.is_wrong_key_error("MAC check failed while decrypting") is True

    # 3. Conflict archive moves old file instead of deleting + sync record + cloud ledger
    vault = tmp_path / "vault"
    old_media = vault / "Media" / "WhatsApp Images" / "IMG-1.jpg"
    old_media.parent.mkdir(parents=True)
    old_media.write_bytes(b"OLD_CONTENT_BYTES")
    arch = archive_conflict_file(vault, "copy_a", "WhatsApp Images/IMG-1.jpg", old_media)
    assert arch is not None and arch.is_file() and arch.read_bytes() == b"OLD_CONTENT_BYTES"
    assert not old_media.exists()
    rp = write_sync_record(vault, "copy_a", {"added_new": [{"relPath": "Media/a.jpg", "size": 10}], "identical_skipped": 5})
    assert rp.is_file()
    lp = append_cloud_pending_ledger(vault, [{"relPath": "Media/a.jpg", "size": 10, "copyName": "copy_a"}])
    assert json.loads(lp.read_text(encoding="utf-8"))["pendingCount"] == 1

    # 4. Edit revisions (newer text shown, old saved!) + older-backup vanished guard + smart phone-number zip match
    master = vault / "master_vault.sqlite"
    db1 = tmp_path / "b1.db"
    db2 = tmp_path / "b2.db"
    db_old = tmp_path / "b_old.db"
    _create_fake_wa_db(db1, [
        {"id": 1, "key_id": "K_EDIT", "ts": 1700000001000, "text": "Old draft"},
        {"id": 2, "key_id": "K_VAN", "ts": 1700000002000, "text": "Will vanish"},
    ])
    _create_fake_wa_db(db2, [
        {"id": 1, "key_id": "K_EDIT", "ts": 1700000001000, "text": "Newer edited text"},
        {"id": 3, "key_id": "K_FRESH", "ts": 1700000005000, "text": "Brand new"},
    ])
    _create_fake_wa_db(db_old, [
        {"id": 1, "key_id": "K_EDIT", "ts": 1600000000000, "text": "Ancient"},
    ])
    merge_whatsapp_db(master, db1)

    # Older backup must trigger warning & skip vanished marking!
    p_old = preview_merge_diff(master, db_old)
    assert p_old["samePhoneWarning"] is True
    r_old = merge_whatsapp_db(master, db_old, mark_vanished_as_deleted=True)
    assert r_old["vanished_skipped_guard"] is True and r_old["vanished_preserved"] == 0

    # Newer same-phone backup updates edited text -> saves "Old draft" in message_revisions -> marks K_VAN as vanished!
    p_new = preview_merge_diff(master, db2)
    assert p_new["newMessages"] == 1 and p_new["editedMessages"] == 1 and p_new["vanishedMessages"] == 1
    r_new = merge_whatsapp_db(master, db2, mark_vanished_as_deleted=True)
    assert r_new["edited_updated"] == 1 and r_new["revisions_saved"] == 1 and r_new["vanished_preserved"] == 1

    # Smart phone-number .zip match merges into existing 919876543210@s.whatsapp.net and keeps original.zip in _extras/zip_imports/
    zpath = tmp_path / "chat.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("_chat.txt", "17/12/2026, 4:35\u202fpm - Alex: From zip export\n")
    zp = preview_zip_import(master, zpath, "+91 98765 43210")
    assert zp["matchedExisting"] is True and zp["matchedJid"] == "919876543210@s.whatsapp.net"
    zs = merge_zip_export(master, zpath, vault / "Media", "+91 98765 43210", extras_zip_dir=vault / "_extras" / "zip_imports")
    assert zs["matched_existing"] is True and zs["added"] == 1
    assert any((vault / "_extras" / "zip_imports").rglob("original.zip"))

    # Exporter emits revs, delKind, and importedCount
    export_pwa_index(master, vault / "pwa_index")
    clist = json.loads((vault / "pwa_index" / "chats_list.json").read_text(encoding="utf-8"))
    assert clist[0]["importedCount"] == 1
    sref = clist[0]["shards"][0]
    if sref.get("bundleKey"):
        msgs = json.loads((vault / "pwa_index" / sref["file"]).read_text(encoding="utf-8"))[sref["bundleKey"]]
    else:
        msgs = json.loads((vault / "pwa_index" / sref["file"]).read_text(encoding="utf-8"))
    by_txt = {m.get("txt"): m for m in msgs}
    assert "Newer edited text" in by_txt and by_txt["Newer edited text"]["revs"][0]["txt"] == "Old draft"
    assert by_txt["Will vanish"]["del"] is True and by_txt["Will vanish"]["delKind"] == "vanished"


def test_fluid_update_freeze_fix_loose_files_and_phone_probe(tmp_path: Path, monkeypatch) -> None:
    from vault_builder import adb_sync, diagnostics, vault
    from vault_builder.config import VaultConfig
    from vault_builder.web_ui import build_cli_command

    # 1. probe_phone_backup_status parses DB freshness & VCF cleanly
    pc_db_dir = tmp_path / "Databases"
    pc_db_dir.mkdir(parents=True)
    pc_crypt = pc_db_dir / "msgstore.db.crypt15"
    pc_crypt.write_bytes(b"1234567890")
    pc_mtime = int(pc_crypt.stat().st_mtime)

    class FakeProc:
        def __init__(self, stdout: str, returncode: int = 0) -> None:
            self.stdout = stdout
            self.stderr = ""
            self.returncode = returncode

    monkeypatch.setattr(
        adb_sync.subprocess,
        "run",
        lambda *_a, **_kw: FakeProc(f"DB|{pc_mtime}|10\nVCF|/sdcard/Download/contacts.vcf\n"),
    )
    st_same = adb_sync.probe_phone_backup_status(serial="SER1", vault_dir=tmp_path)
    assert st_same["crypt15Exists"] is True
    assert st_same["freshness"] == "same"
    assert st_same["vcfFound"] is True and st_same["vcfName"] == "contacts.vcf"

    monkeypatch.setattr(
        adb_sync.subprocess,
        "run",
        lambda *_a, **_kw: FakeProc(f"DB|{pc_mtime + 3600}|99\nVCF|MISSING\n"),
    )
    st_new = adb_sync.probe_phone_backup_status(serial="SER1", vault_dir=tmp_path)
    assert st_new["freshness"] == "newer" and st_new["vcfFound"] is False

    # 2. scan_phone_media_diff handles loose root files + progress_cb without crashing
    (tmp_path / "Media").mkdir()
    (tmp_path / "Media" / "IMG-ROOT.jpg").write_bytes(b"abc")
    seen_steps: list[tuple[int, int, str]] = []
    monkeypatch.setattr(adb_sync, "ensure_adb_device", lambda serial=None: "SER1")
    monkeypatch.setattr(adb_sync, "list_phone_media_dirs_and_files", lambda serial=None: (["WhatsApp Images"], ["IMG-ROOT.jpg", "IMG-NEW.jpg"]))
    monkeypatch.setattr(adb_sync, "list_phone_root_file_sizes", lambda serial=None: {"IMG-ROOT.jpg": 3, "IMG-NEW.jpg": 5})
    monkeypatch.setattr(adb_sync, "list_phone_files_in_dir", lambda _d, serial=None: {})
    diff = adb_sync.scan_phone_media_diff(tmp_path, serial="SER1", progress_cb=lambda i, t, n: seen_steps.append((i, t, n)))
    assert diff["identicalCount"] == 1
    assert diff["newCount"] == 1 and diff["newBytes"] == 5
    assert len(seen_steps) == 2

    # 3. pull-db CLI must NOT run full run_vault_verification() (prevents post-command freeze!)
    cfg = VaultConfig(vault_dir=str(tmp_path), key_file=str(tmp_path / "key_64digit.txt"))
    (tmp_path / "key_64digit.txt").write_text("a" * 64, encoding="utf-8")
    monkeypatch.setattr(vault, "load_config", lambda: cfg)
    monkeypatch.setattr(vault, "save_config", lambda _c: None)
    monkeypatch.setattr(vault, "ensure_adb_device", lambda serial=None: "SER1")
    monkeypatch.setattr(vault, "pull_db_and_vcf", lambda *_a, **_kw: (pc_crypt, None))
    called_verify = {"count": 0}
    monkeypatch.setattr(diagnostics, "run_vault_verification", lambda _c: called_verify.__setitem__("count", called_verify["count"] + 1))
    rc = vault.main(["pull-db", "--copy-name", "test_fast"])
    assert rc == 0
    assert called_verify["count"] == 0

    # 4. write_health_report(skip_verify=True) writes instantly without calling quick_check
    rep_p = diagnostics.write_health_report(cfg, action="fast_err", status="error", error=RuntimeError("boom"), skip_verify=True)
    assert rep_p is not None and rep_p.is_file()
    assert json.loads(rep_p.read_text(encoding="utf-8"))["verifySkipped"] is True
    assert called_verify["count"] == 0

    # 5. build_cli_command supports new automatic update flags & preview-media
    _lbl, u_args, _env = build_cli_command(
        "update",
        {"skipDb": True, "skipContacts": True, "reuseLocalDb": False, "noPullMedia": False, "copyName": "c1"},
        cfg,
    )
    assert "--skip-db" in u_args and "--skip-contacts" in u_args and "--copy-name" in u_args
    _lbl2, u_args2, _env2 = build_cli_command("update", {"reuseLocalDb": True, "skipThumbs": True}, cfg)
    assert "--reuse-local-db" in u_args2 and "--skip-thumbs" in u_args2
    try:
        build_cli_command("update", {"skipDb": True, "skipContacts": True, "noPullMedia": True}, cfg)
        raise AssertionError("Expected error when all update checkboxes are unticked")
    except ValueError:
        pass
    _plbl, p_args, _penv = build_cli_command("preview-media", {}, cfg)
    assert p_args == ["preview-media"]


def test_universal_nested_zip_txt_my_phone_and_update_coexistence(tmp_path: Path) -> None:
    import io
    from vault_builder.config import VaultConfig
    from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export, preview_zip_import
    from vault_builder.media_matcher import match_master_media
    from vault_builder.web_ui import build_cli_command

    vault = tmp_path / "vault"
    media_dir = vault / "Media"
    (media_dir / "WhatsApp Images").mkdir(parents=True)
    # Unrelated file with SAME name inside Media/ must NOT overwrite _extras/zip_imports/!
    (media_dir / "WhatsApp Images" / "IMG-SHARED.jpg").write_bytes(b"unrelated-phone-photo")

    master = vault / "master_vault.sqlite"
    extras_zip = vault / "_extras" / "zip_imports"

    # 1. Nested .zip inside folder inside .zip + __MACOSX junk + deep folders + phone number sender
    inner_buf = io.BytesIO()
    with zipfile.ZipFile(inner_buf, "w") as izf:
        izf.writestr("__MACOSX/._junk.txt", b"mac-junk")
        izf.writestr(
            "deep/folder/_chat.txt",
            "\ufeff\u200e17/12/2026, 4:35\u202fpm - +91 90000 11111: Sent by my phone number\n"
            "17/12/2026, 4:36\u202fpm - Friend: \u200eimg-shared.jpg (file attached)\n"
            "17/12/2026, 4:37\u202fpm - Friend: PTT-20261217-WA0002.opus (file attached)\n"
            "17/12/2026, 4:38\u202fpm - Friend: VID-20261217-WA0003.mp4 (file attached)\n",
        )
        izf.writestr("deep/media/IMG-SHARED.jpg", b"zip-photo-payload-bytes")
        izf.writestr("deep/media/PTT-20261217-WA0002.opus", b"OggS-fake-opus-audio")
        izf.writestr("deep/media/VID-20261217-WA0003.mp4", b"fake-mp4-video-bytes-12345")

    outer_zip = tmp_path / "outer_bundle.zip"
    with zipfile.ZipFile(outer_zip, "w") as ozf:
        ozf.writestr("level1/inner_chat.zip", inner_buf.getvalue())

    prev = preview_zip_import(master, outer_zip, "+91 98765 43210", my_name="Me", my_phone="9000011111")
    assert prev["archiveType"] == "nested_zip"
    assert prev["nestedZipCount"] == 1
    assert prev["fromMeCount"] == 1
    assert prev["mediaMatchedCount"] == 3 and prev["mediaMissingCount"] == 0
    assert prev["newCount"] == 4

    zs = merge_zip_export(
        master,
        outer_zip,
        media_dir,
        "+91 98765 43210",
        my_name="Me",
        extras_zip_dir=extras_zip,
        my_phone="9000011111",
    )
    assert zs["added"] == 4 and zs["media_extracted"] == 3

    # Verify proper from_me, msg_type, mime, and size saved!
    con = sqlite3.connect(str(master))
    con.row_factory = sqlite3.Row
    by_name = {r["media_name"]: r for r in con.execute("SELECT * FROM messages").fetchall() if r["media_name"]}
    my_row = con.execute("SELECT * FROM messages WHERE text_data LIKE '%my phone number%'").fetchone()
    con.close()
    assert my_row["from_me"] == 1 and my_row["is_imported"] == 1
    assert by_name["img-shared.jpg"]["msg_type"] == 1 and by_name["img-shared.jpg"]["media_path"].startswith("_extras/zip_imports/")
    assert by_name["PTT-20261217-WA0002.opus"]["msg_type"] == 2 and "opus" in by_name["PTT-20261217-WA0002.opus"]["media_mime"]
    assert by_name["VID-20261217-WA0003.mp4"]["msg_type"] == 3 and by_name["VID-20261217-WA0003.mp4"]["media_size"] > 0

    # 2. match_master_media MUST preserve `_extras/zip_imports/...` paths (never overwrite or mark unmatched!)
    mstats = match_master_media(master, media_dir, update_db=True)
    assert mstats["unmatched"] == 0
    con = sqlite3.connect(str(master))
    img_path = con.execute("SELECT media_path FROM messages WHERE media_name='img-shared.jpg'").fetchone()[0]
    con.close()
    assert img_path.startswith("_extras/zip_imports/")

    # 3. Standalone .txt with UTF-8 BOM + sibling media file
    txt_dir = tmp_path / "unzipped"
    txt_dir.mkdir()
    txt_file = txt_dir / "WhatsApp Chat with Solo.txt"
    txt_file.write_text(
        "\ufeff[18/12/2026, 9:05:10 am] Solo: Hello from standalone txt <attached: DOC-SOLO.pdf>\n",
        encoding="utf-8",
    )
    (txt_dir / "DOC-SOLO.pdf").write_bytes(b"%PDF-1.4-fake")
    tp = preview_zip_import(master, txt_file, "Solo", my_name="Me")
    assert tp["archiveType"] == "txt" and tp["mediaMatchedCount"] == 1
    ts = merge_zip_export(master, txt_file, media_dir, "Solo", my_name="Me", extras_zip_dir=extras_zip)
    assert ts["added"] == 1 and ts["media_extracted"] == 1

    # 4. Subsequent phone DB update MUST preserve ALL zip-imported rows & zip-only chat untouched!
    phone_db = tmp_path / "phone_new.db"
    _create_fake_wa_db(phone_db, [{"id": 1, "key_id": "PHONE_1", "ts": 1798300000000, "text": "Fresh phone msg"}])
    res_phone = merge_whatsapp_db(master, phone_db, mark_vanished_as_deleted=True, force_same_phone=True)
    assert res_phone["inserted_messages"] == 1
    assert res_phone["vanished_preserved"] == 0

    con = sqlite3.connect(str(master))
    imp_cnt = con.execute("SELECT COUNT(*) FROM messages WHERE is_imported=1 AND deleted_in_live_wa=0").fetchone()[0]
    solo_chat = con.execute("SELECT name FROM chats WHERE name='Solo'").fetchone()
    con.close()
    assert imp_cnt == 5
    assert solo_chat is not None

    # 5. CLI builder passes --my-phone
    cfg = VaultConfig(vault_dir=str(vault))
    _lbl, args, _env = build_cli_command(
        "import-zip",
        {"path": str(outer_zip), "chat": "+91 98765 43210", "me": "Me", "myPhone": "+91 90000 11111"},
        cfg,
    )
    assert "--my-phone" in args and "+91 90000 11111" in args


def test_multi_file_stage_upload_and_batch_import(tmp_path: Path, monkeypatch) -> None:
    import http.client
    import threading
    from urllib.parse import quote

    from vault_builder import vault, web_ui
    from vault_builder.config import VaultConfig

    cfg = VaultConfig(vault_dir=str(tmp_path))
    monkeypatch.setattr(web_ui, "load_config", lambda: cfg)
    monkeypatch.setattr(vault, "load_config", lambda: cfg)
    monkeypatch.setattr(vault, "save_config", lambda _c: None)

    server, csrf, _jobs = web_ui.create_app_server(port=0, bind_host="127.0.0.1")
    port = server.server_port
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        # 1. Rejects non-.zip/.txt file extension
        conn.request(
            "POST",
            "/api/zip/stage-upload",
            body=b"bad-exe",
            headers={"X-WTSB-Token": csrf, "X-Filename": "evil.exe", "Content-Length": "7"},
        )
        assert conn.getresponse().status == 400
        conn.close()

        # 2. Accepts raw binary .txt upload with spaces/Unicode and strips traversal path
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        payload1 = "19/12/2026, 10:00\u202fam - Alex: Batch msg one\n".encode("utf-8")
        conn.request(
            "POST",
            "/api/zip/stage-upload",
            body=payload1,
            headers={
                "X-WTSB-Token": csrf,
                "X-Filename": quote("../../WhatsApp Chat with Alex.txt"),
                "Content-Length": str(len(payload1)),
            },
        )
        r1 = conn.getresponse()
        d1 = json.loads(r1.read().decode("utf-8"))
        assert r1.status == 200 and d1["staged"] is True
        assert ".." not in d1["name"]
        assert Path(d1["path"]).read_bytes() == payload1
        conn.close()

        # 3. Stage a second .zip file
        z2 = tmp_path / "src_sam.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("_chat.txt", "19/12/2026, 10:05\u202fam - +91 90000 11111: Batch from me\n")
        payload2 = z2.read_bytes()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "POST",
            "/api/zip/stage-upload",
            body=payload2,
            headers={"X-WTSB-Token": csrf, "X-Filename": "Sam.zip", "Content-Length": str(len(payload2))},
        )
        r2 = conn.getresponse()
        d2 = json.loads(r2.read().decode("utf-8"))
        assert r2.status == 200 and d2["staged"] is True
        conn.close()

        # 4. build_cli_command + batch CLI execution imports both files together!
        lbl, b_args, _env = web_ui.build_cli_command(
            "import-zip-batch",
            {
                "items": [
                    {"path": d1["path"], "chat": "Alex"},
                    {"path": d2["path"], "chat": "Sam"},
                ],
                "me": "Me",
                "myPhone": "9000011111",
                "rebuildIndex": True,
            },
            cfg,
        )
        assert "2 files" in lbl and b_args[0] == "import-zip-batch" and "--my-phone" in b_args
        rc = vault.main(b_args)
        assert rc == 0

        con = sqlite3.connect(str(cfg.master_db))
        chats = {r[0] for r in con.execute("SELECT name FROM chats").fetchall()}
        tot_imp = con.execute("SELECT COUNT(*) FROM messages WHERE is_imported=1").fetchone()[0]
        me_cnt = con.execute("SELECT COUNT(*) FROM messages WHERE from_me=1").fetchone()[0]
        con.close()
        assert {"Alex", "Sam"}.issubset(chats)
        assert tot_imp == 2 and me_cnt == 1
        assert (cfg.index_dir / "manifest.json").is_file()
    finally:
        server.shutdown()
        server.server_close()


def test_auto_detect_target_chat_and_required_my_phone(tmp_path: Path) -> None:
    from vault_builder.config import VaultConfig
    from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export, preview_zip_import
    from vault_builder.web_ui import build_cli_command
    from vault_builder.zip_importer import infer_chat_target_from_messages, parse_chat_txt

    vault = tmp_path / "vault"
    master = vault / "master_vault.sqlite"
    # Seed existing chat 919876543210@s.whatsapp.net
    wa = tmp_path / "wa.db"
    _create_fake_wa_db(wa, [{"id": 1, "key_id": "K0", "ts": 1700000000000, "text": "Existing"}])
    merge_whatsapp_db(master, wa)

    # 1. Generic `_chat.txt` with blank target chat auto-detects the other sender (+91 98765 43210)
    #    and merges straight into the existing vault chat!
    generic_txt = tmp_path / "_chat.txt"
    generic_txt.write_text(
        "19/12/2026, 11:00\u202fam - +91 90000 11111: Hey from me\n"
        "19/12/2026, 11:01\u202fam - +91 98765 43210: Reply from existing contact\n",
        encoding="utf-8",
    )
    prev = preview_zip_import(master, generic_txt, None, my_name="You", my_phone="+91 90000 11111")
    assert prev["autoDetectedChat"] is True
    assert prev["matchedExisting"] is True and prev["matchedJid"] == "919876543210@s.whatsapp.net"
    assert prev["fromMeCount"] == 1

    res = merge_zip_export(master, generic_txt, vault / "Media", None, my_name="You", my_phone="9000011111")
    assert res["matched_existing"] is True and res["added"] == 2

    # 2. Group chat (multiple non-me senders) uses cleaned filename
    grp_msgs = parse_chat_txt(
        "19/12/2026, 11:00\u202fam - +91 90000 11111: Hi all\n"
        "19/12/2026, 11:01\u202fam - Alice: Hello\n"
        "19/12/2026, 11:02\u202fam - Bob: Yo\n"
    )
    assert (
        infer_chat_target_from_messages(grp_msgs, "WhatsApp Chat with Study Group.zip", my_phone="9000011111")
        == "Study Group"
    )

    # 3. `build_cli_command` MUST require my_phone (or saved cfg.my_phone_number), while chat is optional!
    cfg_empty = VaultConfig(vault_dir=str(vault))
    try:
        build_cli_command("import-zip", {"path": str(generic_txt)}, cfg_empty)
        raise AssertionError("Expected ValueError when myPhone is missing")
    except ValueError as exc:
        assert "phone number" in str(exc).lower()

    _lbl, ok_args, _env = build_cli_command("import-zip", {"path": str(generic_txt), "myPhone": "9000011111"}, cfg_empty)
    assert "--my-phone" in ok_args and "--chat" not in ok_args

    # Saved cfg.my_phone_number also works seamlessly with zero typing!
    cfg_saved = VaultConfig(vault_dir=str(vault), my_phone_number="9000011111")
    _lbl2, b_args, _env2 = build_cli_command(
        "import-zip-batch",
        {"items": [{"path": str(generic_txt), "chat": ""}]},
        cfg_saved,
    )
    assert b_args[0] == "import-zip-batch" and "--my-phone" in b_args


def test_phone_number_priority_and_contact_rename_dedup(tmp_path: Path) -> None:
    import datetime
    from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export, preview_zip_import

    master = tmp_path / "master_vault.sqlite"
    db = tmp_path / "wa.db"
    tz_ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    ts1 = int(datetime.datetime(2026, 12, 17, 16, 35, 10, tzinfo=tz_ist).timestamp() * 1000)
    ts2 = int(datetime.datetime(2026, 12, 17, 16, 36, 10, tzinfo=tz_ist).timestamp() * 1000)

    # DB chat has 919876543210@s.whatsapp.net saved under OLD contact name
    _create_fake_wa_db(
        db,
        [
            {"id": 1, "from_me": 0, "key_id": "R1", "ts": ts1, "text": "Bro dinner tonight?"},
            {"id": 2, "from_me": 1, "key_id": "M1", "ts": ts2, "text": "Yes 9pm"},
        ],
    )
    merge_whatsapp_db(master, db)

    # Export has a COMPLETELY DIFFERENT contact name ("Rahul Old Name") AND plain 10-digit my_phone ("9000011111")
    ztxt = tmp_path / "WhatsApp Chat with Rahul Old Name.txt"
    ztxt.write_text(
        "17/12/2026, 4:35\u202fpm - Rahul Old Name: Bro dinner tonight?\n"
        "17/12/2026, 4:36\u202fpm - +91 90000 11111: Yes 9pm\n"
        "17/12/2026, 4:37\u202fpm - Rahul Old Name: Brand new msg\n",
        encoding="utf-8",
    )

    # Even when target chat is matched by constant phone number (+91 98765 43210) while name changed:
    # the first 2 messages MUST be detected as duplicates (0 dupes inserted!), only #3 added!
    prev = preview_zip_import(master, ztxt, "9876543210", my_name="You", my_phone="9000011111")
    assert prev["matchedExisting"] is True and prev["matchedJid"] == "919876543210@s.whatsapp.net"
    assert prev["duplicateCount"] == 2
    assert prev["newCount"] == 1
    assert prev["fromMeCount"] == 1

    res = merge_zip_export(master, ztxt, tmp_path / "Media", "9876543210", my_name="You", my_phone="9000011111")
    assert res["skipped_duplicates"] == 2 and res["added"] == 1

    # Also test contacts.vcf reverse lookup when only the NEW contact name is given
    (tmp_path / "contacts.vcf").write_text(
        "BEGIN:VCARD\nFN:Rahul Current Name\nTEL:+91 98765 43210\nEND:VCARD\n",
        encoding="utf-8",
    )
    prev_vcf = preview_zip_import(master, ztxt, "Rahul Current Name", my_name="You", my_phone="9000011111")
    assert prev_vcf["matchedExisting"] is True and prev_vcf["matchedJid"] == "919876543210@s.whatsapp.net"
    assert prev_vcf["newCount"] == 0 and prev_vcf["duplicateCount"] == 3


def test_warn_regex_step1_live_bar_and_multi_alias_senders(tmp_path: Path) -> None:
    from vault_builder.master_vault import preview_zip_import
    from vault_builder.web_ui import _ProgressTracker
    from vault_builder.zip_importer import is_sender_me

    # 1. RE_WARN_LINE must NOT falsely flag summary stat lines, while flagging real warnings
    pt = _ProgressTracker("Batch Import", start_mono=1.0)
    pt.ingest("[Step 1/7] Importing 'a.zip' ...", 1.2)
    assert pt.to_progress_dict()["pct"] is None  # animated LIVE stripe, never frozen 0%!
    pt.ingest("[Step 2/7] Importing 'b.zip' ...", 2.2)
    assert pt.to_progress_dict()["pct"] == 14.3
    pt.ingest("ZIP batch stats: {'files': 6, 'added': 9353, 'skipped_duplicates': 5232, 'errors': 0}", 3.0)
    pt.ingest("Thumbs: reused=48,381, new=451, packs=49, skipped/missing=297", 3.1)
    assert pt.to_telemetry_dict(4)["warningCount"] == 0
    pt.ingest("  [warn] Skipped missing file", 3.2)
    pt.ingest("  [GUARD] Skipped vanished-delete marking", 3.3)
    assert pt.to_telemetry_dict(6)["warningCount"] == 2

    # 2. Multi-alias comma-separated my_name + sendersFound returned by preview_zip_import
    assert is_sender_me("AliasOne", my_name="You, AliasOne, --") is True
    assert is_sender_me("--", my_name="You, AliasOne, --") is True
    assert is_sender_me("Friend", my_name="You, AliasOne, --") is False

    tf = tmp_path / "chat.txt"
    tf.write_text(
        "19/12/2026, 10:00\u202fam - Friend: One\n"
        "19/12/2026, 10:01\u202fam - Friend: Two\n"
        "19/12/2026, 10:02\u202fam - --: Three\n",
        encoding="utf-8",
    )
    prev = preview_zip_import(tmp_path / "missing.sqlite", tf, None, my_name="You", my_phone="9000011111")
    assert prev["fromMeCount"] == 0
    assert prev["sendersFound"][0] == {"name": "Friend", "count": 2}
    assert prev["sendersFound"][1] == {"name": "--", "count": 1}

    prev2 = preview_zip_import(tmp_path / "missing.sqlite", tf, None, my_name="You, --", my_phone="9000011111")
    assert prev2["fromMeCount"] == 1
    assert prev2["matchedName"] == "Friend"


def test_import_recheck_overlap_merge_dedup_and_batches(tmp_path: Path) -> None:
    import datetime
    from vault_builder.exporter import export_pwa_index
    from vault_builder.import_recheck import (
        fix_dedup_zip_media,
        fix_flip_sender,
        fix_merge_chats,
        recheck_imports,
        update_batch_mark,
    )
    from vault_builder.master_vault import merge_whatsapp_db, merge_zip_export, open_master, preview_zip_import

    vault = tmp_path / "vault"
    media_dir = vault / "Media"
    extras_zip = vault / "_extras" / "zip_imports"
    master = vault / "master_vault.sqlite"
    tz_ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

    # 1. Seed a real phone chat (919876543210@s.whatsapp.net) with 12 messages
    wa_db = tmp_path / "wa.db"
    seed_rows = []
    txt_lines = []
    for i in range(12):
        ts = int(datetime.datetime(2026, 7, 10, 10, i, 5, tzinfo=tz_ist).timestamp() * 1000)
        seed_rows.append({"id": i + 1, "from_me": 0, "key_id": f"P{i}", "ts": ts, "text": f"Shared msg number {i}"})
        txt_lines.append(f"10/07/2026, 10:{i:02d}\u202fam - ContactRenamed: Shared msg number {i}")
    _create_fake_wa_db(wa_db, seed_rows)
    merge_whatsapp_db(master, wa_db)

    # 2. Export zip with DIFFERENT filename & sender name, >60% overlap -> auto-matches real phone chat!
    overlap_zip = tmp_path / "Completely Different Filename.zip"
    with zipfile.ZipFile(overlap_zip, "w") as zf:
        zf.writestr(
            "_chat.txt",
            "\n".join(txt_lines + [
                "10/07/2026, 10:20\u202fam - --: Extra sent by me",
                "10/07/2026, 10:21\u202fam - ContactRenamed: IMG-DUP.jpg (file attached)",
            ]) + "\n",
        )
        zf.writestr("IMG-DUP.jpg", b"identical-photo-bytes-9999")

    prev = preview_zip_import(master, overlap_zip, None, my_name="You", my_phone="9000011111")
    assert prev["matchedExisting"] is True and prev["matchedJid"] == "919876543210@s.whatsapp.net"
    assert prev["matchReason"].startswith("overlap:")
    assert prev["newCount"] == 2 and prev["duplicateCount"] == 12

    res1 = merge_zip_export(master, overlap_zip, media_dir, None, my_name="You", extras_zip_dir=extras_zip, my_phone="9000011111")
    assert res1["added"] == 2 and res1["matched_existing"] is True and res1["mark"] == "Mark 1"

    # Re-importing the exact same zip skips writing a duplicate disk folder!
    folders_before = len([p for p in extras_zip.iterdir() if p.is_dir()])
    res_dup = merge_zip_export(master, overlap_zip, media_dir, None, my_name="You", extras_zip_dir=extras_zip, my_phone="9000011111")
    assert res_dup["added"] == 0 and res_dup.get("skipped_disk_duplicate") is True
    assert len([p for p in extras_zip.iterdir() if p.is_dir()]) == folders_before

    # 3. Simulate a legacy split @local chat with identical duplicate photo on disk
    dup_dir = extras_zip / "LegacyDup_2026-01-01_100000" / "media"
    dup_dir.mkdir(parents=True, exist_ok=True)
    dup_photo = dup_dir / "IMG-DUP.jpg"
    dup_photo.write_bytes(b"identical-photo-bytes-9999")
    con = open_master(master)
    con.execute("INSERT INTO chats (canon_jid, name, is_group, sort_ts) VALUES ('imported_Legacy@local', 'Legacy Split', 0, 1783660000000)")
    con.execute(
        "INSERT INTO messages (uid, canon_jid, ts, from_me, sender_name, msg_type, text_data, is_imported, media_path, media_name, source_tag) "
        "VALUES ('leg1', 'imported_Legacy@local', ?, 0, '--', 0, 'Only in legacy', 1, NULL, NULL, 'zip:old.zip')",
        (int(datetime.datetime(2026, 7, 10, 10, 25, 0, tzinfo=tz_ist).timestamp() * 1000),),
    )
    con.execute(
        "INSERT INTO messages (uid, canon_jid, ts, from_me, sender_name, msg_type, text_data, is_imported, media_path, media_name, source_tag) "
        "VALUES ('leg2', 'imported_Legacy@local', ?, 0, 'ContactRenamed', 1, NULL, 1, '_extras/zip_imports/LegacyDup_2026-01-01_100000/media/IMG-DUP.jpg', 'IMG-DUP.jpg', 'zip:old.zip')",
        (int(datetime.datetime(2026, 7, 10, 10, 21, 0, tzinfo=tz_ist).timestamp() * 1000),),
    )
    con.commit()
    con.close()

    # Read-only recheck catches alignment + disk duplicates
    rc = recheck_imports(master, extras_zip_dir=extras_zip, my_name="You", my_phone="9000011111", include_disk_dups=True)
    assert len(rc["alignmentIssues"]) >= 1
    assert rc["duplicateMedia"]["duplicateFiles"] == 1

    # Flip '--' to right side, merge legacy chat, dedup disk media, rename mark!
    fl = fix_flip_sender(master, "919876543210@s.whatsapp.net", ["--"])
    assert fl["flipped"] == 1
    mg = fix_merge_chats(master, "imported_Legacy@local", "919876543210@s.whatsapp.net")
    assert mg["moved"] == 1 and mg["deduped"] == 1 and mg["sourceDeleted"] is True
    dd = fix_dedup_zip_media(master, vault)
    assert dd["filesRemoved"] == 1 and dd["bytesFreed"] == len(b"identical-photo-bytes-9999")
    assert not dup_photo.exists()

    batches = recheck_imports(master, extras_zip_dir=extras_zip, my_name="You, --", my_phone="9000011111")["batches"]
    assert len(batches) >= 1
    b_id = batches[0]["batchId"]
    update_batch_mark(master, b_id, "Old Backup")

    # Export PWA index & verify phoneCount, importBatches, impB, impMark!
    idx_dir = vault / "pwa_index"
    export_pwa_index(master, idx_dir)
    chats_j = json.loads((idx_dir / "chats_list.json").read_text(encoding="utf-8"))
    target_c = [c for c in chats_j if c["jid"] == "919876543210@s.whatsapp.net"][0]
    assert target_c["phoneCount"] == 12 and target_c["importedCount"] == 3
    assert any(b["mark"] == "Old Backup" for b in target_c.get("importBatches", []))
    sc = json.loads((idx_dir / target_c["shards"][0]["file"]).read_text(encoding="utf-8"))
    msgs = sc[target_c["shards"][0]["bundleKey"]]
    assert any(m.get("imp") and m.get("impMark") == "Old Backup" and m.get("f") is True for m in msgs)


def test_fast_caches_chat_search_counts_and_gitignore_safety(tmp_path: Path) -> None:
    from vault_builder.config import VaultConfig
    from vault_builder.import_recheck import _scan_zip_disk_duplicates_exact
    from vault_builder.master_vault import open_master
    from vault_builder.thumbnailer import _collect_existing_packs
    from vault_builder.web_ui import _search_chats_readonly

    # 1. thumbnailer fast resume reads thumb_index.json + tail pack cleanly
    thumbs = tmp_path / "thumbs"
    thumbs.mkdir()
    (thumbs / "t_0000.json").write_text(json.dumps({"Media/old.jpg": "data:image/webp;base64,AAA"}), encoding="utf-8")
    (thumbs / "t_0001.json").write_text(json.dumps({"Media/new.jpg": "data:image/webp;base64,BBB"}), encoding="utf-8")
    (thumbs / "thumb_index.json").write_text(json.dumps({"Media/old.jpg": 0, "Media/new.jpg": 1}), encoding="utf-8")
    already, packs, tail = _collect_existing_packs(thumbs)
    assert len(packs) == 2 and already == {"Media/old.jpg", "Media/new.jpg"}
    assert "Media/new.jpg" in tail

    # 2. _scan_zip_disk_duplicates_exact populates and reuses sha256_cache.json
    zdir = tmp_path / "_extras" / "zip_imports"
    d1, d2 = zdir / "a_2026" / "media", zdir / "b_2026" / "media"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)
    (d1 / "p.jpg").write_bytes(b"same-bytes-123456")
    (d2 / "p.jpg").write_bytes(b"same-bytes-123456")
    master = tmp_path / "master_vault.sqlite"
    con = open_master(master)
    con.execute("INSERT INTO chats (canon_jid, name, is_group, sort_ts) VALUES ('919999999999@s.whatsapp.net', 'Demo', 0, 100)")
    con.execute("INSERT INTO messages (uid, canon_jid, ts, from_me, msg_type, text_data) VALUES ('u1', '919999999999@s.whatsapp.net', 100, 0, 0, 'Hi')")
    con.commit()
    summary1, _plan1 = _scan_zip_disk_duplicates_exact(con.cursor(), zdir)
    assert summary1["duplicateFiles"] == 1
    cache_file = zdir / "_batch_jobs" / "sha256_cache.json"
    assert cache_file.is_file()
    summary2, _plan2 = _scan_zip_disk_duplicates_exact(con.cursor(), zdir)
    assert summary2["duplicateFiles"] == 1
    con.close()

    # 3. _search_chats_readonly returns real msgCount via JOIN (no dead column fallback)
    cfg = VaultConfig(vault_dir=str(tmp_path))
    found = _search_chats_readonly(cfg, "Demo", 10)
    assert len(found) == 1 and found[0]["msgCount"] == 1

    # 4. .gitignore must NOT hide vault_builder/key_history.py or decryptor.py
    gi = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
    assert "\n*key*\n" not in gi
    assert "key_64digit*" in gi and "key_history.json" in gi
