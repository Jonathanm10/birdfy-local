from __future__ import annotations

import html as html_lib
import json
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

CARNET_CSS = Path(__file__).with_name("carnet.css")
CARNET_JS = Path(__file__).with_name("carnet.js")

UI_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "page_title": "Birdfy — Feeder Dashboard",
        "header_title": "Birdfy · Feeder Activity",
        "active_days": "{n} active days",
        "no_data": "No data yet",
        "kpi_visits": "Bird visits",
        "kpi_per_day": "{avg} / active day",
        "kpi_best_day": "Best day",
        "kpi_on_date": "on {date}",
        "kpi_peak_hour": "Peak hour",
        "kpi_peak_visits": "{n} visits in this hour",
        "kpi_archived": "Archived media",
        "kpi_videos": "{n} local videos",
        "daily_title": "Daily bird visits",
        "hourly_title": "Hourly activity (local time)",
        "species_title": "Species breakdown",
        "gallery_title": "Recent visits gallery",
        "gallery_sub": "{photos} photos · {videos} videos archived",
        "filter_all": "All ({n})",
        "show_more": "Show {n} more photos",
        "show_less": "Collapse gallery",
        "no_visits": "No visits",
        "play_video": "▶ Play video",
        "show_photo": "Show photo",
        "video_badge": "▶ Video",
        "close": "Close",
        "stats_toggle": "Statistics and gallery",
    },
    "fr": {
        "page_title": "Birdfy — Tableau de bord",
        "header_title": "Birdfy · Activité de la mangeoire",
        "active_days": "{n} jours actifs",
        "no_data": "Aucune donnée",
        "kpi_visits": "Visites oiseaux",
        "kpi_per_day": "{avg} / jour actif",
        "kpi_best_day": "Record / jour",
        "kpi_on_date": "le {date}",
        "kpi_peak_hour": "Heure de pointe",
        "kpi_peak_visits": "{n} visites sur ce créneau",
        "kpi_archived": "Médias archivés",
        "kpi_videos": "{n} vidéos locales",
        "daily_title": "Visites d'oiseaux par jour",
        "hourly_title": "Rythme horaire (heure locale)",
        "species_title": "Répartition des espèces",
        "gallery_title": "Galerie des passages",
        "gallery_sub": "{photos} photos · {videos} vidéos archivées",
        "filter_all": "Toutes ({n})",
        "show_more": "Afficher les {n} autres photos",
        "show_less": "Réduire la galerie",
        "no_visits": "Aucune visite",
        "play_video": "▶ Lire la vidéo",
        "show_photo": "Voir la photo",
        "video_badge": "▶ Vidéo",
        "close": "Fermer",
        "stats_toggle": "Statistiques et galerie",
    },
}


def _media_url(path: str | None, page_dir: Path, cache: dict[str, str | None] | None = None) -> str | None:
    if not path:
        return None
    if cache is not None and path in cache:
        return cache[path]
    result = quote(Path(os.path.relpath(path, page_dir)).as_posix()) if Path(path).is_file() else None
    if cache is not None:
        cache[path] = result
    return result


def _script_json(value: Any) -> str:
    """JSON safe to inline in a <script>: no string in it can close the element or open an HTML comment."""
    return (
        json.dumps(value, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def render_dashboard_html(
    stats: dict[str, Any],
    page_dir: str | Path,
    lang: str = "en",
    gallery_limit: int = 24,
    initial_visible: int = 9,
    visits: list[dict[str, Any]] | None = None,
    media_url_cache: dict[str, str | None] | None = None,
) -> str:
    """Render a self-contained HTML dashboard string."""
    base_dir = Path(page_dir)
    url_cache = media_url_cache if media_url_cache is not None else {}
    ui = UI_STRINGS.get(lang, UI_STRINGS["en"])
    html_lang = lang if lang in UI_STRINGS else "en"

    bird_species = [s for s in stats["by_species"] if s["is_bird"] == 1]
    species_order = [s["species_local"] for s in bird_species]
    palette = ["var(--c1)", "var(--c2)", "var(--c4)", "var(--c5)", "var(--c3)", "var(--c6)"]
    color_map = {sp: palette[i % len(palette)] for i, sp in enumerate(species_order)}

    days: list[str] = []
    if stats["first_date"] and stats["last_date"]:
        d0 = date.fromisoformat(stats["first_date"])
        d1 = date.fromisoformat(stats["last_date"])
        cur = d0
        while cur <= d1:
            days.append(cur.isoformat())
            cur += timedelta(days=1)

    day_map: dict[str, dict[str, int]] = {d: {sp: 0 for sp in species_order} for d in days}
    day_other: dict[str, int] = {d: 0 for d in days}
    for row in stats["by_day"]:
        d = row["local_date"]
        if d not in day_map:
            continue
        sp = row["species_local"]
        if sp in day_map[d]:
            day_map[d][sp] += int(row["birds"])
        else:
            day_other[d] += int(row["total"]) - int(row["birds"])

    hour_species: dict[int, dict[str, int]] = {h: {sp: 0 for sp in species_order} for h in range(24)}
    for row in stats["by_hour"]:
        h = int(row["local_hour"])
        sp = row["species_local"]
        if sp in hour_species[h]:
            hour_species[h][sp] += int(row["birds"])

    active_hours = [h for h in range(24) if sum(hour_species[h].values()) > 0]
    if active_hours:
        h_min = max(0, min(active_hours) - 1)
        h_max = min(23, max(active_hours) + 1)
    else:
        h_min, h_max = 6, 18
    hours = list(range(h_min, h_max + 1))

    gallery_items = []
    for item in (stats.get("gallery") or [])[:gallery_limit]:
        thumb_url = _media_url(item["thumb_path"], base_dir, url_cache)
        if thumb_url:
            gallery_items.append(
                {
                    **item,
                    "thumb_url": thumb_url,
                    "pic_url": _media_url(item.get("local_pic_path"), base_dir, url_cache) or thumb_url,
                    "video_url": _media_url(item.get("local_video_path"), base_dir, url_cache),
                }
            )
    gallery_species_present: list[str] = []
    for item in gallery_items:
        sp = item["species_local"]
        if sp not in gallery_species_present:
            gallery_species_present.append(sp)

    filter_buttons_html = ""
    if gallery_items:
        btns = [
            f'<button class="filter-btn active" data-filter="__all__">'
            f'{html_lib.escape(ui["filter_all"].format(n=len(gallery_items)))}</button>'
        ]
        for sp in gallery_species_present:
            cnt = sum(1 for g in gallery_items if g["species_local"] == sp)
            dot_c = color_map.get(sp, "var(--c1)")
            btns.append(
                f'<button class="filter-btn" data-filter="{html_lib.escape(sp)}">'
                f'<span class="dot" style="background:{dot_c}"></span>'
                f"{html_lib.escape(sp)} ({cnt})</button>"
            )
        filter_buttons_html = "".join(btns)

    gallery_cards_parts: list[str] = []
    for idx, item in enumerate(gallery_items):
        sp = item["species_local"]
        dot_c = color_map.get(sp, "var(--c1)")
        iso = item["alert_iso_local"]
        dt_short = f"{iso[8:10]}/{iso[5:7]} {iso[11:16]}" if html_lang == "fr" else iso[5:16].replace("T", " ")
        thumb_src = html_lib.escape(item["thumb_url"])
        pic_src = html_lib.escape(item["pic_url"])
        vid_src = html_lib.escape(item["video_url"] or "")
        hidden_cls = " extra-hidden" if idx >= initial_visible else ""
        vid_badge = f'<span class="vid-badge">{html_lib.escape(ui["video_badge"])}</span>' if item["video_url"] else ""
        multi_badge = (
            f'<span class="multi-badge">×{item["track_count"]}</span>'
            if (item.get("track_count") or 0) > 1
            else ""
        )
        gallery_cards_parts.append(
            f'<article class="photo-card{hidden_cls}" '
            f'data-species="{html_lib.escape(sp)}" '
            f'data-pic="{pic_src}" '
            f'data-video="{vid_src}" '
            f'data-title="{html_lib.escape(sp)} · {html_lib.escape(dt_short)}">'
            f'<div class="photo-frame">'
            f'<img src="{thumb_src}" alt="{html_lib.escape(sp)}" loading="lazy">'
            f'<div class="photo-badges">{multi_badge}{vid_badge}</div>'
            f"</div>"
            f'<div class="photo-meta">'
            f'<span class="photo-sp"><span class="dot" style="background:{dot_c}"></span>{html_lib.escape(sp)}</span>'
            f'<span class="photo-dt mono">{html_lib.escape(dt_short)}</span>'
            f"</div>"
            f"</article>"
        )

    gallery_section_html = ""
    if gallery_items:
        more_count = max(0, len(gallery_items) - initial_visible)
        more_btn = (
            f'<button class="more-btn" id="toggle-more" data-more="{more_count}">'
            f'{html_lib.escape(ui["show_more"].format(n=more_count))}</button>'
            if more_count > 0
            else ""
        )
        media_sub = ui["gallery_sub"].format(
            photos=stats.get("photos_saved", 0), videos=stats.get("videos_saved", 0)
        )
        gallery_section_html = f"""
  <div class="card">
    <div class="section-title">
      <span>{html_lib.escape(ui["gallery_title"])}</span>
      <span class="header-sub">{html_lib.escape(media_sub)}</span>
    </div>
    <div class="filter-bar" id="gallery-filters">{filter_buttons_html}</div>
    <div class="gallery-grid" id="gallery-grid">
      {"".join(gallery_cards_parts)}
    </div>
    {more_btn}
  </div>"""

    stats_for_js = {k: v for k, v in stats.items() if k != "gallery"}
    payload = {
        "lang": html_lang,
        "visits": [
            {
                "date": v["date"],
                "time": v["time"],
                "species": v["species"],
                "speciesId": v["species_id"],
                "box": v["box"],
                "thumb": _media_url(v["thumb_path"], base_dir, url_cache),
                "pic": _media_url(v["pic_path"], base_dir, url_cache),
                "video": _media_url(v["video_path"], base_dir, url_cache),
            }
            for v in visits or []
        ],
        "ui": ui,
        "stats": stats_for_js,
        "species_order": species_order,
        "days": days,
        "day_series": {sp: [day_map[d][sp] for d in days] for sp in species_order},
        "day_other": [day_other[d] for d in days],
        "hours": hours,
        "hour_series": {sp: [hour_species[h][sp] for h in hours] for sp in species_order},
    }

    html = f"""<!DOCTYPE html>
<html lang="{html_lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#faf8f0">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#1a1d18">
<meta name="color-scheme" content="light dark">
<link rel="icon" href="data:,">
<title>{html_lib.escape(ui["page_title"])}</title>
<style>
{CARNET_CSS.read_text(encoding="utf-8")}
  :root {{
    --card-fallback: rgba(127, 127, 127, 0.07);
    --border-fallback: rgba(127, 127, 127, 0.22);
    --muted-fallback: #71717a;
    --c1: var(--chart-1, #2a9d8f);
    --c2: var(--chart-2, #3b82f6);
    --c3: var(--chart-3, #f59e0b);
    --c4: var(--chart-4, #a855f7);
    --c5: var(--chart-5, #ef4444);
    --c6: var(--chart-6, #10b981);
  }}
  .stats {{
    font-size: 13px;
    line-height: 1.45;
  }}
  .wrap {{
    display: flex;
    flex-direction: column;
    gap: 12px;
    width: 100%;
  }}
  .header-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .header-sub {{
    color: var(--muted-foreground, var(--muted-fallback));
    font-size: 12px;
    font-family: var(--font-mono, ui-monospace, monospace);
  }}
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 10px;
  }}
  @media (max-width: 560px) {{
    .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  }}
  .card {{
    background: var(--card, var(--card-fallback));
    border: 1px solid var(--border, var(--border-fallback));
    border-radius: var(--radius, 10px);
    padding: 14px 16px;
  }}
  .kpi-label {{
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--muted-foreground, var(--muted-fallback));
    margin-bottom: 4px;
  }}
  .kpi-value {{
    font-size: 22px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    letter-spacing: -0.02em;
  }}
  .kpi-note {{
    font-size: 11px;
    color: var(--muted-foreground, var(--muted-fallback));
    margin-top: 2px;
  }}
  .section-title {{
    font-size: 13px;
    font-weight: 600;
    margin: 0 0 10px 0;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }}
  .stats .legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    font-size: 11px;
    color: var(--muted-foreground, var(--muted-fallback));
  }}
  .stats .legend-item {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }}
  .dot {{
    width: 9px;
    height: 9px;
    border-radius: 3px;
    display: inline-block;
    flex-shrink: 0;
  }}
  .charts-2col {{
    display: grid;
    grid-template-columns: 1.15fr 1fr;
    gap: 12px;
  }}
  @media (max-width: 640px) {{
    .charts-2col {{ grid-template-columns: 1fr; }}
  }}
  .chart-box {{
    width: 100%;
    height: 196px;
    position: relative;
  }}
  svg.chart {{
    width: 100%;
    height: 100%;
    display: block;
    overflow: visible;
  }}
  .axis-text {{
    fill: var(--muted-foreground, var(--muted-fallback));
    font-size: 10px;
    font-family: var(--font-mono, ui-monospace, monospace);
  }}
  .grid-line {{
    stroke: var(--border, var(--border-fallback));
    stroke-width: 1;
    stroke-dasharray: 2 3;
  }}
  .bar-val {{
    fill: var(--foreground, currentColor);
    font-size: 10px;
    font-weight: 600;
    font-family: var(--font-mono, ui-monospace, monospace);
  }}
  .species-list {{
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .sp-row {{
    display: flex;
    flex-direction: column;
    gap: 4px;
  }}
  .sp-head {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
  }}
  .sp-name {{
    font-weight: 600;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    white-space: nowrap;
  }}
  .sp-meta {{
    font-size: 11px;
    color: var(--muted-foreground, var(--muted-fallback));
    font-family: var(--font-mono, ui-monospace, monospace);
    white-space: nowrap;
  }}
  .sp-bar-bg {{
    height: 8px;
    border-radius: 999px;
    background: var(--secondary, rgba(127, 127, 127, 0.16));
    overflow: hidden;
  }}
  .sp-bar-fill {{
    height: 100%;
    border-radius: 999px;
  }}
  .filter-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 10px;
  }}
  .filter-btn {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid var(--border, var(--border-fallback));
    background: transparent;
    color: var(--muted-foreground, var(--muted-fallback));
    font-size: 11px;
    font-family: inherit;
    cursor: pointer;
    transition: background 0.12s, color 0.12s, border-color 0.12s;
  }}
  .filter-btn.active {{
    background: var(--secondary, rgba(127, 127, 127, 0.2));
    color: var(--foreground, inherit);
    border-color: var(--ring, var(--border-fallback));
    font-weight: 600;
  }}
  .gallery-grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 10px;
  }}
  @media (max-width: 560px) {{
    .gallery-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  }}
  .photo-card {{
    border: 1px solid var(--border, var(--border-fallback));
    border-radius: calc(var(--radius, 10px) - 2px);
    overflow: hidden;
    background: var(--secondary, rgba(127, 127, 127, 0.08));
    cursor: pointer;
    transition: transform 0.12s, border-color 0.12s;
  }}
  .photo-card:hover {{
    border-color: var(--ring, var(--c1));
    transform: translateY(-1px);
  }}
  .photo-card.hidden,
  .photo-card.extra-hidden {{
    display: none;
  }}
  .photo-frame {{
    position: relative;
    aspect-ratio: 16 / 9;
    background: rgba(0, 0, 0, 0.35);
    overflow: hidden;
  }}
  .photo-frame img {{
    width: 100%;
    height: 100%;
    object-fit: cover;
    display: block;
  }}
  .photo-badges {{
    position: absolute;
    top: 6px;
    right: 6px;
    display: flex;
    gap: 4px;
  }}
  .vid-badge, .multi-badge {{
    font-size: 10px;
    font-weight: 600;
    font-family: var(--font-mono, ui-monospace, monospace);
    padding: 2px 5px;
    border-radius: 4px;
    background: rgba(0, 0, 0, 0.72);
    color: #fff;
    backdrop-filter: blur(4px);
  }}
  .photo-meta {{
    padding: 6px 8px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 6px;
    font-size: 11px;
  }}
  .photo-sp {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-weight: 500;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .photo-dt {{
    color: var(--muted-foreground, var(--muted-fallback));
    font-size: 10px;
    white-space: nowrap;
  }}
  .more-btn {{
    margin-top: 10px;
    width: 100%;
    padding: 7px 12px;
    border-radius: calc(var(--radius, 10px) - 2px);
    border: 1px solid var(--border, var(--border-fallback));
    background: transparent;
    color: var(--foreground, inherit);
    font-size: 12px;
    font-family: inherit;
    cursor: pointer;
  }}
  .more-btn:hover {{
    background: var(--secondary, rgba(127, 127, 127, 0.14));
  }}
  .mono {{
    font-family: var(--font-mono, ui-monospace, monospace);
    font-variant-numeric: tabular-nums;
  }}
  .tooltip {{
    position: fixed;
    pointer-events: none;
    background: var(--popover, #18181b);
    color: var(--popover-foreground, #fafafa);
    border: 1px solid var(--border, var(--border-fallback));
    border-radius: 6px;
    padding: 6px 9px;
    font-size: 11px;
    box-shadow: 0 4px 14px rgba(0,0,0,0.18);
    opacity: 0;
    transition: opacity 0.1s;
    z-index: 20;
  }}
  .lightbox {{
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.82);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 16px;
    z-index: 50;
  }}
  .lightbox.open {{ display: flex; }}
  .lightbox-inner {{
    max-width: 680px;
    width: 100%;
    background: var(--popover, #18181b);
    color: var(--popover-foreground, #fafafa);
    border: 1px solid var(--border, var(--border-fallback));
    border-radius: var(--radius, 10px);
    overflow: hidden;
  }}
  .lightbox-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 10px 14px;
    gap: 8px;
    border-bottom: 1px solid var(--border, var(--border-fallback));
    font-size: 12px;
    font-weight: 600;
  }}
  .lightbox-actions {{
    display: flex;
    gap: 6px;
    align-items: center;
  }}
  .lb-btn {{
    padding: 4px 9px;
    border-radius: 6px;
    border: 1px solid var(--border, var(--border-fallback));
    background: var(--secondary, rgba(255,255,255,0.1));
    color: inherit;
    font-size: 11px;
    cursor: pointer;
  }}
  .lightbox-body img, .lightbox-body video {{
    width: 100%;
    max-height: 440px;
    object-fit: contain;
    display: block;
    background: #000;
  }}
</style>
</head>
<body>
<div id="stage">
<main class="day carnet" id="carnet"{" hidden" if visits is None else ""}></main>
<details class="stats-panel"{" open" if visits is None else ""}>
<summary><span>{html_lib.escape(ui["stats_toggle"])}</span><svg aria-hidden="true" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="m9 5 7 7-7 7"/></svg></summary>
<div class="wrap stats">
  <div class="header-row">
    <strong style="font-size:15px;">{html_lib.escape(ui["header_title"])}</strong>
    <span class="header-sub" id="date-range"></span>
  </div>

  <div class="kpi-grid" id="kpis"></div>

  <div class="card">
    <div class="section-title">
      <span>{html_lib.escape(ui["daily_title"])}</span>
      <div class="legend" id="daily-legend"></div>
    </div>
    <div class="chart-box" id="daily-chart"></div>
  </div>

  <div class="charts-2col">
    <div class="card">
      <div class="section-title">
        <span>{html_lib.escape(ui["hourly_title"])}</span>
      </div>
      <div class="chart-box" id="hourly-chart"></div>
    </div>
    <div class="card">
      <div class="section-title">
        <span>{html_lib.escape(ui["species_title"])}</span>
      </div>
      <div class="species-list" id="species-list"></div>
    </div>
  </div>

  {gallery_section_html}
</div>
</details>
</div>

<div class="vw" id="viewer" aria-hidden="true">
  <div class="vw-backdrop" data-vw="close"></div>
  <figure class="vw-panel" role="dialog" aria-modal="true" aria-label="Capture">
    <div class="vw-media" id="vw-media"></div>
    <figcaption class="vw-bar">
      <div class="vw-title">
        <span class="vw-name" id="vw-name"></span>
        <span class="vw-when" id="vw-when"></span>
      </div>
      <div class="vw-actions">
        <button class="vw-btn" data-vw="newer" id="vw-newer">←</button>
        <button class="vw-btn" data-vw="older" id="vw-older">→</button>
        <button class="vw-btn" data-vw="mode" id="vw-mode"></button>
        <button class="vw-btn" data-vw="close" id="vw-close">✕</button>
      </div>
    </figcaption>
  </figure>
</div>
<div class="tooltip" id="tooltip"></div>
<div class="lightbox" id="lightbox">
  <div class="lightbox-inner">
    <div class="lightbox-head">
      <span id="lb-title"></span>
      <div class="lightbox-actions">
        <button class="lb-btn" id="lb-mode" style="display:none;">{html_lib.escape(ui["play_video"])}</button>
        <button class="lb-btn" id="lb-close">{html_lib.escape(ui["close"])}</button>
      </div>
    </div>
    <div class="lightbox-body" id="lb-body"></div>
  </div>
</div>

<script>
const DATA = {_script_json(payload)};
</script>
<script>
{CARNET_JS.read_text(encoding="utf-8")}
</script>
<script>
const esc = s => String(s).replace(/[&<>"']/g, c => ({{ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }}[c]));
const UI = DATA.ui;
const COLORS = ['var(--c1)', 'var(--c2)', 'var(--c4)', 'var(--c5)', 'var(--c3)', 'var(--c6)'];
const speciesColor = {{}};
DATA.species_order.forEach((sp, i) => {{ speciesColor[sp] = COLORS[i % COLORS.length]; }});

const S = DATA.stats;
const formatIsoDate = d => DATA.lang === 'fr' && d && d.length >= 10
  ? `${{d.slice(8, 10)}}/${{d.slice(5, 7)}}/${{d.slice(0, 4)}}`
  : d;
document.getElementById('date-range').textContent =
  S.first_date && S.last_date
    ? `${{formatIsoDate(S.first_date)}} → ${{formatIsoDate(S.last_date)}} · ${{UI.active_days.replace('{{n}}', S.active_days)}}`
    : UI.no_data;

const peakStr = S.peak_hour ? `${{String(S.peak_hour.hour).padStart(2,'0')}}h–${{String(S.peak_hour.hour+1).padStart(2,'0')}}h` : '—';
const peakNote = S.peak_hour ? UI.kpi_peak_visits.replace('{{n}}', S.peak_hour.visits) : '';
const dayTotals = DATA.days.map((d, idx) => ({{
  date: d,
  count: DATA.species_order.reduce((acc, sp) => acc + (DATA.day_series[sp][idx] || 0), 0),
}}));
const bestDay = dayTotals.reduce((a, b) => (b.count > a.count ? b : a), {{ date: '—', count: 0 }});
const avgPerActiveDay = S.active_days ? (S.bird_events / S.active_days).toFixed(1) : '0';

const kpis = [
  {{ label: UI.kpi_visits, value: S.bird_events, note: UI.kpi_per_day.replace('{{avg}}', avgPerActiveDay) }},
  {{ label: UI.kpi_best_day, value: bestDay.count, note: bestDay.date !== '—' ? UI.kpi_on_date.replace('{{date}}', `${{bestDay.date.slice(8,10)}}/${{bestDay.date.slice(5,7)}}`) : '' }},
  {{ label: UI.kpi_peak_hour, value: peakStr, note: peakNote }},
  {{ label: UI.kpi_archived, value: S.photos_saved || 0, note: UI.kpi_videos.replace('{{n}}', S.videos_saved || 0) }},
];

document.getElementById('kpis').innerHTML = kpis.map(k => `
  <div class="card">
    <div class="kpi-label">${{k.label}}</div>
    <div class="kpi-value">${{k.value}}</div>
    <div class="kpi-note">${{k.note}}</div>
  </div>
`).join('');

document.getElementById('daily-legend').innerHTML = DATA.species_order.map(sp => `
  <span class="legend-item"><span class="dot" style="background:${{speciesColor[sp]}}"></span>${{esc(sp)}}</span>
`).join('');

const tooltip = document.getElementById('tooltip');
function showTip(evt, html) {{
  tooltip.innerHTML = html;
  tooltip.style.opacity = '1';
  tooltip.style.left = Math.min(window.innerWidth - 180, evt.clientX + 12) + 'px';
  tooltip.style.top = Math.max(8, evt.clientY - 36) + 'px';
}}
function hideTip() {{ tooltip.style.opacity = '0'; }}

function renderStackedBars(containerId, labels, seriesMap, order, formatX, tipTitleFn, viewW) {{
  const el = document.getElementById(containerId);
  const W = viewW || 660, H = 196;
  const padL = 28, padR = 8, padT = 18, padB = 26;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const totals = labels.map((_, idx) => order.reduce((acc, sp) => acc + (seriesMap[sp][idx] || 0), 0));
  const maxVal = Math.max(4, ...totals);
  const yStep = maxVal <= 10 ? 2 : maxVal <= 25 ? 5 : 10;
  const yMax = Math.ceil(maxVal / yStep) * yStep;

  let svg = `<svg class="chart" viewBox="0 0 ${{W}} ${{H}}">`;
  for (let y = 0; y <= yMax; y += yStep) {{
    const py = padT + plotH - (y / yMax) * plotH;
    svg += `<line class="grid-line" x1="${{padL}}" y1="${{py}}" x2="${{W - padR}}" y2="${{py}}"/>`;
    svg += `<text class="axis-text" x="${{padL - 6}}" y="${{py + 3}}" text-anchor="end">${{y}}</text>`;
  }}

  const n = Math.max(1, labels.length);
  const slot = plotW / n;
  const barW = Math.min(34, Math.max(8, slot * 0.62));

  labels.forEach((lbl, idx) => {{
    const cx = padL + idx * slot + slot / 2;
    const x = cx - barW / 2;
    let cum = 0;
    const breakdown = [];
    order.forEach(sp => {{
      const v = seriesMap[sp][idx] || 0;
      if (v <= 0) return;
      breakdown.push(`${{esc(sp)}}: <b>${{v}}</b>`);
      const h = (v / yMax) * plotH;
      const y = padT + plotH - ((cum + v) / yMax) * plotH;
      svg += `<rect x="${{x}}" y="${{y}}" width="${{barW}}" height="${{h}}" rx="2" fill="${{speciesColor[sp]}}"/>`;
      cum += v;
    }});
    if (totals[idx] > 0) {{
      const topY = padT + plotH - (totals[idx] / yMax) * plotH - 4;
      svg += `<text class="bar-val" x="${{cx}}" y="${{topY}}" text-anchor="middle">${{totals[idx]}}</text>`;
    }}
    const showLabel = n <= 14 || idx % Math.ceil(n / 12) === 0 || idx === n - 1;
    if (showLabel) {{
      svg += `<text class="axis-text" x="${{cx}}" y="${{H - 7}}" text-anchor="middle">${{formatX(lbl)}}</text>`;
    }}
    const tip = `<div><b>${{tipTitleFn(lbl)}}</b> (${{totals[idx]}})</div>` + (breakdown.length ? breakdown.join('<br>') : UI.no_visits);
    svg += `<rect x="${{padL + idx * slot}}" y="${{padT}}" width="${{slot}}" height="${{plotH}}" fill="transparent" class="hover-col" data-tip="${{esc(tip)}}"/>`;
  }});

  svg += `</svg>`;
  el.innerHTML = svg;
  el.querySelectorAll('.hover-col').forEach(r => {{
    r.addEventListener('mousemove', e => showTip(e, r.getAttribute('data-tip')));
    r.addEventListener('mouseleave', hideTip);
  }});
}}

renderStackedBars('daily-chart', DATA.days, DATA.day_series, DATA.species_order, d => d.slice(8, 10) + '/' + d.slice(5, 7), formatIsoDate, 660);
renderStackedBars('hourly-chart', DATA.hours, DATA.hour_series, DATA.species_order, h => String(h).padStart(2, '0') + 'h', h => `${{String(h).padStart(2, '0')}}h00 – ${{String(h+1).padStart(2, '0')}}h00`, 360);

const birdTotal = Math.max(1, S.bird_events);
document.getElementById('species-list').innerHTML = S.by_species.map(sp => {{
  const pct = sp.is_bird ? Math.round((sp.visits / birdTotal) * 100) : Math.round((sp.visits / Math.max(1, S.total_events)) * 100);
  const color = sp.is_bird ? (speciesColor[sp.species_local] || 'var(--c1)') : 'var(--muted-foreground, #71717a)';
  return `
    <div class="sp-row">
      <div class="sp-head">
        <span class="sp-name"><span class="dot" style="background:${{color}}"></span>${{esc(sp.species_local)}}</span>
        <span class="sp-meta">${{sp.visits}} (${{pct}}%)</span>
      </div>
      <div class="sp-bar-bg">
        <div class="sp-bar-fill" style="width:${{Math.max(4, pct)}}%;background:${{color}}"></div>
      </div>
    </div>
  `;
}}).join('');

const cards = Array.from(document.querySelectorAll('.photo-card'));
const moreBtn = document.getElementById('toggle-more');
let expanded = false;
let activeFilter = '__all__';

function applyGalleryState() {{
  let shown = 0;
  let hiddenByCap = 0;
  cards.forEach(c => {{
    const match = activeFilter === '__all__' || c.dataset.species === activeFilter;
    if (!match) {{
      c.classList.add('hidden');
      c.classList.remove('extra-hidden');
      return;
    }}
    c.classList.remove('hidden');
    if (!expanded && shown >= {initial_visible}) {{
      c.classList.add('extra-hidden');
      hiddenByCap++;
    }} else {{
      c.classList.remove('extra-hidden');
    }}
    shown++;
  }});
  if (moreBtn) {{
    if (hiddenByCap > 0) {{
      moreBtn.style.display = 'block';
      moreBtn.textContent = UI.show_more.replace('{{n}}', hiddenByCap);
    }} else if (expanded && shown > {initial_visible}) {{
      moreBtn.style.display = 'block';
      moreBtn.textContent = UI.show_less;
    }} else {{
      moreBtn.style.display = 'none';
    }}
  }}
}}

document.querySelectorAll('.filter-btn').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeFilter = btn.dataset.filter;
    applyGalleryState();
  }});
}});

if (moreBtn) {{
  moreBtn.addEventListener('click', () => {{
    expanded = !expanded;
    applyGalleryState();
  }});
}}

const lb = document.getElementById('lightbox');
const lbTitle = document.getElementById('lb-title');
const lbBody = document.getElementById('lb-body');
const lbMode = document.getElementById('lb-mode');
let currentCard = null;
let showingVideo = false;

function renderLightboxBody() {{
  if (!currentCard) return;
  const imgSrc = currentCard.dataset.pic;
  const vidSrc = currentCard.dataset.video;
  if (showingVideo && vidSrc) {{
    lbBody.innerHTML = `<video controls autoplay playsinline src="${{vidSrc}}"></video>`;
    lbMode.textContent = UI.show_photo;
  }} else {{
    lbBody.innerHTML = `<img src="${{imgSrc}}" alt="">`;
    lbMode.textContent = UI.play_video;
  }}
}}

cards.forEach(c => {{
  c.addEventListener('click', () => {{
    currentCard = c;
    showingVideo = false;
    lbTitle.textContent = c.dataset.title || '';
    lbMode.style.display = c.dataset.video ? 'inline-block' : 'none';
    renderLightboxBody();
    lb.classList.add('open');
  }});
}});

lbMode.addEventListener('click', () => {{
  showingVideo = !showingVideo;
  renderLightboxBody();
}});

function closeLightbox() {{
  lb.classList.remove('open');
  lbBody.innerHTML = '';
}}
document.getElementById('lb-close').addEventListener('click', closeLightbox);
lb.addEventListener('click', e => {{ if (e.target === lb) closeLightbox(); }});
</script>
</body>
</html>
"""
    return html


def build_dashboard_html(
    stats: dict[str, Any],
    out_path: str | Path = "data/dashboard.html",
    lang: str = "en",
    gallery_limit: int = 24,
    initial_visible: int = 9,
    visits: list[dict[str, Any]] | None = None,
) -> Path:
    """Generate a self-contained HTML dashboard: the day view of `visits`, then charts and the photo/video gallery."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    html = render_dashboard_html(
        stats,
        out.parent,
        lang=lang,
        gallery_limit=gallery_limit,
        initial_visible=initial_visible,
        visits=visits,
    )
    out.write_text(html, encoding="utf-8")
    return out
