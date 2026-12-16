#!/usr/bin/env python3
"""Birdfy Local CLI — sync events & media to SQLite/CSV/JSON, build dashboard, and schedule hourly sync."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import plistlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from birdfy.client import (
    BirdfyClient,
    DEFAULT_UCID,
    SUPPORTED_SPECIES_LANGS,
    save_session_file,
    xxtea_decrypt_b64,
)
from birdfy.dashboard import build_dashboard_html
from birdfy.media import sync_media
from birdfy.publish import R2Client, load_r2_config, publish_to_r2
from birdfy.store import BirdfyStore

LAUNCHD_LABEL = "local.birdfy.sync"
LAUNCHD_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
PROJECT_DIR = Path(__file__).resolve().parent
INCREMENTAL_SYNC_OVERLAP_MS = 6 * 60 * 60 * 1000


def cmd_login(args: argparse.Namespace) -> None:
    email = args.email or input("Birdfy email: ").strip()
    if not email:
        print("Email is required.", file=sys.stderr)
        sys.exit(1)

    if args.otp:
        udid = BirdfyClient.send_login_code(email, lang=args.lang)
        print(f"Verification code sent to {email}.")
        code = input("Enter verification code: ").strip()
        user_info = BirdfyClient.login_with_code(
            email, code, udid=udid, session_path=args.session, lang=args.lang
        )
    else:
        password = getpass.getpass("Birdfy password: ")
        if not password:
            print("Password is required (or pass --otp for email code login).", file=sys.stderr)
            sys.exit(1)
        user_info = BirdfyClient.login_with_password(
            email, password, session_path=args.session, lang=args.lang
        )

    print(
        f"Logged in as userID={user_info.get('userID')} "
        f"(region={user_info.get('region') or 'default'}) -> {args.session}"
    )


def cmd_import_ls(args: argparse.Namespace) -> None:
    """Import encrypted localStorage dump ({user_info, udid}) from my.birdfy.com."""
    if args.input == "-":
        raw_text = sys.stdin.read()
    else:
        raw_text = Path(args.input).read_text(encoding="utf-8")
    raw = json.loads(raw_text)
    user_info = json.loads(xxtea_decrypt_b64(raw["user_info"], "user_info"))
    udid = xxtea_decrypt_b64(raw["udid"], "udid")
    out = save_session_file(args.session, user_info, udid, DEFAULT_UCID)
    print(f"Imported session for userID={user_info.get('userID')} region={user_info.get('region')} -> {out}")


def _write_dashboard(store: BirdfyStore, args: argparse.Namespace, stats: dict | None = None) -> Path:
    summary = store.summary_stats(lang=args.lang) if stats is None else stats
    return build_dashboard_html(
        summary,
        Path(args.out_dir) / "dashboard.html",
        lang=args.lang,
        visits=store.dashboard_visits(lang=args.lang),
    )


def cmd_sync(args: argparse.Namespace) -> None:
    if getattr(args, "publish", False) and getattr(args, "lang_explicit", None) is None:
        try:
            r2_cfg = load_r2_config(getattr(args, "r2_config", PROJECT_DIR / ".birdfy-r2.json"))
        except ValueError:
            r2_cfg = None
        if r2_cfg:
            args.lang = r2_cfg["lang"]
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] Starting Birdfy sync (lang={args.lang})...")
    client = BirdfyClient(args.session, lang=args.lang)
    store = BirdfyStore(args.db)
    try:
        devices = client.list_devices()
        if not devices:
            print("No Birdfy devices found on account.", file=sys.stderr)
            sys.exit(1)

        full_sync = bool(getattr(args, "full", False))
        if full_sync or not store.taxonomy_is_fresh(args.lang):
            translations: dict[str, str] = {}
            try:
                translations = client.fetch_species_translations(args.lang)
            except Exception as exc:
                print(f"Warning: could not fetch '{args.lang}' translations ({exc}); falling back to EN.", file=sys.stderr)

            first_region = devices[0].get("region") or client.default_region
            tags = client.get_tag_list(parent_id=0, region=first_region)
            tax_count = store.upsert_taxonomy(tags, translations, lang=args.lang)
            print(f"Taxonomy synced: {tax_count} entries ({len(translations)} '{args.lang}' labels)")
        else:
            print(f"Taxonomy up-to-date (cached '{args.lang}')")

        for dev in devices:
            store.upsert_device(dev)
            sn = dev["serialNumber"]
            region = dev.get("region") or client.default_region
            tz_name = dev.get("timezone")
            start_time_ms = None
            if not full_sync and store.device_backfill_complete(sn):
                latest_ms = store.latest_event_time_ms(sn)
                if latest_ms is not None:
                    start_time_ms = max(0, latest_ms - INCREMENTAL_SYNC_OVERLAP_MS)
            events = list(
                client.iter_events(
                    sn,
                    region=region,
                    start_time_ms=start_time_ms,
                    max_pages=args.max_pages,
                )
            )
            n_ev, n_birds = store.upsert_events(sn, events, tz_name=tz_name)
            if getattr(client, "last_iter_truncated", False) is True:
                store.clear_device_backfill_complete(sn)
            elif start_time_ms is None:
                store.mark_device_backfill_complete(sn)
            print(f"Device {dev.get('deviceName') or sn} ({sn}, {region}): {n_ev} events ({n_birds} bird visits)")

        if args.media != "none":
            media_types = ("pic", "video") if args.media == "both" else (args.media,)
            mres = sync_media(
                client,
                store,
                out_dir=args.out_dir,
                media_types=media_types,
                birds_only=not args.include_non_birds,
                limit=args.media_limit,
                retry_unavailable=full_sync,
            )
            print(
                f"Media synced ({args.media}): "
                f"+{mres['photos_downloaded']} photos, +{mres['videos_downloaded']} videos, "
                f"+{mres['thumbs_generated']} thumbs ({mres['skipped']} up-to-date)"
            )

        csv_path, json_path = store.export_csv_and_json(args.out_dir)
        summary = store.summary_stats(lang=args.lang)
        dash_path = _write_dashboard(store, args, stats=summary)
        print(f"Exported: {csv_path}, {json_path}")
        print(f"Dashboard: {dash_path}")
        if getattr(args, "publish", False):
            _publish_store(store, args, precomputed_stats=(args.lang, summary))
    finally:
        client.close()
        store.close()


def _publish_store(
    store: BirdfyStore,
    args: argparse.Namespace,
    precomputed_stats: tuple[str, dict] | None = None,
) -> None:
    r2_cfg = load_r2_config(getattr(args, "r2_config", PROJECT_DIR / ".birdfy-r2.json"))
    retention_days = getattr(args, "retention_days", None)
    if retention_days is None:
        retention_days = r2_cfg["retention_days"]
    publish_lang = getattr(args, "lang_explicit", None) or r2_cfg["lang"]
    reusable_stats = precomputed_stats[1] if precomputed_stats and precomputed_stats[0] == publish_lang else None
    client = R2Client(
        endpoint=r2_cfg["endpoint"],
        bucket=r2_cfg["bucket"],
        access_key_id=r2_cfg["access_key_id"],
        secret_access_key=r2_cfg["secret_access_key"],
    )
    try:
        res = publish_to_r2(
            store,
            out_dir=args.out_dir,
            r2_client=client,
            lang=publish_lang,
            retention_days=retention_days,
            dry_run=getattr(args, "dry_run", False),
            stats=reusable_stats,
        )
    finally:
        client.close()
    prefix = "Dry-run publish" if getattr(args, "dry_run", False) else "Published"
    target = r2_cfg.get("public_url") or f"r2://{r2_cfg['bucket']}"
    print(
        f"{prefix} -> {target} (lang={publish_lang}, retention={retention_days}d): "
        f"+{res['media_uploaded']} media ({res['media_skipped']} unchanged), "
        f"html={'updated' if res['html_uploaded'] else 'unchanged'}, "
        f"-{res['deleted']} pruned ({res['total_remote_after']} remote objects)"
    )


def cmd_publish(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"Database not found: {db_path}. Run `sync` first or pass a valid --db path.", file=sys.stderr)
        sys.exit(1)
    store = BirdfyStore(db_path)
    try:
        _publish_store(store, args)
    finally:
        store.close()


def cmd_stats(args: argparse.Namespace) -> None:
    store = BirdfyStore(args.db)
    try:
        stats = store.summary_stats(lang=args.lang)
        print(json.dumps(stats, indent=2, ensure_ascii=False))
    finally:
        store.close()


def cmd_dashboard(args: argparse.Namespace) -> None:
    store = BirdfyStore(args.db)
    try:
        dash_path = _write_dashboard(store, args)
        print(f"Dashboard rebuilt: {dash_path}")
    finally:
        store.close()


def cmd_download(args: argparse.Namespace) -> None:
    client = BirdfyClient(args.session, lang=args.lang)
    store = BirdfyStore(args.db)
    try:
        media_types = ("pic", "video") if args.type == "both" else (args.type,)
        mres = sync_media(
            client,
            store,
            out_dir=args.out_dir,
            media_types=media_types,
            birds_only=not args.include_non_birds,
            limit=args.limit,
        )
        print(json.dumps(mres, indent=2))
        if not args.no_dashboard:
            dash_path = _write_dashboard(store, args)
            print(f"Dashboard updated: {dash_path}")
    finally:
        client.close()
        store.close()


def cmd_schedule(args: argparse.Namespace) -> None:
    if sys.platform != "darwin":
        print(
            "Built-in `schedule` uses macOS launchd. On Linux, add a cron job instead:\n"
            f"  0 * * * * cd {PROJECT_DIR} && {sys.executable} birdfy_cli.py sync --media {args.media} >> data/sync.log 2>&1",
            file=sys.stderr,
        )
        sys.exit(1)

    uid = os.getuid()
    domain_target = f"gui/{uid}/{LAUNCHD_LABEL}"

    if args.action == "install":
        python_bin = Path(sys.executable).resolve()
        log_path = PROJECT_DIR / "data" / "sync.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        LAUNCHD_PLIST.parent.mkdir(parents=True, exist_ok=True)

        program_args = [
            str(python_bin),
            str(PROJECT_DIR / "birdfy_cli.py"),
        ]
        if getattr(args, "lang_explicit", None) is not None or not getattr(args, "publish", False):
            program_args.extend(["--lang", args.lang])
        program_args.extend([
            "sync",
            "--media",
            args.media,
        ])
        if getattr(args, "publish", False):
            program_args.append("--publish")

        plist_data = {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": program_args,
            "WorkingDirectory": str(PROJECT_DIR),
            "StartInterval": int(args.interval),
            "RunAtLoad": False,
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": {
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            },
        }
        with LAUNCHD_PLIST.open("wb") as f:
            plistlib.dump(plist_data, f)

        subprocess.run(["launchctl", "bootout", domain_target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        res = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(LAUNCHD_PLIST)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            print(f"launchctl bootstrap failed: {res.stderr.strip()}", file=sys.stderr)
            sys.exit(res.returncode)
        print(f"Installed launchd agent: {LAUNCHD_PLIST}")
        print(f"Interval: every {args.interval}s | Media: {args.media} | Lang: {args.lang} | Log: {log_path}")

    elif args.action == "uninstall":
        subprocess.run(["launchctl", "bootout", domain_target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if LAUNCHD_PLIST.exists():
            LAUNCHD_PLIST.unlink()
        print(f"Removed launchd agent: {LAUNCHD_LABEL}")

    elif args.action == "status":
        res = subprocess.run(["launchctl", "print", domain_target], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            print(f"Active ({LAUNCHD_LABEL}) — plist: {LAUNCHD_PLIST}")
            for line in res.stdout.splitlines():
                if any(k in line for k in ("state =", "runs =", "last exit code", "interval")):
                    print(" ", line.strip())
        else:
            print(f"Not loaded ({LAUNCHD_LABEL})")


def main() -> None:
    parser = argparse.ArgumentParser(description="Birdfy Local — private API sync, media archiver & dashboard CLI")
    parser.add_argument("--session", default=str(PROJECT_DIR / ".birdfy-session.json"), help="Path to session JSON")
    parser.add_argument("--db", default=str(PROJECT_DIR / "data/birdfy.db"), help="Path to SQLite database")
    parser.add_argument("--out-dir", default=str(PROJECT_DIR / "data"), help="Output directory for CSV/JSON/HTML/media")
    parser.add_argument(
        "--lang",
        default=None,
        choices=sorted(SUPPORTED_SPECIES_LANGS),
        help="Language for species labels and dashboard UI (default: en, or R2 config lang for publish)",
    )

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Log in with Birdfy email/password or email OTP code")
    p_login.add_argument("--email", help="Birdfy account email")
    p_login.add_argument("--otp", action="store_true", help="Use one-time email verification code instead of password")
    p_login.set_defaults(func=cmd_login)

    p_imp = sub.add_parser("import-ls", help="Import encrypted my.birdfy.com localStorage JSON (for Apple/Facebook login)")
    p_imp.add_argument("input", help="JSON file path or '-' for stdin")
    p_imp.set_defaults(func=cmd_import_ls)

    p_sync = sub.add_parser("sync", help="Sync devices, taxonomy, events & media, then build dashboard")
    p_sync.add_argument("--max-pages", type=int, default=200)
    p_sync.add_argument("--full", action="store_true", default=False, help="Fetch full cloud history and refresh taxonomy instead of incremental sync")
    p_sync.add_argument("--media", choices=["pic", "video", "both", "none"], default="both")
    p_sync.add_argument("--media-limit", type=int, default=None)
    p_sync.add_argument("--include-non-birds", action="store_true", default=False)
    p_sync.add_argument("--publish", action="store_true", default=False, help="Publish dashboard & media to Cloudflare R2 after sync")
    p_sync.add_argument("--r2-config", default=str(PROJECT_DIR / ".birdfy-r2.json"), help="Path to R2 config JSON")
    p_sync.add_argument("--retention-days", type=int, default=None, help="Days of media to keep online (0 = keep all)")
    p_sync.set_defaults(func=cmd_sync)

    p_pub = sub.add_parser("publish", help="Publish Carnet dashboard & recent bird media to private Cloudflare R2")
    p_pub.add_argument("--r2-config", default=str(PROJECT_DIR / ".birdfy-r2.json"), help="Path to R2 config JSON")
    p_pub.add_argument("--retention-days", type=int, default=None, help="Days of media to keep online (default from config or 90; 0 = all)")
    p_pub.add_argument("--dry-run", action="store_true", default=False, help="Show what would be uploaded or pruned without modifying R2")
    p_pub.set_defaults(func=cmd_publish)

    p_stats = sub.add_parser("stats", help="Print JSON summary stats from SQLite")
    p_stats.set_defaults(func=cmd_stats)

    p_dash = sub.add_parser("dashboard", help="Rebuild HTML dashboard offline from SQLite")
    p_dash.set_defaults(func=cmd_dashboard)

    p_dl = sub.add_parser("download", help="Download photos/videos locally before cloud expiration")
    p_dl.add_argument("--limit", type=int, default=None)
    p_dl.add_argument("--type", choices=["pic", "video", "both"], default="both")
    p_dl.add_argument("--include-non-birds", action="store_true", default=False)
    p_dl.add_argument("--no-dashboard", action="store_true", default=False)
    p_dl.set_defaults(func=cmd_download)

    p_sched = sub.add_parser("schedule", help="Manage macOS launchd hourly sync agent")
    p_sched.add_argument("action", choices=["install", "status", "uninstall"])
    p_sched.add_argument("--interval", type=int, default=3600, help="Sync interval in seconds (default: 3600)")
    p_sched.add_argument("--media", choices=["pic", "video", "both", "none"], default="both")
    p_sched.add_argument("--publish", action="store_true", default=False, help="Also publish to R2 after each scheduled sync")
    p_sched.set_defaults(func=cmd_schedule)

    args = parser.parse_args()
    args.lang_explicit = args.lang
    if args.lang is None:
        args.lang = "en"
    args.func(args)


if __name__ == "__main__":
    main()
