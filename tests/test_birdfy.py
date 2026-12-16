from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sqlite3
import struct
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import birdfy_cli
from birdfy.client import _XXTEA_DELTA, _to_bytes, _to_uint32_list, sign_nvs1, xxtea_decrypt_b64
from birdfy.dashboard import build_dashboard_html
from birdfy.store import BirdfyStore, first_frame_bird_box, parse_event_ai

BASE_ALERT_MS = int(datetime(2026, 12, 15, 10, tzinfo=timezone.utc).timestamp() * 1000)


def _bird_event(alarm_id: str, alert_ms: int, species: str, frames: dict | None = None) -> dict:
    labels = frames or {
        "1": [{"name": "bird", "objects": [{"desc": species, "confidence": 80, "track": "1", "left": 0.2, "top": 0.3, "width": 0.3, "height": 0.4}]}]
    }
    return {"alarmId": alarm_id, "alertTime": alert_ms, "description": json.dumps({"aiLabels": labels})}


def _page_data(html: str) -> dict:
    start = html.index("const DATA = ") + len("const DATA = ")
    return json.loads(html[start : html.index(";\n</script>", start)])


def _xxtea_encrypt_b64(plaintext: str, key_str: str) -> str:
    v = _to_uint32_list(plaintext.encode("utf-8"), True)
    k = _to_uint32_list(key_str.encode("utf-8"), False)
    while len(k) < 4:
        k.append(0)
    n = len(v) - 1
    z = v[n]
    q = 6 + 52 // (n + 1)
    s = 0
    for _ in range(q):
        s = (s + _XXTEA_DELTA) & 0xFFFFFFFF
        e = (s >> 2) & 3
        for p in range(n):
            y = v[p + 1]
            mx = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))
            z = v[p] = (v[p] + mx) & 0xFFFFFFFF
        y = v[0]
        mx = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((s ^ y) + (k[(n & 3) ^ e] ^ z))
        z = v[n] = (v[n] + mx) & 0xFFFFFFFF
    return base64.b64encode(_to_bytes(v, False)).decode("ascii")


class TestBirdfyClientCrypto(unittest.TestCase):
    def test_sign_nvs1_deterministic(self) -> None:
        sig1 = sign_nvs1("tok123", "513774810c", "web-abc", "42", "1700000000000")
        sig2 = sign_nvs1("tok123", "513774810c", "web-abc", "42", "1700000000000")
        sig3 = sign_nvs1("tok123", "513774810c", "web-abc", "42", "1700000000001")
        self.assertEqual(len(sig1), 64)
        self.assertEqual(sig1, sig2)
        self.assertNotEqual(sig1, sig3)

    def test_xxtea_roundtrip(self) -> None:
        payload = json.dumps({"userID": 123, "region": "eu-central-1", "token": "abc-xyz"})
        enc = _xxtea_encrypt_b64(payload, "user_info")
        self.assertEqual(xxtea_decrypt_b64(enc, "user_info"), payload)


class TestEventParsingAndStore(unittest.TestCase):
    def test_parse_event_ai_prefers_specific_species_and_counts_tracks(self) -> None:
        raw = {
            "alarmId": "20261215100000",
            "alertTime": 1797328800000,
            "description": json.dumps(
                {
                    "recordDir": "bucket:dir/",
                    "aiLabels": {
                        "1": [
                            {
                                "name": "bird",
                                "objects": [
                                    {"desc": "Bird", "confidence": 80, "track": "1"},
                                    {"desc": "Great Tit", "confidence": 85, "track": "2"},
                                ],
                            }
                        ],
                        "2": [
                            {
                                "name": "bird",
                                "objects": [{"desc": "Great Tit", "confidence": 82, "track": "2"}],
                            }
                        ],
                    },
                }
            ),
        }
        parsed = parse_event_ai(raw)
        self.assertTrue(parsed["is_bird"])
        self.assertEqual(parsed["primary_species"], "Great Tit")
        self.assertEqual(parsed["track_count"], 2)
        self.assertEqual(parsed["frame_count"], 2)
        self.assertEqual(parsed["max_confidence"], 85.0)

    def test_parse_non_bird_motion(self) -> None:
        parsed = parse_event_ai({"alarmId": "1", "alertTime": 1797328800000, "description": "{}"})
        self.assertFalse(parsed["is_bird"])
        self.assertIsNone(parsed["primary_species"])
        self.assertEqual(parsed["track_count"], 0)

    def test_store_and_dashboard_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = BirdfyStore(root / "birdfy.db")
            try:
                store.upsert_device({"serialNumber": "SN001", "deviceName": "Feeder", "region": "eu-central-1", "timezone": "UTC"})
                store.upsert_taxonomy(
                    [{"id": 10, "key": "gt", "name": "Great Tit", "localizedKey": "sp_gt"}],
                    {"sp_gt": "Mésange charbonnière"},
                    lang="fr",
                )
                n_ev, n_birds = store.upsert_events(
                    "SN001",
                    [
                        {
                            "alarmId": "20261215100000",
                            "alertTime": 1797328800000,
                            "description": json.dumps(
                                {
                                    "aiLabels": {
                                        "1": [{"name": "bird", "objects": [{"desc": "Great Tit", "confidence": 80, "track": "1"}]}]
                                    }
                                }
                            ),
                        },
                        {
                            "alarmId": "20261215110000",
                            "alertTime": 1797332400000,
                            "description": "{}",
                        },
                    ],
                    tz_name="UTC",
                )
                self.assertEqual((n_ev, n_birds), (2, 1))

                csv_p, json_p = store.export_csv_and_json(root)
                self.assertTrue(csv_p.exists())
                self.assertTrue(json_p.exists())
                self.assertEqual(len(json.loads(json_p.read_text(encoding="utf-8"))), 2)

                stats_fr = store.summary_stats(lang="fr")
                self.assertEqual(stats_fr["bird_events"], 1)
                self.assertEqual(stats_fr["non_bird_events"], 1)
                self.assertEqual(stats_fr["by_species"][0]["species_local"], "Mésange charbonnière")

                dash_fr = build_dashboard_html(stats_fr, root / "dash_fr.html", lang="fr")
                dash_en = build_dashboard_html(store.summary_stats(lang="en"), root / "dash_en.html", lang="en")
                self.assertIn("Activité de la mangeoire", dash_fr.read_text(encoding="utf-8"))
                self.assertIn("Feeder Activity", dash_en.read_text(encoding="utf-8"))
            finally:
                store.close()


class TestDashboardDayView(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = BirdfyStore(self.root / "birdfy.db")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)

    def _build(self, lang: str = "fr", **kwargs) -> tuple[str, dict]:
        out = build_dashboard_html(self.store.summary_stats(lang=lang), self.root / "dashboard.html", lang=lang, **kwargs)
        html = out.read_text(encoding="utf-8")
        return html, _page_data(html)

    def test_visits_are_every_bird_event_newest_first_in_local_time(self) -> None:
        self.store.upsert_taxonomy(
            [{"name": "Great Tit", "localizedKey": "sp_gt"}], {"sp_gt": "Mésange charbonnière"}, lang="fr"
        )
        perched = {
            "9": [{"name": "bird", "objects": [
                {"desc": "Bird", "track": "2", "left": 0.0, "top": 0.0, "width": 0.9, "height": 0.9},
                {"desc": "Great Tit", "track": "1", "left": 0.2, "top": 0.3, "width": 0.3, "height": 0.4},
            ]}],
            "10": [{"name": "bird", "objects": [{"desc": "Great Tit", "track": "1", "left": 0.22, "top": 0.3, "width": 0.3, "height": 0.4}]}],
        }
        self.store.upsert_events(
            "SN1",
            [
                _bird_event("a", BASE_ALERT_MS, "Great Tit", perched),
                {"alarmId": "b", "alertTime": BASE_ALERT_MS + 60_000, "description": "{}"},
                _bird_event("c", BASE_ALERT_MS + 120_000, "Bird", {"1": [{"name": "bird", "objects": []}]}),
            ],
            tz_name="Europe/Paris",
        )

        visits = self.store.dashboard_visits(lang="fr")

        self.assertEqual([(v["date"], v["time"]) for v in visits], [("2026-12-15", "11:02"), ("2026-12-15", "11:00")])
        generic, great_tit = visits
        self.assertEqual(generic["species"], "Oiseau non identifié")
        self.assertEqual(generic["species_id"], "Bird")
        self.assertIsNone(generic["box"])
        self.assertEqual(great_tit["species"], "Mésange charbonnière")
        self.assertEqual(great_tit["species_id"], "Great Tit")
        self.assertEqual(great_tit["box"], {"x": 0.2, "y": 0.3, "w": 0.3, "h": 0.4, "steady": True})
        self.assertEqual((great_tit["thumb_path"], great_tit["pic_path"], great_tit["video_path"]), (None, None, None))

    def test_partial_sync_after_language_change_keeps_one_species(self) -> None:
        tags = [{"name": "Great Tit", "localizedKey": "sp_gt"}]
        for i, (lang, label) in enumerate([("fr", "Mésange charbonnière"), ("en", "Great Tit")]):
            self.store.upsert_taxonomy(tags, {"sp_gt": label}, lang=lang)
            self.store.upsert_events("SN1", [_bird_event(str(i), BASE_ALERT_MS + i * 60_000, "Great Tit")], tz_name="UTC")

        for lang, label in [("en", "Great Tit"), ("fr", "Mésange charbonnière")]:
            with self.subTest(lang=lang):
                _, page = self._build(lang=lang, visits=self.store.dashboard_visits(lang=lang))
                self.assertEqual([(v["speciesId"], v["species"]) for v in page["visits"]], [("Great Tit", label)] * 2)

    def test_visits_prefer_french_names_kept_by_an_older_database(self) -> None:
        db = self.root / "legacy.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE species_taxonomy (name_en TEXT PRIMARY KEY, tag_id INTEGER, tag_key TEXT,"
            " localized_key TEXT, name_fr TEXT, wiki_url TEXT, cover_url TEXT)"
        )
        conn.execute("INSERT INTO species_taxonomy (name_en, localized_key, name_fr) VALUES ('Great Tit', 'sp_gt', 'Mésange charbonnière')")
        conn.commit()
        conn.close()
        legacy = BirdfyStore(db)
        self.addCleanup(legacy.close)
        legacy.upsert_taxonomy([{"name": "Great Tit", "localizedKey": "sp_gt"}], {"sp_gt": "Great Tit"}, lang="en")
        legacy.upsert_events("SN1", [_bird_event("a", BASE_ALERT_MS, "Great Tit")], tz_name="UTC")

        self.assertEqual(legacy.dashboard_visits(lang="fr")[0]["species"], "Mésange charbonnière")
        self.assertEqual(legacy.dashboard_visits(lang="en")[0]["species"], "Great Tit")

    def test_box_is_none_unless_the_first_frame_has_a_fractional_bird_box(self) -> None:
        def raw(labels: object) -> str:
            return json.dumps({"description": json.dumps({"aiLabels": labels})})

        pixels = {"1": [{"name": "bird", "objects": [{"desc": "Great Tit", "left": 120, "top": 80, "width": 300, "height": 200}]}]}
        squirrel = {"1": [{"name": "squirrel", "objects": [{"left": 0.1, "top": 0.1, "width": 0.2, "height": 0.2}]}]}
        for raw_json in ["not json", "[]", raw("labels"), raw({"first": []}), raw(pixels), raw(squirrel), raw({})]:
            with self.subTest(raw_json=raw_json):
                self.assertIsNone(first_frame_bird_box(raw_json, "Great Tit"))

    def test_page_embeds_every_visit_with_media_relative_to_the_page(self) -> None:
        visits = 60
        self.store.upsert_events(
            "SN1", [_bird_event(f"e{i:02}", BASE_ALERT_MS + i * 60_000, "Great Tit") for i in range(visits)], tz_name="UTC"
        )
        archived = self.root / "archived"
        archived.mkdir()
        (self.root / "thumbs").symlink_to(archived, target_is_directory=True)
        photo = self.root / "thumbs" / "great tit.jpg"
        clip = self.root / "media" / "2026-12-15" / "clip.mp4"
        for f in (photo, clip):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
        self.store.update_event_media("SN1", "e59", thumb_path=str(photo), pic_path=str(photo))
        self.store.update_event_media("SN1", "e58", video_path=str(clip))
        self.store.update_event_media("SN1", "e57", pic_path=str(self.root / "media" / "gone.jpg"))

        html, data = self._build(visits=self.store.dashboard_visits(lang="fr"))

        self.assertEqual(len(data["visits"]), visits)
        with_photo, video_only, missing = data["visits"][:3]
        self.assertEqual((with_photo["thumb"], with_photo["pic"]), ("thumbs/great%20tit.jpg", "thumbs/great%20tit.jpg"))
        self.assertEqual((video_only["thumb"], video_only["pic"], video_only["video"]), (None, None, "media/2026-12-15/clip.mp4"))
        self.assertEqual((missing["thumb"], missing["pic"], missing["video"]), (None, None, None))
        self.assertNotIn(str(self.root), html)
        self.assertNotIn("proto-picker", html)

    def test_page_escapes_species_names(self) -> None:
        hostile = "</script><img src=x onerror=alert(1)>"
        visit = {"date": "2026-12-15", "time": "11:00", "species": hostile, "species_id": "Great Tit", "box": None,
                 "thumb_path": None, "pic_path": None, "video_path": None}

        html, data = self._build(visits=[visit])

        self.assertNotIn("<img src=x", html)
        self.assertEqual(data["visits"][0]["species"], hostile)

    def test_page_builds_without_any_event_in_both_languages(self) -> None:
        for lang, toggle in (("fr", "Statistiques et galerie"), ("en", "Statistics and gallery")):
            with self.subTest(lang=lang):
                html, data = self._build(lang=lang, visits=self.store.dashboard_visits(lang=lang))
                self.assertIn(toggle, html)
                self.assertEqual((data["lang"], data["visits"]), (lang, []))
        _, data = self._build()
        self.assertEqual(data["visits"], [])

    def test_every_cli_command_that_writes_the_dashboard_includes_the_day_view(self) -> None:
        events = [_bird_event("a", BASE_ALERT_MS, "Great Tit")]
        self.store.upsert_events("SN1", events, tz_name="UTC")
        client = mock.MagicMock(default_region="eu")
        client.list_devices.return_value = [{"serialNumber": "SN1", "timezone": "UTC"}]
        client.fetch_species_translations.return_value = {}
        client.get_tag_list.return_value = []
        client.iter_events.side_effect = lambda *a, **k: iter(events)
        common = {"session": "unused", "db": str(self.root / "birdfy.db"), "out_dir": str(self.root), "lang": "fr"}
        commands = {
            "dashboard": (birdfy_cli.cmd_dashboard, {}),
            "download": (birdfy_cli.cmd_download, {"type": "both", "include_non_birds": False, "limit": None, "no_dashboard": False}),
            "sync": (birdfy_cli.cmd_sync, {"max_pages": 1, "media": "none", "media_limit": None, "include_non_birds": False}),
        }
        for name, (command, extra) in commands.items():
            with self.subTest(command=name):
                (self.root / "dashboard.html").unlink(missing_ok=True)
                with mock.patch.object(birdfy_cli, "BirdfyClient", return_value=client), \
                        mock.patch.object(birdfy_cli, "sync_media", return_value={}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    command(Namespace(**common, **extra))
                data = _page_data((self.root / "dashboard.html").read_text(encoding="utf-8"))
                self.assertEqual([v["time"] for v in data["visits"]], ["10:00"])


class TestR2Publish(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = BirdfyStore(self.root / "birdfy.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_repeat_publish_reuses_only_verified_media_with_matching_etag_and_file(self) -> None:
        from birdfy import publish

        video = self.root / "media" / "visit.mp4"
        video.parent.mkdir()
        video.write_bytes(b"clip")
        self.store.upsert_events("SN1", [_bird_event("a", BASE_ALERT_MS, "Bird")], tz_name="UTC")
        self.store.update_event_media("SN1", "a", video_path=str(video))
        remote = {"size": 4, "etag": publish._md5_hex(b"clip")}
        r2 = mock.MagicMock()
        r2.list_objects.return_value = {"media/visit.mp4": remote}

        def run(dry_run=False):
            return publish.publish_to_r2(self.store, self.root, r2, retention_days=0, dry_run=dry_run)

        with mock.patch.object(publish, "_file_md5_hex", wraps=publish._file_md5_hex) as digest:
            self.assertEqual(run(dry_run=True)["media_skipped"], 1)
            digest.assert_called_once_with(video)
            digest.reset_mock()
            self.assertEqual(run()["media_skipped"], 1)
            digest.assert_called_once_with(video)
            digest.reset_mock()
            self.assertEqual(run()["media_skipped"], 1)
            digest.assert_not_called()

            remote["etag"] = publish._md5_hex(b"diff")
            self.assertEqual(run(dry_run=True)["media_uploaded"], 1)
            remote["etag"] = publish._md5_hex(b"clip")
            previous = video.stat()
            replacement = video.with_suffix(".part")
            replacement.write_bytes(b"edit")
            os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            replacement.replace(video)
            self.assertEqual(run()["media_uploaded"], 1)
            r2.put_file.assert_called_once_with("media/visit.mp4", video, "private, max-age=86400")

    def test_publish_recovers_from_corrupt_cache_and_detects_an_in_place_edit(self) -> None:
        from birdfy.publish import _md5_hex, publish_to_r2

        photo = self.root / "media" / "visit.jpg"
        photo.parent.mkdir()
        photo.write_bytes(b"orig")
        self.store.upsert_events("SN1", [_bird_event("a", BASE_ALERT_MS, "Bird")], tz_name="UTC")
        self.store.update_event_media("SN1", "a", pic_path=str(photo))
        r2 = mock.MagicMock()
        r2.list_objects.return_value = {"media/visit.jpg": {"size": 4, "etag": _md5_hex(b"orig")}}
        cache = self.root / ".birdfy-verified-media.json"
        cache.write_bytes(b"{")
        self.assertEqual(publish_to_r2(self.store, self.root, r2, retention_days=0)["media_skipped"], 1)
        self.assertIn("media/visit.jpg", json.loads(cache.read_bytes()))

        previous = photo.stat()
        photo.write_bytes(b"edit")
        os.utime(photo, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertEqual(publish_to_r2(self.store, self.root, r2, retention_days=0)["media_uploaded"], 1)
        self.assertEqual(json.loads(cache.read_bytes()), {})

    def test_publish_filters_by_retention_allowlists_media_and_prunes_stale(self) -> None:
        from datetime import date, datetime, timezone
        from birdfy.publish import _md5_hex, publish_to_r2

        recent_ms = int(datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
        old_ms = int(datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
        self.store.upsert_events(
            "SN1",
            [
                _bird_event("recent1", recent_ms, "Great Tit"),
                _bird_event("old1", old_ms, "Eurasian Blue Tit"),
            ],
            tz_name="UTC",
        )

        recent_thumb = self.root / "thumbs" / "recent1.jpg"
        recent_vid = self.root / "media" / "2026-12-15" / "recent1.mp4"
        old_thumb = self.root / "thumbs" / "old1.jpg"
        secret_file = self.root / "birdfy.db"
        for f, payload in ((recent_thumb, b"thumb-new"), (recent_vid, b"mp4-new"), (old_thumb, b"thumb-old")):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(payload)

        self.store.update_event_media("SN1", "recent1", thumb_path=str(recent_thumb), video_path=str(recent_vid))
        self.store.update_event_media("SN1", "old1", thumb_path=str(old_thumb))
        self.assertTrue(secret_file.exists())

        calls: list[tuple[str, str]] = []
        fake_r2 = mock.MagicMock()
        fake_r2.list_objects.return_value = {
            "thumbs/recent1.jpg": {"size": len(b"thumb-new"), "etag": _md5_hex(b"thumb-new")},
            "thumbs/old1.jpg": {"size": len(b"thumb-old"), "etag": _md5_hex(b"thumb-old")},
            "media/2026-08-01/stale.mp4": {"size": 10, "etag": "abc"},
            "backups/keep-me.tar": {"size": 42, "etag": "xyz"},
        }
        fake_r2.put_file.side_effect = lambda key, path, cache_control=None: calls.append(("put_file", key))
        fake_r2.put_bytes.side_effect = lambda key, data, content_type=None, cache_control=None: calls.append(("put_bytes", key))
        fake_r2.delete_objects.side_effect = lambda keys: calls.extend(("delete", key) for key in keys)

        res = publish_to_r2(
            self.store,
            out_dir=self.root,
            r2_client=fake_r2,
            lang="fr",
            retention_days=90,
            today=date(2026, 12, 16),
        )

        self.assertEqual(res["media_uploaded"], 1)
        self.assertEqual(res["media_skipped"], 1)
        self.assertEqual(res["html_uploaded"], 1)
        self.assertEqual(res["deleted"], 2)
        self.assertEqual(res["total_remote_after"], 4)
        self.assertEqual(calls[0], ("put_file", "media/2026-12-15/recent1.mp4"))
        self.assertEqual(calls[1], ("put_bytes", "index.html"))
        self.assertEqual(sorted(k for op, k in calls if op == "delete"), ["media/2026-08-01/stale.mp4", "thumbs/old1.jpg"])

        uploaded_html = fake_r2.put_bytes.call_args.args[1].decode("utf-8")
        data = _page_data(uploaded_html)
        self.assertEqual([v["date"] for v in data["visits"]], ["2026-12-15"])
        self.assertNotIn("old1.jpg", uploaded_html)

    def test_sigv4_signs_headers_deterministically(self) -> None:
        from datetime import datetime, timezone
        from birdfy.publish import R2Client

        client = R2Client(
            endpoint="https://acct.eu.r2.cloudflarestorage.com",
            bucket="birdfy-dashboard",
            access_key_id="AKIAEXAMPLE",
            secret_access_key="SECRETEXAMPLE",
        )
        headers = client._signed_headers(
            "GET",
            "/birdfy-dashboard",
            [("list-type", "2")],
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            now=datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(headers["X-Amz-Date"], "20261216T100000Z")
        self.assertIn("Credential=AKIAEXAMPLE/20261216/auto/s3/aws4_request", headers["Authorization"])
        self.assertIn("SignedHeaders=host;x-amz-content-sha256;x-amz-date", headers["Authorization"])

    def test_french_frontend_uses_french_badges_dates_and_fallbacks(self) -> None:
        from birdfy.publish import build_publish_bundle

        self.store.upsert_events(
            "SN1",
            [
                _bird_event("b1", BASE_ALERT_MS, None),
                {
                    "alarmID": "nb1",
                    "alertTime": BASE_ALERT_MS + 60_000,
                    "eventType": "motion",
                    "aiResult": {"status": 0, "result": []},
                },
            ],
            tz_name="UTC",
        )
        thumb = self.root / "thumbs" / "b1.jpg"
        vid = self.root / "media" / "2026-12-15" / "b1.mp4"
        for f in (thumb, vid):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"data")
        self.store.update_event_media("SN1", "b1", thumb_path=str(thumb), video_path=str(vid))

        html_bytes, _, _ = build_publish_bundle(self.store, self.root, lang="fr", retention_days=0)
        html = html_bytes.decode("utf-8")
        self.assertIn('<html lang="fr">', html)
        self.assertIn("▶ Vidéo", html)
        self.assertIn("15/12 10:00", html)
        self.assertNotIn("▶ MP4", html)
        data = _page_data(html)
        self.assertEqual(data["lang"], "fr")
        self.assertEqual(data["visits"][0]["species"], "Oiseau non identifié")
        self.assertEqual(data["stats"]["by_day"][0]["species_local"], "Oiseau non identifié")
        self.assertNotIn("Other", [r["species_local"] for r in data["stats"]["by_day"]])

    def test_publish_refuses_to_wipe_populated_bucket_from_empty_archive(self) -> None:
        from birdfy.publish import publish_to_r2

        fake_r2 = mock.MagicMock()
        fake_r2.list_objects.return_value = {"index.html": {"size": 10, "etag": "a"}, "thumbs/x.jpg": {"size": 5, "etag": "b"}}
        with self.assertRaises(RuntimeError):
            publish_to_r2(self.store, out_dir=self.root, r2_client=fake_r2, lang="fr")
        fake_r2.delete_objects.assert_not_called()
        fake_r2.delete_object.assert_not_called()
        fake_r2.put_bytes.assert_not_called()


class TestPerformanceOptimizations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = BirdfyStore(self.root / "birdfy.db")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.store.close)

    def test_sync_uses_incremental_watermark_caches_taxonomy_and_supports_full_flag(self) -> None:
        old_ev = _bird_event("e1", BASE_ALERT_MS, "Great Tit")
        new_ev = _bird_event("e2", BASE_ALERT_MS + 60_000, "Great Tit")
        client = mock.MagicMock(default_region="eu")
        client.list_devices.return_value = [{"serialNumber": "SN1", "timezone": "UTC"}]
        client.fetch_species_translations.return_value = {"sp_gt": "Mésange charbonnière"}
        client.get_tag_list.return_value = [{"id": 10, "name": "Great Tit", "localizedKey": "sp_gt"}]

        iter_calls: list[int | None] = []
        def fake_iter(sn, region=None, start_time_ms=None, max_pages=200):
            iter_calls.append(start_time_ms)
            return iter([old_ev] if len(iter_calls) == 1 else [new_ev])
        client.iter_events.side_effect = fake_iter

        base_args = {
            "session": "unused",
            "db": str(self.root / "birdfy.db"),
            "out_dir": str(self.root),
            "lang": "fr",
            "lang_explicit": "fr",
            "max_pages": 50,
            "media": "none",
            "media_limit": None,
            "include_non_birds": False,
            "publish": False,
            "full": False,
        }

        with mock.patch.object(birdfy_cli, "BirdfyClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            birdfy_cli.cmd_sync(Namespace(**base_args))
            birdfy_cli.cmd_sync(Namespace(**base_args))
            birdfy_cli.cmd_sync(Namespace(**{**base_args, "full": True}))

        self.assertEqual(
            iter_calls,
            [None, BASE_ALERT_MS - birdfy_cli.INCREMENTAL_SYNC_OVERLAP_MS, None],
        )
        self.assertEqual(client.fetch_species_translations.call_count, 2)
        self.assertEqual(client.get_tag_list.call_count, 2)

    def test_iter_events_stops_when_page_passes_start_time_cutoff(self) -> None:
        from birdfy.client import BirdfyClient, save_session_file

        session_path = self.root / "session.json"
        save_session_file(session_path, {"userID": 1, "token": "t", "region": "eu"}, "udid-1")
        client = BirdfyClient(session_path)
        self.addCleanup(client.close)

        pages = [
            {
                "events": [
                    {"alarmId": "a3", "alertTime": BASE_ALERT_MS + 2000},
                    {"alarmId": "a2", "alertTime": BASE_ALERT_MS + 1000},
                    {"alarmId": "a1", "alertTime": BASE_ALERT_MS - 1000},
                ],
                "startKey": "page2",
            },
            {
                "events": [{"alarmId": "a0", "alertTime": BASE_ALERT_MS - 2000}],
                "startKey": None,
            },
        ]
        with mock.patch.object(client, "_raw_request", side_effect=pages) as raw_req:
            got = list(client.iter_events("SN1", start_time_ms=BASE_ALERT_MS))

        self.assertEqual([e["alarmId"] for e in got], ["a3", "a2"])
        self.assertEqual(raw_req.call_count, 1)

    def test_sync_media_skips_expired_unavailable_media_on_repeat_runs_but_retries_fresh(self) -> None:
        from birdfy.media import MEDIA_EXPIRE_GRACE_MS, sync_media

        now_ms = BASE_ALERT_MS + 40 * 86400 * 1000
        old_ev = _bird_event("old1", BASE_ALERT_MS, "Great Tit")
        old_ev["pic"] = "bucket/old.jpg"
        fresh_ev = _bird_event("fresh1", now_ms - 60_000, "Great Tit")
        fresh_ev["pic"] = "bucket/fresh.jpg"
        self.store.upsert_events("SN1", [old_ev, fresh_ev], tz_name="UTC")

        client = mock.MagicMock()
        client.get_download_links.side_effect = lambda items: [
            {"alarmId": it["alarmId"], "picList": [], "videoFileList": []} for it in items
        ]

        sync_media(client, self.store, out_dir=self.root, media_types=("pic",), now_ms=now_ms)
        first_requested = [it["alarmId"] for it in client.get_download_links.call_args.args[0]]
        self.assertEqual(set(first_requested), {"old1", "fresh1"})

        client.get_download_links.reset_mock()
        sync_media(client, self.store, out_dir=self.root, media_types=("pic",), now_ms=now_ms + 60_000)
        second_requested = [it["alarmId"] for it in client.get_download_links.call_args.args[0]]
        self.assertEqual(second_requested, ["fresh1"])

        client.get_download_links.reset_mock()
        sync_media(
            client,
            self.store,
            out_dir=self.root,
            media_types=("pic",),
            retry_unavailable=True,
            now_ms=now_ms + MEDIA_EXPIRE_GRACE_MS,
        )
        retried = [it["alarmId"] for it in client.get_download_links.call_args.args[0]]
        self.assertEqual(set(retried), {"old1", "fresh1"})

    def test_dashboard_visits_backfills_and_reuses_precomputed_bird_box_and_filters_by_date(self) -> None:
        recent_ms = BASE_ALERT_MS
        old_ms = int(datetime(2026, 8, 1, 10, tzinfo=timezone.utc).timestamp() * 1000)
        self.store.upsert_events(
            "SN1",
            [_bird_event("recent", recent_ms, "Great Tit"), _bird_event("old", old_ms, "Great Tit")],
            tz_name="UTC",
        )
        self.store.conn.execute("UPDATE events SET bird_box_json = NULL")
        self.store.conn.commit()

        visits_first = self.store.dashboard_visits(lang="en")
        self.assertEqual(len(visits_first), 2)
        self.assertEqual(visits_first[0]["box"], {"x": 0.2, "y": 0.3, "w": 0.3, "h": 0.4, "steady": False})

        with mock.patch("birdfy.store.first_frame_bird_box") as parse_box:
            visits_recent = self.store.dashboard_visits(lang="en", since_date="2026-12-01")
        parse_box.assert_not_called()
        self.assertEqual(len(visits_recent), 1)
        self.assertEqual(visits_recent[0]["box"], visits_first[0]["box"])

    def test_http_pool_reuses_keepalive_connections_and_r2_batch_deletes_xml_with_md5(self) -> None:
        import http.server
        import socketserver
        import threading
        import xml.etree.ElementTree as ET
        from birdfy.http_pool import HTTPPool
        from birdfy.publish import R2Client

        state = {"conns": 0, "requests": 0, "deleted": [], "md5_ok": False, "fail_next_delete": False}

        class KeepAliveServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

            def process_request_thread(self, request, client_address):
                state["conns"] += 1
                super().process_request_thread(request, client_address)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                state["requests"] += 1
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                import hashlib

                state["requests"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                expected_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
                state["md5_ok"] = self.headers.get("Content-MD5") == expected_md5
                root = ET.fromstring(body)
                for key_el in root.findall(".//Key"):
                    if key_el.text:
                        state["deleted"].append(key_el.text)
                if state["fail_next_delete"]:
                    resp = (
                        b'<?xml version="1.0" encoding="UTF-8"?>'
                        b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        b"<Error><Key>bad</Key><Code>AccessDenied</Code><Message>denied</Message></Error>"
                        b"</DeleteResult>"
                    )
                else:
                    resp = b'<?xml version="1.0" encoding="UTF-8"?><DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>'
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(resp)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(resp)

        srv = KeepAliveServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        pool = HTTPPool()
        self.addCleanup(pool.close)
        for _ in range(5):
            self.assertEqual(pool.request("GET", f"{base}/ping"), b"ok")
        self.assertEqual(state["requests"], 5)
        self.assertEqual(state["conns"], 1)

        r2 = R2Client(endpoint=base, bucket="b", access_key_id="AKIA", secret_access_key="SECRET")
        self.addCleanup(r2.close)
        r2.delete_objects(["thumbs/a.jpg", "media/2026-12-16/steller's_jay.mp4"])
        self.assertTrue(state["md5_ok"])
        self.assertEqual(state["deleted"], ["thumbs/a.jpg", "media/2026-12-16/steller's_jay.mp4"])
        self.assertEqual(state["requests"], 6)

        state["fail_next_delete"] = True
        with self.assertRaises(RuntimeError):
            r2.delete_objects(["bad"])

    def test_http_pool_rejects_unhandled_3xx_cross_origin_307_and_post_replay(self) -> None:
        import http.server
        import socketserver
        import threading
        import urllib.error
        from birdfy.http_pool import HTTPPool

        hits: list[tuple[str, str]] = []
        second_origin_hits: list[bytes] = []

        class TargetHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, fmt, *args): pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                second_origin_hits.append(self.rfile.read(length))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        target_srv = http.server.HTTPServer(("127.0.0.1", 0), TargetHandler)
        t_target = threading.Thread(target=target_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_target.start()
        self.addCleanup(target_srv.server_close)
        self.addCleanup(target_srv.shutdown)
        target_url = f"http://127.0.0.1:{target_srv.server_address[1]}/steal"

        class PrimaryHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, fmt, *args): pass
            def do_GET(self):
                hits.append(("GET", self.path))
                if self.path == "/noloc":
                    self.send_response(302)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    self.wfile.write(b"ok")
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                hits.append(("POST", self.path))
                if self.path == "/redir307":
                    self.send_response(307)
                    self.send_header("Location", target_url)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/drop":
                    self.close_connection = True

        srv = socketserver.ThreadingMixIn
        class PrimaryServer(srv, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        primary = PrimaryServer(("127.0.0.1", 0), PrimaryHandler)
        t_primary = threading.Thread(target=primary.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_primary.start()
        self.addCleanup(primary.server_close)
        self.addCleanup(primary.shutdown)
        base = f"http://127.0.0.1:{primary.server_address[1]}"

        pool = HTTPPool()
        self.addCleanup(pool.close)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            pool.request("GET", f"{base}/noloc")
        self.assertEqual(ctx.exception.code, 302)
        ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx307:
            pool.request("POST", f"{base}/redir307", body=b"secret")
        self.assertEqual(ctx307.exception.code, 307)
        ctx307.exception.close()
        self.assertEqual(second_origin_hits, [])

        self.assertEqual(pool.request("GET", f"{base}/warm"), b"ok")
        with self.assertRaises(urllib.error.URLError):
            pool.request("POST", f"{base}/drop", body=b"once")
        self.assertEqual(hits.count(("POST", "/drop")), 1)

    def test_capped_sync_does_not_skip_older_pages_and_media_replacement_clears_exclusion(self) -> None:
        from birdfy.media import sync_media

        client = mock.MagicMock(default_region="eu")
        client.list_devices.return_value = [{"serialNumber": "SN1", "timezone": "UTC"}]
        client.fetch_species_translations.return_value = {"sp_gt": "Mésange"}
        client.get_tag_list.return_value = [{"id": 10, "name": "Great Tit", "localizedKey": "sp_gt"}]

        iter_starts: list[int | None] = []
        def fake_iter(sn, region=None, start_time_ms=None, max_pages=200):
            iter_starts.append(start_time_ms)
            client.last_iter_truncated = max_pages == 1
            return iter([_bird_event("e1", BASE_ALERT_MS, "Great Tit")])
        client.iter_events.side_effect = fake_iter

        base_args = {
            "session": "unused",
            "db": str(self.root / "birdfy.db"),
            "out_dir": str(self.root),
            "lang": "fr",
            "lang_explicit": "fr",
            "media": "none",
            "media_limit": None,
            "include_non_birds": False,
            "publish": False,
            "full": False,
        }
        with mock.patch.object(birdfy_cli, "BirdfyClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            birdfy_cli.cmd_sync(Namespace(**base_args, max_pages=1))
            birdfy_cli.cmd_sync(Namespace(**base_args, max_pages=200))
            birdfy_cli.cmd_sync(Namespace(**base_args, max_pages=200))

        self.assertEqual(iter_starts, [None, None, BASE_ALERT_MS - birdfy_cli.INCREMENTAL_SYNC_OVERLAP_MS])

        now_ms = BASE_ALERT_MS + 40 * 86400 * 1000
        ev = _bird_event("m1", BASE_ALERT_MS, "Great Tit")
        ev["pic"] = "bucket/gone.jpg"
        self.store.upsert_events("SN1", [ev], tz_name="UTC")

        mclient = mock.MagicMock()
        mclient.get_download_links.return_value = [{"alarmId": "m1", "videoFileList": []}]
        sync_media(mclient, self.store, out_dir=self.root, media_types=("pic",), now_ms=now_ms)
        mclient.get_download_links.reset_mock()
        mclient.get_download_links.return_value = [{"alarmId": "m1", "picList": []}]
        sync_media(mclient, self.store, out_dir=self.root, media_types=("pic",), now_ms=now_ms)
        self.assertEqual(mclient.get_download_links.call_count, 1)

        ev["pic"] = "bucket/replaced.jpg"
        self.store.upsert_events("SN1", [ev], tz_name="UTC")
        mclient.get_download_links.reset_mock()
        sync_media(mclient, self.store, out_dir=self.root, media_types=("pic",), now_ms=now_ms)
        self.assertEqual(mclient.get_download_links.call_count, 1)

    def test_capped_incremental_sync_clears_backfill_and_lang_switch_avoids_species_split(self) -> None:
        client = mock.MagicMock(default_region="eu")
        client.list_devices.return_value = [{"serialNumber": "SN1", "timezone": "UTC"}]
        client.get_tag_list.return_value = [{"id": 10, "name": "Great Tit", "localizedKey": "sp_gt"}]

        iter_starts: list[int | None] = []
        def fake_iter(sn, region=None, start_time_ms=None, max_pages=200):
            iter_starts.append(start_time_ms)
            client.last_iter_truncated = max_pages == 1
            return iter([_bird_event(f"e{len(iter_starts)}", BASE_ALERT_MS + len(iter_starts) * 60_000, "Great Tit")])
        client.iter_events.side_effect = fake_iter
        client.fetch_species_translations.side_effect = lambda lang: (
            {"sp_gt": "Mésange charbonnière"} if lang == "fr" else {"sp_gt": "Great Tit"}
        )

        base_args = {
            "session": "unused",
            "db": str(self.root / "birdfy.db"),
            "out_dir": str(self.root),
            "media": "none",
            "media_limit": None,
            "include_non_birds": False,
            "publish": False,
            "full": False,
        }
        with mock.patch.object(birdfy_cli, "BirdfyClient", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            birdfy_cli.cmd_sync(Namespace(**base_args, lang="en", lang_explicit="en", max_pages=200))
            birdfy_cli.cmd_sync(Namespace(**base_args, lang="fr", lang_explicit="fr", max_pages=1))
            birdfy_cli.cmd_sync(Namespace(**base_args, lang="en", lang_explicit="en", max_pages=200))

        self.assertEqual(iter_starts[0], None)
        self.assertIsNotNone(iter_starts[1])
        self.assertEqual(iter_starts[2], None)

        check_store = BirdfyStore(self.root / "birdfy.db")
        self.addCleanup(check_store.close)
        en_species = [row["species_local"] for row in check_store.summary_stats(lang="en")["by_species"] if row["is_bird"]]
        fr_species = [row["species_local"] for row in check_store.summary_stats(lang="fr")["by_species"] if row["is_bird"]]
        self.assertEqual(en_species, ["Great Tit"])
        self.assertEqual(fr_species, ["Mésange charbonnière"])


if __name__ == "__main__":
    unittest.main()
