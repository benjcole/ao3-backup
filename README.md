# Local AO3 Archive & Marked-for-Later Sync

A self-hosted Python web application that looks and functions like **Archive of Our Own (AO3)** and uses your AO3 account's **Marked for Later** list (`/users/<username>/readings?show=to-read`) as the automated source of works to download and archive permanently.

Built for lightweight, full-time headless operation inside an **Alpine Linux LXC container** (native Alpine `apk` packages `py3-jinja2`, `py3-lxml`, `py3-requests`, and SQLite FTS5 — ~25 MB RAM footprint, zero C/Rust build dependencies).

---

## Key Features

- **Dyslexia-Friendly Reader Typography**:
  - Self-hosted **OpenDyslexic** webfonts (`Regular`, `Italic`, `Bold`, `BoldItalic`) bundled directly in `ao3_archive/static/fonts/` so every phone, tablet, or desktop on your LAN renders OpenDyslexic offline without installing fonts.
  - Large default text (`19px` UI base, `~23px` reader prose), generous `2.08` line-height, and wide `1.95em` spacing between paragraphs — plus instant `A−` / `A` / `A+` sizing buttons in the header and built-in AO3 Site Skins (**Default Crimson**, **Reversi Dark Mode**, **Snow Blue**, **Low Vision**).
- **High-Reliability Paced AO3 Sync**:
  - Logs into AO3 via CSRF `authenticity_token` and persists session cookies (`data/ao3_cookies.json`) so restarts and scheduled runs reuse your session without hitting `/users/login`.
  - **One-at-a-Time Pacing (`AO3_MAX_DOWNLOADS_PER_SYNC=1`)**: Checks Marked for Later every 30 minutes and downloads **1 pending work per cycle** by default (with failure rotation, automatic HTTP socket recycling + cooldown after multi-hundred-chapter mega-fics, and `429 Retry-After` backoff) so AO3 never rate-limits your IP.
  - **Lightweight WIP Tracking**: Checks archived Works in Progress via `/works/<id>/navigate` (~20 KB chapter index) with a 12-hour cooldown before downloading full chapters.
  - **Permanent Retention**: Works marked as read or removed from Marked for Later on live AO3 remain permanently in your local archive.
- **Full AO3 Browse, Filter, Search, & Offline Export**:
  - AO3 2×2 required-tags icon grid, comma-separated tag links, right-hand **Include / Exclude** faceted Filter sidebar, **SQLite FTS5** full-text search across chapter prose, reading progress ("Resume Chapter X"), local Bookmarks/Recs, and instant **EPUB 3** / **Standalone HTML** downloads.

---

## Deploying & Updating on Headless Alpine Linux LXC (Git Push / Pull Workflow)

### 1. Push this repo to your Git remote (GitHub / Forgejo / Gitea / LAN bare repo)
From your PC:
```bash
git remote add origin <your-git-repo-url>
git push -u origin main
```
*(Note: `.env`, `data/`, and `ao3_cookies.json` are excluded via `.gitignore` so your credentials and SQLite archive are never pushed to Git.)*

### 2. First-time install on your Alpine Linux LXC container
SSH/console into your Alpine LXC as `root`:
```sh
apk add --no-cache git
git clone <your-git-repo-url> /opt/ao3-backup
cd /opt/ao3-backup
sh deploy/alpine-lxc-install.sh
```
Then add your AO3 credentials once and restart:
```sh
vi /opt/ao3-backup/.env
rc-service ao3-backup restart
```
*(Optional: if you want to copy your already-downloaded `data/archive.sqlite3` and `data/ao3_cookies.json` from this PC to the LXC so it doesn't have to re-download your initial works: `scp data/* root@<lxc-ip>:/opt/ao3-backup/data/ && ssh root@<lxc-ip> "chown -R ao3:ao3 /opt/ao3-backup/data && rc-service ao3-backup restart"`)*

### 3. Updating later via `git push` / `git pull`
Whenever you make changes on your PC and `git push`:
1. On your PC:
   ```bash
   git add -A && git commit -m "Update archive" && git push
   ```
2. Inside your Alpine LXC container, run the installed one-word updater:
   ```sh
   ao3-backup-update
   ```
   `ao3-backup-update` runs `git -C /opt/ao3-backup pull --ff-only`, preserves `.env` and `data/`, runs the unit test suite, and restarts the `ao3-backup` OpenRC service cleanly.

---

## Running Locally

```bash
cp .env.example .env
# Set AO3_USERNAME and AO3_PASSWORD in .env
python3 run.py
```
- Web UI: `http://localhost:8000`
- Sync & Settings: `http://localhost:8000/sync`
- Healthcheck JSON: `http://localhost:8000/healthz`
- One-shot CLI sync (1 work): `python3 run.py --sync-now`
- One-shot CLI sync (all pending): `python3 run.py --sync-now --sync-all`
