from __future__ import annotations

import shutil
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from birdfy.client import BirdfyClient
from birdfy.store import BirdfyStore


def _download_atomic(url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        req = urllib.request.Request(url, headers={"user-agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=45) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out)
        if tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            return False
        tmp.replace(dest)
        return True
    except Exception:
        tmp.unlink(missing_ok=True)
        return False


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


def sync_media(
    client: BirdfyClient,
    store: BirdfyStore,
    out_dir: str | Path = "data",
    media_types: tuple[str, ...] = ("pic", "video"),
    birds_only: bool = True,
    limit: int | None = None,
    max_workers: int = 6,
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
        SELECT serial_number, alarm_id, local_date, primary_species_en,
               pic_key, record_dir, record_url, ai_record_dir,
               local_pic_path, local_thumb_path, local_video_path
        FROM events
        {where}
        ORDER BY alert_time_ms DESC
        {limit_sql}
        """
    ).fetchall()

    need_fetch: list[dict[str, Any]] = []
    thumbs_generated = 0
    skipped = 0

    for r in rows:
        alarm_id = r["alarm_id"]
        slug = (r["primary_species_en"] or "motion").lower().replace(" ", "_")
        day_dir = media_dir / r["local_date"]
        expected_pic = day_dir / f"{alarm_id}_{slug}.jpg"
        expected_vid = day_dir / f"{alarm_id}_{slug}.mp4"
        expected_thumb = thumbs_dir / f"{alarm_id}.jpg"

        has_pic = bool(r["local_pic_path"] and Path(r["local_pic_path"]).exists()) or expected_pic.exists()
        has_vid = bool(r["local_video_path"] and Path(r["local_video_path"]).exists()) or expected_vid.exists()

        pic_path = Path(r["local_pic_path"]) if (r["local_pic_path"] and Path(r["local_pic_path"]).exists()) else (expected_pic if expected_pic.exists() else None)
        vid_path = Path(r["local_video_path"]) if (r["local_video_path"] and Path(r["local_video_path"]).exists()) else (expected_vid if expected_vid.exists() else None)
        thumb_path = Path(r["local_thumb_path"]) if (r["local_thumb_path"] and Path(r["local_thumb_path"]).exists()) else None

        # Backfill thumbnail if photo already exists locally
        if pic_path and not thumb_path:
            made = _make_thumbnail(pic_path, expected_thumb)
            if made:
                thumb_path = made
                thumbs_generated += 1

        # Update DB if existing files weren't recorded yet
        if (pic_path and str(pic_path) != r["local_pic_path"]) or (thumb_path and str(thumb_path) != r["local_thumb_path"]) or (vid_path and str(vid_path) != r["local_video_path"]):
            store.update_event_media(
                r["serial_number"],
                alarm_id,
                pic_path=str(pic_path) if pic_path else None,
                thumb_path=str(thumb_path) if thumb_path else None,
                video_path=str(vid_path) if vid_path else None,
            )

        missing_groups: list[str] = []
        if want_pic and not has_pic and r["pic_key"]:
            missing_groups.append("pic")
        if want_vid and not has_vid and (r["record_dir"] or r["record_url"]):
            missing_groups.append("video")

        if missing_groups:
            need_fetch.append(
                {
                    "row": r,
                    "groups": missing_groups,
                    "pic_dest": expected_pic,
                    "vid_dest": expected_vid,
                    "thumb_dest": expected_thumb,
                }
            )
        else:
            skipped += 1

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

    def _worker(item: dict[str, Any]) -> tuple[str, str, str | None, str | None, str | None, int, int, int]:
        r = item["row"]
        alarm_id = r["alarm_id"]
        link_info = links_by_id.get(alarm_id, {})
        pic_out: str | None = None
        thumb_out: str | None = None
        vid_out: str | None = None
        p_cnt = v_cnt = t_cnt = 0

        if "pic" in item["groups"]:
            pics = link_info.get("picList") or []
            if pics and _download_atomic(pics[0], item["pic_dest"]):
                pic_out = str(item["pic_dest"])
                p_cnt = 1
                made = _make_thumbnail(item["pic_dest"], item["thumb_dest"])
                if made:
                    thumb_out = str(made)
                    t_cnt = 1

        if "video" in item["groups"]:
            vids = link_info.get("videoFileList") or []
            if vids and _download_atomic(vids[0], item["vid_dest"]):
                vid_out = str(item["vid_dest"])
                v_cnt = 1

        return r["serial_number"], alarm_id, pic_out, thumb_out, vid_out, p_cnt, v_cnt, t_cnt

    photos_downloaded = 0
    videos_downloaded = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_worker, item) for item in need_fetch]
        for fut in as_completed(futures):
            sn, alarm_id, pic_out, thumb_out, vid_out, p_cnt, v_cnt, t_cnt = fut.result()
            photos_downloaded += p_cnt
            videos_downloaded += v_cnt
            thumbs_generated += t_cnt
            if pic_out or thumb_out or vid_out:
                store.update_event_media(
                    sn,
                    alarm_id,
                    pic_path=pic_out,
                    thumb_path=thumb_out,
                    video_path=vid_out,
                )

    return {
        "photos_downloaded": photos_downloaded,
        "videos_downloaded": videos_downloaded,
        "thumbs_generated": thumbs_generated,
        "skipped": skipped,
    }
