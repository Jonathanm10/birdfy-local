from __future__ import annotations

import base64
import json
import struct
import tempfile
import unittest
from pathlib import Path

from birdfy.client import _XXTEA_DELTA, _to_bytes, _to_uint32_list, sign_nvs1, xxtea_decrypt_b64
from birdfy.dashboard import build_dashboard_html
from birdfy.store import BirdfyStore, parse_event_ai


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


if __name__ == "__main__":
    unittest.main()
