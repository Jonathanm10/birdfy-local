from __future__ import annotations

import csv
import json
import math
import sqlite3
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS devices (
    serial_number TEXT PRIMARY KEY,
    device_id INTEGER,
    device_name TEXT,
    product_code TEXT,
    region TEXT,
    timezone TEXT,
    firmware TEXT,
    raw_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS species_taxonomy (
    name_en TEXT PRIMARY KEY,
    tag_id INTEGER,
    tag_key TEXT,
    localized_key TEXT,
    name_local TEXT,
    wiki_url TEXT,
    cover_url TEXT
);

CREATE TABLE IF NOT EXISTS events (
    serial_number TEXT NOT NULL,
    alarm_id TEXT NOT NULL,
    alert_time_ms INTEGER NOT NULL,
    alert_iso_local TEXT NOT NULL,
    local_date TEXT NOT NULL,
    local_hour INTEGER NOT NULL,
    local_weekday INTEGER NOT NULL,
    event_type INTEGER,
    is_bird INTEGER NOT NULL DEFAULT 0,
    primary_species_en TEXT,
    primary_species_local TEXT,
    all_species_json TEXT,
    max_confidence REAL,
    avg_confidence REAL,
    track_count INTEGER NOT NULL DEFAULT 0,
    frame_count INTEGER NOT NULL DEFAULT 0,
    ai_status TEXT,
    video_mode TEXT,
    pic_key TEXT,
    record_dir TEXT,
    record_url TEXT,
    ai_record_dir TEXT,
    local_pic_path TEXT,
    local_thumb_path TEXT,
    local_video_path TEXT,
    media_unavailable TEXT,
    bird_box_json TEXT,
    candidates_json TEXT,
    raw_json TEXT NOT NULL,
    PRIMARY KEY (serial_number, alarm_id)
);

CREATE TABLE IF NOT EXISTS sync_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS species_names (
    name_en TEXT NOT NULL,
    lang TEXT NOT NULL,
    name_local TEXT NOT NULL,
    PRIMARY KEY (name_en, lang)
);

CREATE TABLE IF NOT EXISTS event_species (
    serial_number TEXT NOT NULL,
    alarm_id TEXT NOT NULL,
    species_en TEXT NOT NULL,
    species_local TEXT NOT NULL,
    category TEXT NOT NULL,
    max_confidence REAL,
    frame_hits INTEGER NOT NULL DEFAULT 0,
    track_ids_json TEXT,
    PRIMARY KEY (serial_number, alarm_id, species_en)
);

CREATE INDEX IF NOT EXISTS idx_events_time ON events (alert_time_ms DESC);
CREATE INDEX IF NOT EXISTS idx_events_sn_time ON events (serial_number, alert_time_ms DESC);
CREATE INDEX IF NOT EXISTS idx_events_date ON events (local_date);
CREATE INDEX IF NOT EXISTS idx_events_species ON events (primary_species_en);
"""

GENERIC_FALLBACKS: dict[str, dict[str, str]] = {
    "fr": {
        "Bird": "Oiseau non identifié",
        "Birds": "Oiseaux",
        "Squirrel": "Écureuil",
        "Person": "Personne",
        "Cat": "Chat",
        "Dog": "Chien",
    },
    "en": {
        "Bird": "Unidentified Bird",
        "Birds": "Birds",
        "Squirrel": "Squirrel",
        "Person": "Person",
        "Cat": "Cat",
        "Dog": "Dog",
    },
}

NON_BIRD_LABEL = {
    "fr": "Mouvement sans oiseau",
    "en": "Motion (no bird)",
}


def _event_description(raw_event: dict[str, Any]) -> dict[str, Any]:
    raw_desc = raw_event.get("description")
    if isinstance(raw_desc, str) and raw_desc.strip():
        try:
            desc = json.loads(raw_desc)
        except json.JSONDecodeError:
            return {}
        return desc if isinstance(desc, dict) else {}
    return raw_desc if isinstance(raw_desc, dict) else {}


def parse_event_ai(raw_event: dict[str, Any]) -> dict[str, Any]:
    """Extract normalized AI detection metadata from a Birdfy event payload."""
    desc = _event_description(raw_event)

    ai_labels = desc.get("aiLabels")
    if not isinstance(ai_labels, dict):
        ai_labels = {}

    species_stats: dict[str, dict[str, Any]] = {}
    all_tracks: set[str] = set()
    all_confidences: list[float] = []
    is_bird = False

    for _ts_key, frame_groups in ai_labels.items():
        if not isinstance(frame_groups, list):
            continue
        for group in frame_groups:
            if not isinstance(group, dict):
                continue
            category = str(group.get("name") or "unknown").lower()
            objects = group.get("objects") or []
            if category == "bird":
                is_bird = True
            if not objects and category == "bird":
                st = species_stats.setdefault(
                    "Bird",
                    {"category": "bird", "confidences": [], "hits": 0, "tracks": set()},
                )
                st["hits"] += 1
                continue
            for obj in objects:
                if not isinstance(obj, dict):
                    continue
                sp = str(obj.get("desc") or "").strip()
                if not sp:
                    sp = "Bird" if category == "bird" else category.title()
                conf_raw = obj.get("confidence")
                conf = float(conf_raw) if isinstance(conf_raw, (int, float)) else None
                track = str(obj.get("track") or "").strip()
                if track:
                    all_tracks.add(track)
                if conf is not None:
                    all_confidences.append(conf)
                st = species_stats.setdefault(
                    sp,
                    {"category": category, "confidences": [], "hits": 0, "tracks": set()},
                )
                st["hits"] += 1
                if conf is not None:
                    st["confidences"].append(conf)
                if track:
                    st["tracks"].add(track)

    primary_species = None
    if species_stats:
        def rank_key(item: tuple[str, dict[str, Any]]) -> tuple[int, int, int, float]:
            name, st = item
            is_specific_bird = 1 if (st["category"] == "bird" and name.lower() != "bird") else 0
            is_any_bird = 1 if st["category"] == "bird" else 0
            max_c = max(st["confidences"]) if st["confidences"] else -1.0
            return (is_specific_bird, is_any_bird, st["hits"], max_c)

        primary_species = max(species_stats.items(), key=rank_key)[0]

    return {
        "desc": desc,
        "is_bird": is_bird,
        "primary_species": primary_species,
        "species_stats": species_stats,
        "max_confidence": max(all_confidences) if all_confidences else None,
        "avg_confidence": (sum(all_confidences) / len(all_confidences)) if all_confidences else None,
        "track_count": len(all_tracks) if all_tracks else (1 if is_bird else 0),
        "frame_count": len(ai_labels),
    }


STEADY_MAX_SHIFT = 0.12
# Camera boxes touching the frame edge can sum to a hair over 1 in floating point.
_BOX_EDGE_TOLERANCE = 1e-6


def _bird_boxes(frame_groups: Any) -> list[dict[str, Any]]:
    if not isinstance(frame_groups, list):
        return []
    boxes = []
    for group in frame_groups:
        if not isinstance(group, dict) or str(group.get("name") or "").lower() != "bird":
            continue
        objects = group.get("objects")
        for obj in objects if isinstance(objects, list) else []:
            if not isinstance(obj, dict):
                continue
            edges = [obj.get(k) for k in ("left", "top", "width", "height")]
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in edges):
                continue
            x, y, w, h = edges
            if x >= 0 and y >= 0 and w > 0 and h > 0 and x + w <= 1 + _BOX_EDGE_TOLERANCE and y + h <= 1 + _BOX_EDGE_TOLERANCE:
                boxes.append({"x": x, "y": y, "w": w, "h": h, "desc": obj.get("desc"), "track": obj.get("track")})
    return boxes


def first_frame_bird_box_from_desc(desc: dict[str, Any], species_en: str | None) -> dict[str, Any] | None:
    """Box of the bird in the saved photo, which is the event's first labelled frame, as fractions of the frame.

    `steady` means the same track stayed near its initial position in the next sighting.
    """
    labels = desc.get("aiLabels") if isinstance(desc, dict) else None
    if not isinstance(labels, dict):
        return None
    try:
        ordered = sorted(labels.items(), key=lambda kv: float(kv[0]))
    except ValueError:
        return None
    frames = (_bird_boxes(groups) for _, groups in ordered)
    first = next(frames, [])
    if not first:
        return None
    named = [b for b in first if b["desc"] == species_en] or first
    bird = max(named, key=lambda b: b["w"] * b["h"])

    def centre(box: dict[str, Any]) -> tuple[float, float]:
        return box["x"] + box["w"] / 2, box["y"] + box["h"] / 2

    later = next((b for frame in frames for b in frame if bird["track"] is not None and b["track"] == bird["track"]), None)
    return {
        **{k: round(bird[k], 4) for k in ("x", "y", "w", "h")},
        "steady": later is not None and math.dist(centre(bird), centre(later)) < STEADY_MAX_SHIFT,
    }


def first_frame_bird_box(raw_json: str, species_en: str | None) -> dict[str, Any] | None:
    """Box of the bird in the saved photo, which is the event's first labelled frame, as fractions of the frame.

    `steady` means the same track stayed near its initial position in the next sighting.
    """
    try:
        raw_event = json.loads(raw_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(raw_event, dict):
        return None
    return first_frame_bird_box_from_desc(_event_description(raw_event), species_en)


def _resolve_tz(tz_name: str | None):
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone.utc


class BirdfyStore:
    def __init__(self, db_path: str | Path = "data/birdfy.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        # Backwards-compatible migrations for DBs created with earlier column names
        ev_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(events)").fetchall()}
        for col in ("local_pic_path", "local_thumb_path", "local_video_path", "primary_species_local", "media_unavailable", "bird_box_json"):
            if col not in ev_cols:
                self.conn.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
        if "primary_species_fr" in ev_cols:
            self.conn.execute(
                "UPDATE events SET primary_species_local = COALESCE(primary_species_local, primary_species_fr)"
            )

        tax_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(species_taxonomy)").fetchall()}
        if "name_local" not in tax_cols:
            self.conn.execute("ALTER TABLE species_taxonomy ADD COLUMN name_local TEXT")
            if "name_fr" in tax_cols:
                self.conn.execute("UPDATE species_taxonomy SET name_local = COALESCE(name_local, name_fr)")

        es_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(event_species)").fetchall()}
        if "species_fr" in es_cols:
            self.conn.executescript(
                """
                DROP TABLE event_species;
                CREATE TABLE event_species (
                    serial_number TEXT NOT NULL,
                    alarm_id TEXT NOT NULL,
                    species_en TEXT NOT NULL,
                    species_local TEXT NOT NULL,
                    category TEXT NOT NULL,
                    max_confidence REAL,
                    frame_hits INTEGER NOT NULL DEFAULT 0,
                    track_ids_json TEXT,
                    PRIMARY KEY (serial_number, alarm_id, species_en)
                );
                """
            )

    def close(self) -> None:
        self.conn.close()

    def update_event_media(
        self,
        serial_number: str,
        alarm_id: str,
        pic_path: str | None = None,
        thumb_path: str | None = None,
        video_path: str | None = None,
        media_unavailable: str | None = None,
        update_unavailable: bool = False,
        commit: bool = True,
    ) -> None:
        if update_unavailable:
            self.conn.execute(
                """
                UPDATE events SET
                    local_pic_path = COALESCE(?, local_pic_path),
                    local_thumb_path = COALESCE(?, local_thumb_path),
                    local_video_path = COALESCE(?, local_video_path),
                    media_unavailable = ?
                WHERE serial_number = ? AND alarm_id = ?
                """,
                (pic_path, thumb_path, video_path, media_unavailable, serial_number, alarm_id),
            )
        else:
            self.conn.execute(
                """
                UPDATE events SET
                    local_pic_path = COALESCE(?, local_pic_path),
                    local_thumb_path = COALESCE(?, local_thumb_path),
                    local_video_path = COALESCE(?, local_video_path)
                WHERE serial_number = ? AND alarm_id = ?
                """,
                (pic_path, thumb_path, video_path, serial_number, alarm_id),
            )
        if commit:
            self.conn.commit()

    def upsert_device(self, device: dict[str, Any]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT INTO devices (
                serial_number, device_id, device_name, product_code,
                region, timezone, firmware, raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(serial_number) DO UPDATE SET
                device_id=excluded.device_id,
                device_name=excluded.device_name,
                product_code=excluded.product_code,
                region=excluded.region,
                timezone=excluded.timezone,
                firmware=excluded.firmware,
                raw_json=excluded.raw_json,
                updated_at=excluded.updated_at
            """,
            (
                device["serialNumber"],
                device.get("deviceID"),
                device.get("deviceName"),
                device.get("productCode"),
                device.get("region"),
                device.get("timezone"),
                device.get("currentFirmware"),
                json.dumps(device, ensure_ascii=False),
                now_iso,
            ),
        )
        self.conn.commit()

    def upsert_taxonomy(
        self, tags: list[dict[str, Any]], translations: dict[str, str], lang: str = "en"
    ) -> int:
        fallbacks = GENERIC_FALLBACKS.get(lang, GENERIC_FALLBACKS["en"])
        rows = []
        count = 0
        for t in tags:
            name_en = str(t.get("name") or "").strip()
            if not name_en:
                continue
            loc_key = str(t.get("localizedKey") or "").strip()
            name_local = translations.get(loc_key) or fallbacks.get(name_en) or name_en
            rows.append(
                (
                    name_en,
                    t.get("id"),
                    t.get("key"),
                    loc_key,
                    name_local,
                    t.get("wikiUrl"),
                    t.get("cover_url") or t.get("coverUrl"),
                )
            )
            count += 1
        for en, loc in fallbacks.items():
            rows.append((en, None, None, None, loc, None, None))

        self.conn.executemany(
            """
            INSERT INTO species_taxonomy (
                name_en, tag_id, tag_key, localized_key, name_local, wiki_url, cover_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name_en) DO UPDATE SET
                tag_id=COALESCE(excluded.tag_id, species_taxonomy.tag_id),
                tag_key=COALESCE(excluded.tag_key, species_taxonomy.tag_key),
                localized_key=COALESCE(excluded.localized_key, species_taxonomy.localized_key),
                name_local=excluded.name_local,
                wiki_url=COALESCE(excluded.wiki_url, species_taxonomy.wiki_url),
                cover_url=COALESCE(excluded.cover_url, species_taxonomy.cover_url)
            """,
            rows,
        )
        name_rows = [(row[0], lang, row[4]) for row in rows if row[4]]
        if name_rows:
            self.conn.executemany(
                """
                INSERT INTO species_names (name_en, lang, name_local)
                VALUES (?, ?, ?)
                ON CONFLICT(name_en, lang) DO UPDATE SET name_local=excluded.name_local
                """,
                name_rows,
            )
        self.conn.execute(
            """
            UPDATE events
            SET primary_species_local = COALESCE(
                (SELECT name_local FROM species_taxonomy WHERE name_en = events.primary_species_en),
                primary_species_local
            )
            WHERE primary_species_en IS NOT NULL
            """
        )
        self.conn.execute(
            """
            UPDATE event_species
            SET species_local = COALESCE(
                (SELECT name_local FROM species_taxonomy WHERE name_en = event_species.species_en),
                species_local
            )
            """
        )
        if count > 0 and (lang == "en" or bool(translations)):
            self.conn.executemany(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [
                    ("taxonomy_lang", lang),
                    ("taxonomy_synced_at", str(int(time.time()))),
                ],
            )
        else:
            self.conn.execute("DELETE FROM sync_meta WHERE key IN ('taxonomy_lang', 'taxonomy_synced_at')")
        self.conn.commit()
        return count

    def taxonomy_is_fresh(
        self, lang: str = "en", max_age_seconds: int = 86400, now: float | None = None
    ) -> bool:
        meta = {
            row["key"]: row["value"]
            for row in self.conn.execute(
                "SELECT key, value FROM sync_meta WHERE key IN ('taxonomy_lang', 'taxonomy_synced_at')"
            ).fetchall()
        }
        if meta.get("taxonomy_lang") != lang:
            return False
        try:
            synced_at = float(meta["taxonomy_synced_at"])
        except (KeyError, ValueError):
            return False
        current = time.time() if now is None else now
        if current < synced_at or (current - synced_at) >= max_age_seconds:
            return False
        return self.conn.execute("SELECT 1 FROM species_taxonomy LIMIT 1").fetchone() is not None

    def get_species_lookup(self) -> dict[str, str]:
        cur = self.conn.execute("SELECT name_en, name_local FROM species_taxonomy")
        return {row["name_en"]: (row["name_local"] or row["name_en"]) for row in cur.fetchall()}

    def latest_event_time_ms(self, serial_number: str) -> int | None:
        row = self.conn.execute(
            "SELECT MAX(alert_time_ms) FROM events WHERE serial_number = ?",
            (serial_number,),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def device_backfill_complete(self, serial_number: str) -> bool:
        row = self.conn.execute(
            "SELECT value FROM sync_meta WHERE key = ?",
            (f"events_backfill_complete:{serial_number}",),
        ).fetchone()
        return bool(row and row["value"] == "1")

    def mark_device_backfill_complete(self, serial_number: str) -> None:
        self.conn.execute(
            "INSERT INTO sync_meta (key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET value='1'",
            (f"events_backfill_complete:{serial_number}",),
        )
        self.conn.commit()

    def clear_device_backfill_complete(self, serial_number: str) -> None:
        self.conn.execute(
            "DELETE FROM sync_meta WHERE key = ?",
            (f"events_backfill_complete:{serial_number}",),
        )
        self.conn.commit()

    def upsert_events(
        self, serial_number: str, events: list[dict[str, Any]], tz_name: str | None = None
    ) -> tuple[int, int]:
        tz = _resolve_tz(tz_name)
        sp_lookup = self.get_species_lookup()
        inserted_or_updated = 0
        bird_events = 0

        for ev in events:
            alarm_id = str(ev.get("alarmId") or "")
            alert_ms = int(ev.get("alertTime") or 0)
            if not alarm_id or not alert_ms:
                continue

            dt_local = datetime.fromtimestamp(alert_ms / 1000.0, tz=timezone.utc).astimezone(tz)
            parsed = parse_event_ai(ev)
            desc = parsed["desc"]
            primary_en = parsed["primary_species"]
            primary_local = sp_lookup.get(primary_en, primary_en) if primary_en else None
            species_list_en = list(parsed["species_stats"].keys())

            if parsed["is_bird"]:
                bird_events += 1

            bird_box_json = (
                json.dumps(first_frame_bird_box_from_desc(desc, primary_en), separators=(",", ":"))
                if parsed["is_bird"]
                else "null"
            )

            self.conn.execute(
                """
                INSERT INTO events (
                    serial_number, alarm_id, alert_time_ms, alert_iso_local,
                    local_date, local_hour, local_weekday, event_type, is_bird,
                    primary_species_en, primary_species_local, all_species_json,
                    max_confidence, avg_confidence, track_count, frame_count,
                    ai_status, video_mode, pic_key, record_dir, record_url,
                    ai_record_dir, bird_box_json, candidates_json, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(serial_number, alarm_id) DO UPDATE SET
                    alert_time_ms=excluded.alert_time_ms,
                    alert_iso_local=excluded.alert_iso_local,
                    local_date=excluded.local_date,
                    local_hour=excluded.local_hour,
                    local_weekday=excluded.local_weekday,
                    is_bird=excluded.is_bird,
                    primary_species_en=excluded.primary_species_en,
                    primary_species_local=excluded.primary_species_local,
                    all_species_json=excluded.all_species_json,
                    max_confidence=excluded.max_confidence,
                    avg_confidence=excluded.avg_confidence,
                    track_count=excluded.track_count,
                    frame_count=excluded.frame_count,
                    ai_status=excluded.ai_status,
                    video_mode=excluded.video_mode,
                    pic_key=excluded.pic_key,
                    record_dir=excluded.record_dir,
                    record_url=excluded.record_url,
                    ai_record_dir=excluded.ai_record_dir,
                    media_unavailable=CASE
                        WHEN events.pic_key IS NOT excluded.pic_key
                          OR events.record_dir IS NOT excluded.record_dir
                          OR events.record_url IS NOT excluded.record_url
                        THEN NULL
                        ELSE events.media_unavailable
                    END,
                    bird_box_json=excluded.bird_box_json,
                    candidates_json=excluded.candidates_json,
                    raw_json=excluded.raw_json
                """,
                (
                    serial_number,
                    alarm_id,
                    alert_ms,
                    dt_local.isoformat(timespec="seconds"),
                    dt_local.strftime("%Y-%m-%d"),
                    dt_local.hour,
                    dt_local.weekday(),
                    ev.get("type"),
                    1 if parsed["is_bird"] else 0,
                    primary_en,
                    primary_local,
                    json.dumps(species_list_en, ensure_ascii=False),
                    parsed["max_confidence"],
                    parsed["avg_confidence"],
                    parsed["track_count"],
                    parsed["frame_count"],
                    ev.get("aiRecognitionStatus"),
                    ev.get("videoMode"),
                    ev.get("pic"),
                    desc.get("recordDir"),
                    desc.get("recordUrl"),
                    desc.get("aiRecordDir"),
                    bird_box_json,
                    json.dumps(ev.get("candidates"), ensure_ascii=False)
                    if ev.get("candidates") is not None
                    else None,
                    json.dumps(ev, ensure_ascii=False),
                ),
            )

            self.conn.execute(
                "DELETE FROM event_species WHERE serial_number = ? AND alarm_id = ?",
                (serial_number, alarm_id),
            )
            for sp_en, st in parsed["species_stats"].items():
                sp_local = sp_lookup.get(sp_en, sp_en)
                max_c = max(st["confidences"]) if st["confidences"] else None
                self.conn.execute(
                    """
                    INSERT INTO event_species (
                        serial_number, alarm_id, species_en, species_local,
                        category, max_confidence, frame_hits, track_ids_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        serial_number,
                        alarm_id,
                        sp_en,
                        sp_local,
                        st["category"],
                        max_c,
                        st["hits"],
                        json.dumps(sorted(st["tracks"])),
                    ),
                )
            inserted_or_updated += 1

        self.conn.commit()
        return inserted_or_updated, bird_events

    def export_csv_and_json(self, out_dir: str | Path = "data") -> tuple[Path, Path]:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        rows = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT
                    serial_number, alarm_id, alert_time_ms, alert_iso_local,
                    local_date, local_hour, local_weekday, is_bird,
                    primary_species_en, primary_species_local, all_species_json,
                    max_confidence, avg_confidence, track_count, frame_count,
                    ai_status, video_mode, pic_key, record_dir, ai_record_dir,
                    local_pic_path, local_thumb_path, local_video_path
                FROM events
                ORDER BY alert_time_ms DESC
                """
            ).fetchall()
        ]

        json_path = out / "events.json"
        json_path.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

        csv_path = out / "events.csv"
        if rows:
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                writer.writeheader()
                writer.writerows(rows)
        else:
            csv_path.write_text("", encoding="utf-8")
        return csv_path, json_path

    def _species_label_sql(self, lang: str) -> tuple[str, str, tuple[Any, ...]]:
        if lang == "en":
            return "", "e.primary_species_en", ()
        tax_cols = {row["name"] for row in self.conn.execute("PRAGMA table_info(species_taxonomy)").fetchall()}
        preferred_french_name = "t.name_fr, " if lang == "fr" and "name_fr" in tax_cols else ""
        join_sql = (
            "LEFT JOIN species_names sn ON sn.name_en = e.primary_species_en AND sn.lang = ? "
            "LEFT JOIN species_taxonomy t ON t.name_en = e.primary_species_en"
        )
        expr_sql = f"COALESCE(sn.name_local, {preferred_french_name}NULLIF(t.name_local, t.name_en), e.primary_species_local, e.primary_species_en)"
        return join_sql, expr_sql, (lang,)

    def summary_stats(self, lang: str = "en") -> dict[str, Any]:
        non_bird_lbl = NON_BIRD_LABEL.get(lang, NON_BIRD_LABEL["en"])
        bird_fallback = GENERIC_FALLBACKS.get(lang, GENERIC_FALLBACKS["en"])["Bird"]
        join_sql, sp_expr, join_params = self._species_label_sql(lang)
        total_events = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        bird_events = self.conn.execute("SELECT COUNT(*) FROM events WHERE is_bird = 1").fetchone()[0]
        date_bounds = self.conn.execute(
            "SELECT MIN(local_date) AS first_date, MAX(local_date) AS last_date, COUNT(DISTINCT local_date) AS active_days FROM events"
        ).fetchone()

        by_species = [
            dict(r)
            for r in self.conn.execute(
                f"""
                SELECT
                    COALESCE(e.primary_species_en, ?) AS species_en,
                    CASE
                        WHEN e.is_bird = 0 THEN ?
                        WHEN {sp_expr} IS NULL OR {sp_expr} = 'Bird' THEN ?
                        ELSE {sp_expr}
                    END AS species_local,
                    e.is_bird,
                    COUNT(*) AS visits,
                    ROUND(AVG(e.max_confidence), 1) AS avg_conf,
                    MAX(e.max_confidence) AS best_conf,
                    MIN(e.local_date) AS first_seen,
                    MAX(e.local_date) AS last_seen
                FROM events e
                {join_sql}
                GROUP BY e.primary_species_en, species_local, e.is_bird
                ORDER BY e.is_bird DESC, visits DESC, species_local ASC
                """,
                (non_bird_lbl, non_bird_lbl, bird_fallback, *join_params),
            ).fetchall()
        ]

        by_day = [
            dict(r)
            for r in self.conn.execute(
                f"""
                SELECT
                    e.local_date,
                    COUNT(*) AS total,
                    SUM(CASE WHEN e.is_bird = 1 THEN 1 ELSE 0 END) AS birds,
                    CASE
                        WHEN e.is_bird = 0 THEN ?
                        WHEN {sp_expr} IS NULL OR {sp_expr} = 'Bird' THEN ?
                        ELSE {sp_expr}
                    END AS species_local
                FROM events e
                {join_sql}
                GROUP BY e.local_date, species_local
                ORDER BY e.local_date ASC
                """,
                (non_bird_lbl, bird_fallback, *join_params),
            ).fetchall()
        ]

        by_hour = [
            dict(r)
            for r in self.conn.execute(
                f"""
                SELECT
                    e.local_hour,
                    COUNT(*) AS total,
                    SUM(CASE WHEN e.is_bird = 1 THEN 1 ELSE 0 END) AS birds,
                    CASE
                        WHEN {sp_expr} IS NULL OR {sp_expr} = 'Bird' THEN ?
                        ELSE {sp_expr}
                    END AS species_local
                FROM events e
                {join_sql}
                WHERE e.is_bird = 1
                GROUP BY e.local_hour, species_local
                ORDER BY e.local_hour ASC
                """,
                (bird_fallback, *join_params),
            ).fetchall()
        ]

        recent = [
            dict(r)
            for r in self.conn.execute(
                f"""
                SELECT
                    e.alarm_id, e.alert_iso_local, e.local_date, e.local_hour,
                    CASE
                        WHEN e.is_bird = 0 THEN ?
                        WHEN {sp_expr} IS NULL OR {sp_expr} = 'Bird' THEN ?
                        ELSE {sp_expr}
                    END AS species_local,
                    COALESCE(e.primary_species_en, '') AS species_en,
                    e.is_bird, e.max_confidence, e.track_count, e.frame_count
                FROM events e
                {join_sql}
                ORDER BY e.alert_time_ms DESC
                LIMIT 12
                """,
                (non_bird_lbl, bird_fallback, *join_params),
            ).fetchall()
        ]

        avg_conf_row = self.conn.execute(
            "SELECT ROUND(AVG(max_confidence), 1) FROM events WHERE is_bird = 1 AND max_confidence IS NOT NULL"
        ).fetchone()
        multi_bird = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE is_bird = 1 AND track_count > 1"
        ).fetchone()[0]

        hour_totals: Counter[int] = Counter()
        for r in by_hour:
            hour_totals[int(r["local_hour"])] += int(r["birds"])
        peak_hour = hour_totals.most_common(1)[0] if hour_totals else None

        gallery_rows = self.conn.execute(
            f"""
            SELECT
                e.alarm_id, e.alert_iso_local, e.local_date, e.local_hour,
                CASE
                    WHEN {sp_expr} IS NULL OR {sp_expr} = 'Bird' THEN ?
                    ELSE {sp_expr}
                END AS species_local,
                COALESCE(e.primary_species_en, '') AS species_en,
                e.track_count, e.frame_count,
                e.local_thumb_path, e.local_pic_path, e.local_video_path
            FROM events e
            {join_sql}
            WHERE e.is_bird = 1 AND (e.local_thumb_path IS NOT NULL OR e.local_pic_path IS NOT NULL)
            ORDER BY e.alert_time_ms DESC
            LIMIT 48
            """,
            (bird_fallback, *join_params),
        ).fetchall()
        gallery = []
        for gr in gallery_rows:
            d = dict(gr)
            thumb = d["local_thumb_path"] or d["local_pic_path"]
            if thumb and Path(thumb).exists():
                d["thumb_path"] = thumb
                d["has_video"] = bool(d["local_video_path"] and Path(d["local_video_path"]).exists())
                gallery.append(d)

        photos_saved = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE local_pic_path IS NOT NULL"
        ).fetchone()[0]
        videos_saved = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE local_video_path IS NOT NULL"
        ).fetchone()[0]

        return {
            "total_events": total_events,
            "bird_events": bird_events,
            "non_bird_events": total_events - bird_events,
            "first_date": date_bounds["first_date"],
            "last_date": date_bounds["last_date"],
            "active_days": date_bounds["active_days"],
            "avg_confidence": avg_conf_row[0],
            "multi_bird_visits": multi_bird,
            "peak_hour": {"hour": peak_hour[0], "visits": peak_hour[1]} if peak_hour else None,
            "photos_saved": photos_saved,
            "videos_saved": videos_saved,
            "by_species": by_species,
            "by_day": by_day,
            "by_hour": by_hour,
            "recent": recent,
            "gallery": gallery,
        }

    def _backfill_missing_bird_boxes(self, since_date: str | None = None) -> dict[tuple[str, str], dict[str, Any] | None]:
        params: list[Any] = []
        date_clause = ""
        if since_date:
            date_clause = "AND local_date >= ?"
            params.append(since_date)
        rows = self.conn.execute(
            f"""
            SELECT serial_number, alarm_id, primary_species_en, raw_json
            FROM events
            WHERE is_bird = 1 AND bird_box_json IS NULL {date_clause}
            """,
            params,
        ).fetchall()
        if not rows:
            return {}
        computed: dict[tuple[str, str], dict[str, Any] | None] = {}
        updates: list[tuple[str, str, str]] = []
        for r in rows:
            box = first_frame_bird_box(r["raw_json"], r["primary_species_en"])
            key = (r["serial_number"], r["alarm_id"])
            computed[key] = box
            updates.append((json.dumps(box, separators=(",", ":")), r["serial_number"], r["alarm_id"]))
        try:
            self.conn.executemany(
                "UPDATE events SET bird_box_json = ? WHERE serial_number = ? AND alarm_id = ? AND bird_box_json IS NULL",
                updates,
            )
            self.conn.commit()
        except sqlite3.OperationalError:
            if self.conn.in_transaction:
                self.conn.rollback()
        return computed

    def dashboard_visits(self, lang: str = "en", since_date: str | None = None) -> list[dict[str, Any]]:
        """Every bird visit, newest first, with its saved media paths, for the dashboard's day view."""
        fallback = GENERIC_FALLBACKS.get(lang, GENERIC_FALLBACKS["en"])["Bird"]
        join_sql, sp_expr, join_params = self._species_label_sql(lang)
        params: list[Any] = list(join_params)
        date_clause = ""
        if since_date:
            date_clause = "AND e.local_date >= ?"
            params.append(since_date)
        rows = self.conn.execute(
            f"""
            SELECT
                e.serial_number, e.alarm_id,
                e.local_date,
                substr(e.alert_iso_local, 12, 5) AS local_time,
                {sp_expr} AS species,
                e.primary_species_en, e.bird_box_json,
                e.local_thumb_path, e.local_pic_path, e.local_video_path
            FROM events e
            {join_sql}
            WHERE e.is_bird = 1 {date_clause}
            ORDER BY e.alert_time_ms DESC, e.alarm_id DESC
            """,
            params,
        ).fetchall()

        backfilled: dict[tuple[str, str], dict[str, Any] | None] | None = None
        labels = {"Bird": fallback}
        visits = []
        for r in rows:
            species_id = r["primary_species_en"] or "Bird"
            if lang != "en" and r["species"] and r["species"] != species_id:
                labels.setdefault(species_id, r["species"])
            raw_box = r["bird_box_json"]
            if raw_box is None:
                if backfilled is None:
                    backfilled = self._backfill_missing_bird_boxes(since_date=since_date)
                box = backfilled.get((r["serial_number"], r["alarm_id"]))
            elif raw_box == "null":
                box = None
            else:
                box = json.loads(raw_box)
            visits.append({
                "date": r["local_date"],
                "time": r["local_time"],
                "species_id": species_id,
                "box": box,
                "thumb_path": r["local_thumb_path"],
                "pic_path": r["local_pic_path"],
                "video_path": r["local_video_path"],
            })
        for visit in visits:
            visit["species"] = labels.get(visit["species_id"], visit["species_id"])
        return visits
