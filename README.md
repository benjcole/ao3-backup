# Local AO3 Archive & Marked-for-Later Sync

A self-hosted Python web application that looks and functions like **Archive of Our Own (AO3)** and uses your AO3 account's **Marked for Later** list (`/users/<username>/readings?show=to-read`) as the automated source of works to download, update, and archive permanently.

Designed for lightweight, 24/7 headless operation inside an **Alpine Linux LXC container** using native Alpine packages (`py3-jinja2`, `py3-lxml`, `py3-requests`) and built-in **SQLite FTS5** (~25–40 MB RAM footprint, zero C/Rust compilation required).

---

## Features

### 1. Dyslexia-Friendly & Fully Customizable Reader
- **Bundled OpenDyslexic Webfonts**: Self-hosted `OpenDyslexic` (`Regular`, `Italic`, `Bold`, `BoldItalic`) in `ao3_archive/static/fonts/` so every phone, tablet, or PC on your network renders OpenDyslexic offline without installing fonts.
- **Server-Wide Typography Controls** (`/sync`):
  - **Font Family**: `OpenDyslexic (Dyslexia-Friendly)`, `Verdana / Clean Sans-Serif`, `Georgia / Classic Book Serif`, `Device System UI Font`, or `Monospace`.
  - **Numeric Font Size (`px`)**: Exact pixel size (`12`–`36`, default `19`), plus quick per-device **`A−` / `A` / `A+`** buttons in the top header.
  - **Numeric Line & Paragraph Spacing**: Configurable **Line Spacing** (`1.35`–`2.80`, default `2.08`) and **Paragraph Spacing (`em`)** (`0.80`–`3.50`, default `1.95`).
- **6 Built-In AO3 Site Skins**:
  - **Default (AO3 Crimson)**
  - **Reversi (AO3 Dark Mode)**
  - **Warm Sepia (Paper)** — low-glare cream background for daytime/tablet reading
  - **OLED Pure Black** — true `#000000` background for nighttime phone reading
  - **Snow Blue** & **Low Vision Default**

### 2. Mobile, Tablet, & Offline PWA Support
- **Responsive Phone & Tablet Layout**: Dedicated breakpoints for tablets (`≤1024px`) and phones (`≤640px`), viewport-clamped popovers, and triple-layer unbroken-string wrapping (`overflow-wrap: anywhere`, non-breaking space normalization, and text-node `<wbr>` soft breaks) so long divider lines or character runs never cause horizontal scrolling.
- **Cloudflare & Mobile Cache Busting**: Automatic SHA-256 content hashes (`/static/css/ao3.css?v=...`) ensure reverse proxies (like Cloudflare Tunnel) and mobile browsers immediately load updated stylesheets after deployments.
- **Installable PWA & Offline Pre-Caching**: Includes `/manifest.webmanifest` and `/sw.js` for **Add to Home Screen** full-screen app mode on Android/iOS, automatically pre-caching the next 3 chapters (`N+1..N+3`) in the background as you read so `Next Chapter →` works even when mobile signal drops.

### 3. Cross-Device Reading Progress, Bookmarks, & History Reset
- **Exact Mid-Chapter Scroll Sync**: Automatically saves your exact scroll percentage (`0–100%`) to SQLite while reading (and via `navigator.sendBeacon` when locking your phone or switching tabs). Switch devices anytime and tap **`Resume Ch. X (64%)`** or **`Jump to 64% ↓`** to pick up at the same spot.
- **Live Progress Bar & Read-Time Estimates**: Pinned top-of-screen chapter progress bar, estimated reading times (`~18 min read` / `~4.5 hr`), and overall work completion percentage.
- **"New Chapters Unread" Shelf**: Tracks how many chapters a WIP had when you last visited and highlights newly synced chapters at the top of the Home page (`+N new ch!`).
- **Local Bookmarks, Recs, & Kudos**: Save personal notes, custom bookmarker tags, and **♥ Recs**, and filter them on `/bookmarks`.
- **Remove from History & Reset**: One-click **Remove from History & Reset** / **Reset History** button on work cards, the Reading History page, and the reader bar clears all local reading history, chapter/scroll progress, kudos, and bookmarks for a book **without** removing the downloaded book from your server.

### 4. Adaptive Two-Speed AO3 Sync & Incremental WIP Delta Updates
- **Persistent AO3 Session**: Authenticates via AO3's CSRF `authenticity_token` flow (with optional `_otwarchive_session` cookie override) and caches cookies in `data/ao3_cookies.json` so scheduled runs don't repeatedly hit `/users/login`.
- **Two-Speed Adaptive Scheduler** (`AO3_MAX_DOWNLOADS_PER_SYNC=1`):
  - **Catch-Up Mode (~3 min)**: When multiple works are waiting in your backlog, pulls **1 work every ~3–3.5 minutes** (with extra cooldown after `>300k`-word mega-fics), reuses the cached queue without re-scanning Marked for Later between pulls, and orders **smallest-word-count first** with failure rotation.
  - **Idle Mode (30 min)**: Once caught up, checks Marked for Later quietly every 30 minutes.
  - **Rate-Limit Cooldown (45+ min)**: Automatically backs off if AO3 ever returns HTTP `429 Retry-After`, and recycles HTTP keep-alive sockets after large transfers.
- **Incremental Single-Chapter Delta Sync for Large WIPs**: When an archived multi-chapter WIP (`≥3` chapters) posts new chapters, verifies chapter IDs via `/works/<id>/navigate` (~20 KB) and downloads **only the newly added chapter page(s)** (~35 KB) instead of re-downloading multi-megabyte full works.
- **Full-Series Auto-Complete**: Click **Sync All Parts** / **Download All Parts of This Series** on any work or `/series/<id>` page to queue every missing part of an AO3 series into Catch-Up sync.
- **Permanent Retention**: Marking a fic as read or removing it from Marked for Later on live AO3 never deletes it from your local archive.

### 5. Import Non-AO3 EPUB Books (`/import`)
- **Universal EPUB 2 & EPUB 3 Importer**: Upload single or multiple `.epub` novels, webnovels, or fanfics from any source (Calibre, WebToEpub, FanFicFare, FicHub, RoyalRoad, Standard Ebooks, or non-DRM novels) via `/import`.
- Extracts chapters, TOC headings (`nav.xhtml` & `toc.ncx`), Dublin Core metadata/subjects, and embedded illustrations into your local SQLite + `FTS5` full-text search library so imported books work with OpenDyslexic, all 6 site skins, cross-device mid-chapter scroll sync, bookmarks, and history reset.
- **In-Place Updates & Editable Metadata**: Re-uploading a newer EPUB of the same Title + Author updates chapters in place while preserving your reading progress (and triggers **New Chapters Unread**). Imported books can also have their title, author, rating, fandoms, tags, and summary edited anytime right on the book page, and can be filtered via **Book Source** (`All` / `AO3 Only` / `Imported EPUBs Only`).

### 6. Full AO3 Browse, Filter, FTS5 Search, & Offline Backups
- Authentic AO3 2×2 required-tags icon grid, comma-separated tag links, Fandoms directory (`/media`), Tag/Author/Series pages, and Advanced Search (`/works/search`).
- Right-hand **Sort and Filter** sidebar with **Include** and **Exclude** faceted tag counts (Ratings, Warnings, Categories, Fandoms, Characters, Relationships, Additional Tags), Crossovers, Completion Status, Word Count range, Date range, and **SQLite FTS5** full-text search across titles, tags, summaries, and full chapter prose.
- Instant offline **EPUB 3** and **Standalone HTML** exports per work, plus a one-click **Download Full Archive Backup (`.sqlite3`)** snapshot button on `/sync`.

---

## Configuration (`.env`)

Copy `.env.example` to `.env` (or configure directly in the Web UI at `/sync`):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AO3_USERNAME` | *(required)* | Your AO3 account username |
| `AO3_PASSWORD` | *(required)* | Your AO3 account password |
| `AO3_SESSION_COOKIE` | *(empty)* | Optional `_otwarchive_session` browser cookie override |
| `AO3_HOST` | `0.0.0.0` | HTTP bind address |
| `AO3_PORT` | `8000` | HTTP bind port |
| `AO3_DATA_DIR` | `./data` | Directory storing `archive.sqlite3` and `ao3_cookies.json` |
| `AO3_SYNC_INTERVAL_MINUTES` | `30` | Idle polling interval in minutes (`0` = disable auto-sync) |
| `AO3_CATCHUP_INTERVAL_SECONDS` | `180` | Faster spacing (seconds) while backlog items remain queued |
| `AO3_MAX_DOWNLOADS_PER_SYNC` | `1` | Max works downloaded per cycle (`1` recommended; `0` = unlimited) |
| `AO3_WIP_CHECK_COOLDOWN_HOURS` | `12` | Minimum hours between re-checking an archived WIP |
| `AO3_CHECK_WIPS` | `true` | Check incomplete works in the archive for new chapters |
| `AO3_SYNC_ON_STARTUP` | `true` | Run an initial sync 3 seconds after server startup |
| `AO3_REQUEST_DELAY_SECONDS` | `6` | Base polite delay (plus jitter) between AO3 HTTP requests |

*(Note: `.env`, `data/`, `*.sqlite3*`, and `*cookies*.json` are gitignored so credentials and downloaded fics are never committed to Git.)*

---

## Deploying & Updating on Headless Alpine Linux LXC

### 1. First-Time Install on Alpine LXC
Inside your Alpine Linux LXC container as `root`:

```sh
apk update && apk add --no-cache git openssh-client
git clone https://github.com/benjcole/ao3-backup.git /opt/ao3-backup
cd /opt/ao3-backup
sh deploy/alpine-lxc-install.sh
```
*(If your GitHub repository is Private, generate a read-only SSH Deploy Key first with `ssh-keygen -t ed25519 -f /root/.ssh/id_ed25519 -N ""`, add `/root/.ssh/id_ed25519.pub` under GitHub **Settings → Deploy keys**, and clone `git@github.com:benjcole/ao3-backup.git`.)*

Add your AO3 credentials and restart:
```sh
vi /opt/ao3-backup/.env
rc-service ao3-backup restart
```

### 2. Updating via `git push` / `ao3-backup-update`
1. **On your development PC**:
   ```bash
   git add -A
   git commit -m "Describe update"
   git push
   ```
2. **On your Alpine LXC container**:
   ```sh
   ao3-backup-update
   ```
   `ao3-backup-update` runs `git -C /opt/ao3-backup pull --ff-only`, preserves `/opt/ao3-backup/.env` and `/opt/ao3-backup/data/`, runs the unit test suite, and restarts the OpenRC `ao3-backup` service.

### 3. Useful Alpine LXC Commands
- Check service status: `rc-service ao3-backup status`
- Watch live logs: `tail -f /var/log/ao3-backup.log`
- JSON health check: `http://<lxc-ip>:8000/healthz`

---

## Running Locally & Testing

```bash
cp .env.example .env
# Edit .env with AO3_USERNAME and AO3_PASSWORD
python3 run.py
```

- **Web UI**: `http://localhost:8000`
- **Sync & Settings**: `http://localhost:8000/sync`
- **One-shot CLI sync (1 work)**: `python3 run.py --sync-now`
- **One-shot CLI sync (all pending)**: `python3 run.py --sync-now --sync-all`
- **Run unit & integration tests**:
  ```bash
  python3 -m unittest discover -s tests -v
  ```
