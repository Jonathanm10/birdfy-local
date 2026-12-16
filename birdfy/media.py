from __future__ import annotations

import shutil
import subprocess
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from birdfy.client import BirdfyClient
from birdfy.http_pool import HTTPPool
from birdfy.store import BirdfyStore

MEDIA_EXPIRE_GRACE_MS = 24 * 60 * 60 * 1000


def _download_atomic(url: str, dest: Path, http_pool: HTTPPool | None = None) -> tuple[bool, bool]:
    """Download URL atomically. Returns (ok, permanently_missing)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    owns_pool = http_pool is None
    pool = HTTPPool() if owns_pool else http_pool
    try:
        with tmp.open("wb") as out:
            pool.download_to_file(
                url,
                out,
                headers={"user-agent": "Mozilla/5.0"},
                timeout=45,
            )
        if tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            return False, False
        tmp.replace(dest)
        return True, False
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        tmp.unlink(missing_ok=True)
        return False, code in (404, 410)
    except Exception:
        tmp.unlink(missing_ok=True)
        return False, False
    finally:
        if owns_pool:
            pool.close()


def _make_thumbnail(src_pic: Path, thumb_dest: Path, max_dim: int = 420) -> Path | None:
    if not src_pic.exists():
        return None
    thumb_dest.parent.mkdir(parents=True, exist_ok=True)
    if thumb_dest.exists() and thumb_dest.stat().st_size > 0:
        return thumb_dest
    sips = shutil.which("sips")
    if sips:
        tmp = thumb_dest.with_suffix(".tmp.jpg")
        try:
            res = subprocess.run(
                [sips, "-Z", str(max_dim), "-s", "format", "jpeg", "-s", "formatOptions", "78", str(src_pic), "--out", str(tmp)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=15,
            )
            if res.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
                tmp.replace(thumb_dest)
                return thumb_dest
        finally:
            tmp.unlink(missing_ok=True)
    shutil.copy2(src_pic, thumb_dest)
    return thumb_dest


def _existing_path(recorded: str | None, fallback: Path) -> Path | None:
    if recorded:
        candidate = Path(recorded)
        if candidate.exists():
            return candidate
    if fallback.exists():
        return fallback
    return None


def _parse_unavailable(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {g.strip() for g in raw.split(",") if g.strip()}


def sync_media(
    client: BirdfyClient,
    store: BirdfyStore,
    out_dir: str | Path = "data",
    media_types: tuple[str, ...] = ("pic", "video"),
    birds_only: bool = True,
    limit: int | None = None,
    max_workers: int = 6,
    retry_unavailable: bool = False,
    now_ms: int | None = None,
) -> dict[str, int]:
    """Incrementally download missing photos/videos and generate thumbnails."""
    out = Path(out_dir).resolve()
    media_dir = out / "media"
    thumbs_dir = out / "thumbs"
    media_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    want_pic = "pic" in media_types
    want_vid = "video" in media_types
    if not want_pic and not want_vid:
        return {"photos_downloaded": 0, "videos_downloaded": 0, "thumbs_generated": 0, "skipped": 0}

    where = "WHERE is_bird = 1" if birds_only else ""
    limit_sql = f"LIMIT {int(limit)}" if limit else ""
    rows = store.conn.execute(
        f"""
        SELECT serial_number, alarm_id, alert_time_ms, local_date, primary_species_en,
               pic_key, record_dir, record_url, ai_record_dir,
               local_pic_path, local_thumb_path, local_video_path, media_unavailable
        FROM events
        {where}
        ORDER BY alert_time_ms DESC
        {limit_sql}
        """
    ).fetchall()

    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    need_fetch: list[dict[str, Any]] = []
    need_thumbs: list[tuple[str, str, Path, Path]] = []
    thumbs_generated = 0
    skipped = 0
    db_dirty = False

    for r in rows:
        alarm_id = r["alarm_id"]
        slug = (r["primary_species_en"] or "motion").lower().replace(" ", "_")
        day_dir = media_dir / r["local_date"]
        expected_pic = day_dir / f"{alarm_id}_{slug}.jpg"
        expected_vid = day_dir / f"{alarm_id}_{slug}.mp4"
        expected_thumb = thumbs_dir / f"{alarm_id}.jpg"

        pic_path = _existing_path(r["local_pic_path"], expected_pic)
        vid_path = _existing_path(r["local_video_path"], expected_vid)
        thumb_path = Path(r["local_thumb_path"]) if (r["local_thumb_path"] and Path(r["local_thumb_path"]).exists()) else None

        if pic_path and not thumb_path:
            need_thumbs.append((r["serial_number"], alarm_id, pic_path, expected_thumb))

        if (pic_path and str(pic_path) != r["local_pic_path"]) or (thumb_path and str(thumb_path) != r["local_thumb_path"]) or (vid_path and str(vid_path) != r["local_video_path"]):
            store.update_event_media(
                r["serial_number"],
                alarm_id,
                pic_path=str(pic_path) if pic_path else None,
                thumb_path=str(thumb_path) if thumb_path else None,
                video_path=str(vid_path) if vid_path else None,
                commit=False,
            )
            db_dirty = True

        unavailable = set() if retry_unavailable else _parse_unavailable(r["media_unavailable"])
        missing_groups: list[str] = []
        if want_pic and not pic_path and r["pic_key"] and "pic" not in unavailable:
            missing_groups.append("pic")
        if want_vid and not vid_path and (r["record_dir"] or r["record_url"]) and "video" not in unavailable:
            missing_groups.append("video")

        if missing_groups:
            need_fetch.append(
                {
                    "row": r,
                    "groups": missing_groups,
                    "unavailable": _parse_unavailable(r["media_unavailable"]),
                    "pic_dest": expected_pic,
                    "vid_dest": expected_vid,
                    "thumb_dest": expected_thumb,
                }
            )
        else:
            skipped += 1

    if need_thumbs:
        thumb_updates: list[tuple[str, str, str]] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            thumb_futs = {
                pool.submit(_make_thumbnail, src_pic, dst_thumb): (sn, aid)
                for sn, aid, src_pic, dst_thumb in need_thumbs
            }
            for fut in as_completed(thumb_futs):
                sn, aid = thumb_futs[fut]
                made = fut.result()
                if made:
                    thumbs_generated += 1
                    thumb_updates.append((sn, aid, str(made)))
        for sn, aid, made_str in thumb_updates:
            store.update_event_media(sn, aid, thumb_path=made_str, commit=False)
            db_dirty = True

    if db_dirty:
        store.conn.commit()
        db_dirty = False

    if not need_fetch:
        return {
            "photos_downloaded": 0,
            "videos_downloaded": 0,
            "thumbs_generated": thumbs_generated,
            "skipped": skipped,
        }

    # Request signed download links in batches of 20
    links_by_id: dict[str, dict[str, Any]] = {}
    for i in range(0, len(need_fetch), 20):
        batch = need_fetch[i : i + 20]
        req_items = [
            {
                "serialnumber": item["row"]["serial_number"],
                "alarmId": item["row"]["alarm_id"],
                "dataGroup": item["groups"],
                "recordDir": item["row"]["record_dir"],
                "recordUrl": item["row"]["record_url"],
                "pic": item["row"]["pic_key"],
                "aiRecordDir": item["row"]["ai_record_dir"],
            }
            for item in batch
        ]
        for res in client.get_download_links(req_items):
            links_by_id[str(res.get("alarmId"))] = res

    media_pool = HTTPPool()

    def _worker(item: dict[str, Any]) -> tuple[str, str, str | None, str | None, str | None, set[str], set[str], int, int, int]:
        r = item["row"]
        alarm_id = r["alarm_id"]
        has_response = alarm_id in links_by_id
        link_info = links_by_id.get(alarm_id, {})
        is_past_grace = (current_ms - int(r["alert_time_ms"])) >= MEDIA_EXPIRE_GRACE_MS
        pic_out: str | None = None
        thumb_out: str | None = None
        vid_out: str | None = None
        newly_unavailable: set[str] = set()
        resolved_groups: set[str] = set()
        p_cnt = v_cnt = t_cnt = 0

        if "pic" in item["groups"]:
            pics = link_info.get("picList") or []
            if pics:
                ok, gone = _download_atomic(pics[0], item["pic_dest"], http_pool=media_pool)
                if ok:
                    pic_out = str(item["pic_dest"])
                    resolved_groups.add("pic")
                    p_cnt = 1
                    made = _make_thumbnail(item["pic_dest"], item["thumb_dest"])
                    if made:
                        thumb_out = str(made)
                        t_cnt = 1
                elif gone and is_past_grace:
                    newly_unavailable.add("pic")
            elif has_response and "picList" in link_info and is_past_grace:
                newly_unavailable.add("pic")

        if "video" in item["groups"]:
            vids = link_info.get("videoFileList") or []
            if vids:
                ok, gone = _download_atomic(vids[0], item["vid_dest"], http_pool=media_pool)
                if ok:
                    vid_out = str(item["vid_dest"])
                    resolved_groups.add("video")
                    v_cnt = 1
                elif gone and is_past_grace:
                    newly_unavailable.add("video")
            elif has_response and "videoFileList" in link_info and is_past_grace:
                newly_unavailable.add("video")

        return r["serial_number"], alarm_id, pic_out, thumb_out, vid_out, newly_unavailable, resolved_groups, p_cnt, v_cnt, t_cnt

    photos_downloaded = 0
    videos_downloaded = 0
    worker_results: list[tuple[dict[str, Any], tuple[str, str, str | None, str | None, str | None, set[str], set[str], int, int, int]]] = []
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_worker, item): item for item in need_fetch}
            for fut in as_completed(futures):
                worker_results.append((futures[fut], fut.result()))
    finally:
        media_pool.close()

    for item, (sn, alarm_id, pic_out, thumb_out, vid_out, newly_unavail, resolved, p_cnt, v_cnt, t_cnt) in worker_results:
        photos_downloaded += p_cnt
        videos_downloaded += v_cnt
        thumbs_generated += t_cnt
        updated_unavail = (item["unavailable"] | newly_unavail) - resolved
        unavail_changed = updated_unavail != item["unavailable"]
        if pic_out or thumb_out or vid_out or unavail_changed:
            store.update_event_media(
                sn,
                alarm_id,
                pic_path=pic_out,
                thumb_path=thumb_out,
                video_path=vid_out,
                media_unavailable=",".join(sorted(updated_unavail)) or None,
                update_unavailable=unavail_changed,
                commit=False,
            )
            db_dirty = True

    if db_dirty:
        store.conn.commit()

    return {
        "photos_downloaded": photos_downloaded,
        "videos_downloaded": videos_downloaded,
        "thumbs_generated": thumbs_generated,
        "skipped": skipped,
    }
