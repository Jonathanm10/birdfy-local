# birdfy-local

Local archiver, data exporter, and HTML dashboard for **Birdfy** (Netvue) smart bird feeders — built with **zero external dependencies** (Python 3.10+ standard library only).

Keep full ownership of your feeder's detection history, photos, and MP4 videos before Birdfy's 30-day cloud retention deletes them.

## Features

- **Full event history sync** into SQLite (`data/birdfy.db`), CSV (`data/events.csv`), and JSON (`data/events.json`).
- **Incremental media archiver** for 1080p photos and MP4 clips (`data/media/YYYY-MM-DD/`), plus fast local thumbnails (`data/thumbs/`).
- **Carnet** opens the latest day with bird visits in `data/dashboard.html`. Choose a date, expand a species, or play a local clip. The charts and filterable gallery remain available below the journal.
- **Multi-language species names**: pulls Birdfy's official species translations (`--lang en`, `fr`, `de`, `es`, `it`, `nl`, `pt`, `ja`, `zh`, etc.).
- **All Birdfy login flows**: email + password, email one-time code (`--otp`), or browser session import (`import-ls`) for **Sign in with Apple / Facebook**.
- **Automatic token refresh** (`auth/refreshtoken`) + built-in hourly **macOS `launchd`** scheduler (and cron snippet for Linux).

## Requirements

- Python 3.10+ (no `pip install` needed)
- Optional: macOS `sips` (built-in) is used automatically to resize thumbnails; on Linux, full photos are copied as fallback.

## Quick Start

### 1. Authenticate

**Option A — Email & password**
```bash
python3 birdfy_cli.py login
```

**Option B — Email one-time verification code**
```bash
python3 birdfy_cli.py login --otp
```

**Option C — Sign in with Apple / Facebook (via `my.birdfy.com`)**
1. Sign in to [my.birdfy.com](https://my.birdfy.com) in your browser.
2. Open DevTools Console and copy your encrypted session:
   ```js
   copy(JSON.stringify({ user_info: localStorage.user_info, udid: localStorage.udid }))
   ```
3. Import it into `.birdfy-session.json` (`chmod 600`, gitignored):
   ```bash
   # macOS
   pbpaste | python3 birdfy_cli.py import-ls -

   # Linux (xclip)
   xclip -o -selection clipboard | python3 birdfy_cli.py import-ls -
   ```

### 2. Sync & open the dashboard

```bash
# Sync all devices, events, photos, and videos, then generate CSV/JSON/HTML
python3 birdfy_cli.py sync

# Or use another language (e.g. French species names & UI)
python3 birdfy_cli.py --lang fr sync

# Open the generated dashboard in your browser
open data/dashboard.html        # macOS
xdg-open data/dashboard.html    # Linux
```

Keep the `media/` and `thumbs/` folders beside the dashboard when you move the archive. The page uses relative links to open photos and clips offline.

## CLI Reference

```bash
# Sync events only (skip downloading photos/videos)
python3 birdfy_cli.py sync --media none

# Sync events + photos only (lighter disk usage)
python3 birdfy_cli.py sync --media pic

# Download missing videos later (optionally capped)
python3 birdfy_cli.py download --type video --limit 25

# Rebuild dashboard offline from SQLite
python3 birdfy_cli.py --lang fr dashboard

# Print JSON summary stats
python3 birdfy_cli.py stats
```

## Automatic Hourly Sync

### macOS (`launchd`)

```bash
# Install hourly background sync (catches up automatically after sleep)
python3 birdfy_cli.py --lang en schedule install --interval 3600 --media both

# Check status
python3 birdfy_cli.py schedule status

# Uninstall
python3 birdfy_cli.py schedule uninstall
```

Logs are written to `data/sync.log`.

### Linux (`cron`)

```cron
0 * * * * cd /path/to/birdfy-local && /usr/bin/python3 birdfy_cli.py sync --media both >> data/sync.log 2>&1
```

## Local Output Layout

All runtime data is gitignored by default:

```text
.birdfy-session.json          # Local auth session (chmod 600, auto-refreshed)
data/
  birdfy.db                   # SQLite DB (devices, species_taxonomy, events, event_species)
  events.csv                  # Flat CSV export for spreadsheets / pandas
  events.json                 # Structured JSON export
  dashboard.html              # Self-contained interactive dashboard
  media/YYYY-MM-DD/*.jpg|mp4  # Archived original captures
  thumbs/*.jpg                # 420px gallery thumbnails
  sync.log                    # Scheduled sync logs
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Disclaimer

This is an **unofficial**, community-built tool and is **not affiliated with, endorsed by, or supported by Birdfy or Netvue**. It interacts with the same endpoints used by the official `my.birdfy.com` web portal. Use it only with your own account, keep polling intervals reasonable (e.g., hourly), and note that upstream API changes may require updates.

## License

MIT — see [LICENSE](LICENSE).
