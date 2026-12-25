# Plex Intro Uploader

A self-hosted tool that scans your Plex TV library for intro markers and bulk-submits them to [IntroDB](https://introdb.app) and/or [SkipDB](https://skipdb.tv) — helping build community-powered databases of intro timestamps that benefit everyone using apps like Nuvio, Infuse, and Jellyfin.

It finds every episode Plex has already detected an intro for, matches them to IMDB IDs via TMDB, and lets you review and submit them in bulk with a simple web UI.

---

> ⚠️ **Disclaimer: This project is fully vibe-coded.**
>
> It was built entirely with AI assistance and is provided as-is, with absolutely no warranty, guarantee, or liability of any kind. By using this tool you accept that:
>
> - It may break at any time and without notice
> - The author accepts **no liability whatsoever** for any consequences of its use, including but not limited to data loss, API bans, or incorrect timestamp submissions
> - You are responsible for ensuring your use complies with the terms of service of Plex, IntroDB, SkipDB, TMDB, and any other services involved
> - Your API keys are stored locally on your own machine and are your responsibility to keep secure
> - This project is not affiliated with Plex, IntroDB, SkipDB, or TMDB

---

## Prerequisites

- Docker
- A [Plex Media Server](https://www.plex.tv/) with intro markers already scanned
- A [TMDB API key](https://www.themoviedb.org/settings/api) (free)
- At least one of:
  - An [IntroDB API key](https://introdb.app) (free, format: `idb_...`)
  - A [SkipDB API key](https://skipdb.tv/docs) (free, format: `skdb_...`)

## Running with Docker

```bash
docker run -d \
  -p 8080:8000 \
  -v plex-uploader-data:/data \
  --name plex-intro-uploader \
  ghcr.io/bytethecookie/plex-intro-uploader:latest
```

Then open [http://localhost:8080](http://localhost:8080) in your browser.

Or with Docker Compose — create a `docker-compose.yml`:

```yaml
services:
  plex-intro-uploader:
    image: ghcr.io/bytethecookie/plex-intro-uploader:latest
    ports:
      - "8080:8000"
    volumes:
      - plex-uploader-data:/data
    restart: unless-stopped

volumes:
  plex-uploader-data:
```

Then run `docker compose up -d`.

## Configuration

On first run, open the app and enter your credentials in the Settings section:

- **Plex URL** — e.g. `http://192.168.1.100:32400`
- **Plex Token** — find yours [here](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/)
- **TMDB API Key** — from [themoviedb.org](https://www.themoviedb.org/settings/api)
- **IntroDB API Key** — from [introdb.app](https://introdb.app) (format: `idb_...`)
- **SkipDB API Key** — from [skipdb.tv](https://skipdb.tv/docs) (format: `skdb_...`). SkipDB lets you get a key without signing up, but that key is anonymous. Use a key from a **registered SkipDB account** if you want submissions that collide with an already-approved segment to auto-vote it up — voting is rejected for anonymous keys, so with one of those the tool will just report the duplicate instead.
- **Library Name** — the exact name of your TV shows library in Plex

Click **Save** — your config persists in the mounted Docker volume across restarts and image updates.

## Usage

1. Click **Scan** — the tool scans your Plex library for episodes with intro markers and resolves their IMDB IDs
2. Review the results table — select by show, season, or individual episode
3. Choose which destination(s) to submit to — **IntroDB**, **SkipDB**, or both (only enabled once the matching API key is configured)
4. Click **Submit Selected** — submissions are sent with live progress per destination; if one API hits its rate limit, it pauses on its own and resumes when the limit resets (see [Rate Limits](#rate-limits))
5. Use **Retry Failed** to resubmit anything that was rate-limited or errored

## Scheduled Runs

Instead of (or alongside) running things manually, you can turn on **Scheduled Runs** in the app to have it sit in the background and, once a day at a time you choose, automatically scan your configured library and submit anything matched that isn't already fully sent to whichever destinations you've checked. There's no review step — it submits everything eligible, so make sure the destination checkboxes reflect what you actually want sent unattended.

The schedule, destination choices, and a rolling history of recent automatic runs persist in the Docker volume, so they survive container restarts and image updates. A **Run Now** button is also available to trigger the same scan-and-submit immediately, without waiting for the scheduled time.

## Rate Limits

IntroDB and SkipDB each have their own API limits, and each is handled on its own:

- When one API answers `429 Too Many Requests`, only that API pauses. The other one keeps submitting.
- The pause lasts until the limit resets. The tool reads the reset time from the response (`Retry-After`, `X-RateLimit-Reset`/`RateLimit-Reset`, or a `retry_after`/`reset` field in the body). If the API gives no reset time, it waits 60 seconds and doubles that each time it's still limited, up to an hour between tries.
- When the pause ends, it carries on from the same episode, so nothing is skipped as "rate limited". It keeps going until the queue is done.
- Writes are also paced ahead of time: SkipDB documents 30 writes per minute per account, so SkipDB submissions are spaced about 2 seconds apart. IntroDB doesn't publish a number, so it's spaced 1 second apart and otherwise follows its 429 replies.
- The pause state and the unfinished queue are saved in the Docker volume (`rate_limits.json`, `pending_submit.json`). If the container restarts mid-pause, the job resumes on startup and still waits out the remaining pause.
- The UI shows each API's state (running, paused with the resume time, done) and has a **Stop** button. Reloading the page reattaches to a run that's still going, including a scheduled one.
- If an API keeps rate limiting for over 26 hours straight, the job stops waiting on it; whatever is left is picked up by the next scheduled run.

Optional environment variables: `INTRODB_WRITE_INTERVAL` and `SKIPDB_WRITE_INTERVAL` (seconds between writes, defaults `1.0` and `2.1`) and `RATE_LIMIT_GIVE_UP_HOURS` (default `26`).

## Building from Source

```bash
git clone https://github.com/bytethecookie/plex-intro-uploader
cd plex-intro-uploader
docker compose up --build
```
