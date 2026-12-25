from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional, List
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import httpx
import asyncio
import os
import re
import uuid
import json
import logging
from pathlib import Path

CONFIG_FILE       = Path(os.environ.get("CONFIG_DIR", ".")) / "config.json"
SUBMITTED_FILE    = Path(os.environ.get("CONFIG_DIR", ".")) / "submitted.json"
SCHEDULE_LOG_FILE = Path(os.environ.get("CONFIG_DIR", ".")) / "schedule_log.json"
SCHEDULE_LOG_LIMIT = 20
# Per-API pause state ("IntroDB is paused until X") — kept on disk so a container restart in the
# middle of a long pause doesn't immediately hammer the API again.
RATE_STATE_FILE   = Path(os.environ.get("CONFIG_DIR", ".")) / "rate_limits.json"
# Submission jobs that haven't finished yet (the remaining episode/destination pairs), so a restart
# picks the job back up instead of silently dropping the rest of the queue.
PENDING_FILE      = Path(os.environ.get("CONFIG_DIR", ".")) / "pending_submit.json"

def _load_submitted() -> dict:
    try:
        if SUBMITTED_FILE.exists():
            data = json.loads(SUBMITTED_FILE.read_text())
            # Migrate legacy keys (pre-destination tracking) to the "introdb:" namespace
            legacy_keys = [k for k in data if k.count(":") == 2]
            if legacy_keys:
                for k in legacy_keys:
                    data[f"introdb:{k}"] = data.pop(k)
                SUBMITTED_FILE.write_text(json.dumps(data, indent=2))
            return data
    except Exception:
        pass
    return {}

def _mark_submitted(
    destination: str, imdb_id: str, season: int, episode: int,
    external_id: Optional[str] = None, duration_ms: Optional[int] = None,
) -> None:
    from datetime import datetime, timezone
    data = _load_submitted()
    key = f"{destination}:{imdb_id}:{season}:{episode}"
    entry = {"at": datetime.now(timezone.utc).isoformat()}
    if external_id is not None:
        entry["id"] = external_id
    if duration_ms is not None:
        entry["duration_ms"] = duration_ms
    data[key] = entry
    SUBMITTED_FILE.parent.mkdir(parents=True, exist_ok=True)
    SUBMITTED_FILE.write_text(json.dumps(data, indent=2))

def _was_submitted(submitted: dict, destination: str, imdb_id: str, season: int, episode: int) -> bool:
    return f"{destination}:{imdb_id}:{season}:{episode}" in submitted

def _submitted_entry(submitted: dict, destination: str, imdb_id: str, season: int, episode: int) -> Optional[dict]:
    entry = submitted.get(f"{destination}:{imdb_id}:{season}:{episode}")
    return entry if isinstance(entry, dict) else None

def _load_schedule_log() -> list:
    try:
        if SCHEDULE_LOG_FILE.exists():
            return json.loads(SCHEDULE_LOG_FILE.read_text())
    except Exception:
        pass
    return []

def _append_schedule_log(entry: dict) -> None:
    log = _load_schedule_log()
    log.insert(0, entry)
    log = log[:SCHEDULE_LOG_LIMIT]
    SCHEDULE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULE_LOG_FILE.write_text(json.dumps(log, indent=2))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Plex Intro Uploader")

scan_tasks = {}
submit_tasks = {}

scheduler = AsyncIOScheduler()
schedule_state = {"running": False}

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

@app.exception_handler(404)
async def not_found_handler(request: Request, exc: Exception):
    return JSONResponse(status_code=404, content={"detail": "Not found"})

# --- Models ---

class ScanRequest(BaseModel):
    library_name: str
    tmdb_api_key: str
    plex_url: str = ""
    plex_token: str = ""
    dry_run: Optional[bool] = None

class ScanResponse(BaseModel):
    task_id: str
    message: str

class LogEntry(BaseModel):
    status: str
    message: str

class ScanProgress(BaseModel):
    current: int
    total: int
    percent: float

class EpisodeResult(BaseModel):
    show_title: Optional[str] = None
    title: str
    season: int
    episode: int
    tvdb_id: str
    imdb_id: Optional[str] = None
    intro_start: Optional[float] = None
    intro_end: Optional[float] = None
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    duration_ms: Optional[int] = None
    status: str
    message: str
    previously_submitted_introdb: bool = False
    previously_submitted_skipdb: bool = False
    # duration_ms that was recorded on the existing SkipDB submission, if any (None means
    # either not submitted yet, or submitted without a duration and eligible for backfill)
    skipdb_submitted_duration_ms: Optional[int] = None

class ScanStatus(BaseModel):
    status: str
    progress: ScanProgress
    log: List[LogEntry] = []
    results: List[EpisodeResult] = []

class SubmitEpisode(BaseModel):
    imdb_id: str
    season: int
    episode: int
    title: str
    start_ms: int
    end_ms: int
    duration_ms: Optional[int] = None
    # Overrides SubmitRequest.destinations for just this episode (used to retry only
    # the destinations that previously failed, without resubmitting to ones that succeeded)
    destinations: Optional[List[str]] = None

class SubmitRequest(BaseModel):
    introdb_api_key: Optional[str] = None
    skipdb_api_key: Optional[str] = None
    destinations: List[str] = []  # default destinations, subset of "introdb", "skipdb"
    episodes: List[SubmitEpisode]

class SubmitResult(BaseModel):
    title: str
    season: int
    episode: int
    destination: str
    # submitted | rejected | rate_limited | error
    status: str
    message: str
    http_status: Optional[int] = None
    external_id: Optional[str] = None

class SubmitStartResponse(BaseModel):
    task_id: str
    total: int

class DestinationProgress(BaseModel):
    destination: str
    # running | paused | done | gave_up | cancelled
    state: str
    total: int
    done: int
    paused_until: Optional[str] = None
    seconds_left: int = 0
    reason: str = ""

class SubmitTaskStatus(BaseModel):
    status: str   # pending | running | completed | cancelled
    current: int
    total: int
    percent: float
    results: List[SubmitResult] = []
    destinations: List[DestinationProgress] = []
    source: str = "manual"

# --- Scan background task ---

async def scan_library_task(
    task_id: str,
    plex_url: str,
    plex_token: str,
    library_name: str,
    tmdb_api_key: str,
):
    task = scan_tasks[task_id]
    task["status"] = "running"
    plex_headers = {"X-Plex-Token": plex_token, "Accept": "application/json"}
    imdb_id_cache: dict = {}  # tmdb_show_id -> imdb_id
    submitted = _load_submitted()

    async with httpx.AsyncClient(timeout=30.0, verify=False) as client:
        try:
            lib_resp = await client.get(f"{plex_url}/library/sections", headers=plex_headers)
            lib_resp.raise_for_status()

            show_section = None
            for section in lib_resp.json().get("MediaContainer", {}).get("Directory", []):
                if section.get("type") == "show" and section.get("title") == library_name:
                    show_section = section
                    break

            if not show_section:
                task["status"] = "failed"
                task["log"].append(LogEntry(status="failed", message=f"Library '{library_name}' not found"))
                return

            library_key = show_section["key"]

            items_resp = await client.get(
                f"{plex_url}/library/sections/{library_key}/all",
                headers=plex_headers,
                params={"type": 4, "includeMarkers": 1, "includeGuids": 1,
                        "X-Plex-Container-Start": 0, "X-Plex-Container-Size": 1000}
            )
            items_resp.raise_for_status()
            episodes = items_resp.json().get("MediaContainer", {}).get("Metadata", [])
            task["total"] = len(episodes)

            if task["total"] == 0:
                task["status"] = "completed"
                return

            for idx, episode in enumerate(episodes):
                task["current"] = idx + 1
                task["percent"] = round(((idx + 1) / task["total"]) * 100)

                title = episode.get("title", "Unknown")
                parent_title = episode.get("grandparentTitle", episode.get("parentTitle", "Unknown Show"))
                season = episode.get("parentIndex", 0)
                number = episode.get("index", 0)
                rating_key = episode.get("ratingKey", "")

                guids = episode.get("Guid", [])
                tvdb_id = None
                for g in guids:
                    m = re.search(r"tvdb://(\d+)", g.get("id", ""))
                    if m:
                        tvdb_id = m.group(1)
                        break

                ep_ref = f"{parent_title} - S{str(season).zfill(2)}E{str(number).zfill(2)}"
                task["log"].append(LogEntry(
                    status="pending",
                    message=f"<span class='episode-ref'>{ep_ref}</span> — {title}"
                ))

                try:
                    if not tvdb_id:
                        task["log"].append(LogEntry(
                            status="failed",
                            message=f"No TVDB ID in Guids: {[g.get('id') for g in guids]}"
                        ))
                        task["results"].append(EpisodeResult(
                            show_title=parent_title, title=title, season=season, episode=number,
                            tvdb_id="", status="failed", message="No TVDB ID found"
                        ))
                        continue

                    ep_resp = await client.get(
                        f"{plex_url}/library/metadata/{rating_key}",
                        headers=plex_headers,
                        params={"includeMarkers": 1}
                    )
                    ep_resp.raise_for_status()
                    ep_meta = ep_resp.json().get("MediaContainer", {})
                    if isinstance(ep_meta, dict):
                        ep_meta = ep_meta.get("Metadata", [{}])[0]
                    else:
                        ep_meta = {}
                    markers = ep_meta.get("Marker", [])
                    intro_marker = next((m for m in markers if m.get("type") == "intro"), None)
                    duration_ms = ep_meta.get("duration")

                    if not intro_marker or not intro_marker.get("startTimeOffset") or not intro_marker.get("endTimeOffset"):
                        marker_types = [m.get("type") for m in markers]
                        task["log"].append(LogEntry(
                            status="skipped",
                            message=f"No intro marker <span class='detail'>({len(markers)} markers: {marker_types})</span>"
                        ))
                        task["results"].append(EpisodeResult(
                            show_title=parent_title, title=title, season=season, episode=number,
                            tvdb_id=tvdb_id, status="skipped", message="No intro markers found"
                        ))
                        continue

                    intro_start = round(intro_marker["startTimeOffset"] / 1000, 1)
                    intro_end = round(intro_marker["endTimeOffset"] / 1000, 1)
                    start_ms = intro_marker["startTimeOffset"]
                    end_ms = intro_marker["endTimeOffset"]

                    tmdb_resp = await client.get(
                        f"https://api.themoviedb.org/3/find/{tvdb_id}",
                        params={"external_source": "tvdb_id", "api_key": tmdb_api_key}
                    )
                    tmdb_resp.raise_for_status()
                    tmdb_data = tmdb_resp.json()

                    tmdb_show_id = None
                    ep_results = tmdb_data.get("tv_episode_results", [])
                    if ep_results:
                        tmdb_show_id = ep_results[0].get("show_id")
                    else:
                        show_results = tmdb_data.get("tv_results", [])
                        if show_results:
                            tmdb_show_id = show_results[0]["id"]

                    if not tmdb_show_id:
                        task["log"].append(LogEntry(
                            status="failed",
                            message=f"No TMDB match for TVDB ID {tvdb_id}"
                        ))
                        task["results"].append(EpisodeResult(
                            show_title=parent_title, title=title, season=season, episode=number,
                            tvdb_id=tvdb_id, status="failed", message="No TMDB match"
                        ))
                        continue

                    # Get IMDB ID from TMDB (cached per show to minimise API calls)
                    imdb_id = imdb_id_cache.get(tmdb_show_id)
                    if not imdb_id:
                        ext_resp = await client.get(
                            f"https://api.themoviedb.org/3/tv/{tmdb_show_id}/external_ids",
                            params={"api_key": tmdb_api_key}
                        )
                        ext_resp.raise_for_status()
                        imdb_id = ext_resp.json().get("imdb_id")
                        if imdb_id:
                            imdb_id_cache[tmdb_show_id] = imdb_id

                    if not imdb_id:
                        task["log"].append(LogEntry(
                            status="failed",
                            message=f"No IMDB ID for TMDB show {tmdb_show_id}"
                        ))
                        task["results"].append(EpisodeResult(
                            show_title=parent_title, title=title, season=season, episode=number,
                            tvdb_id=tvdb_id, status="failed", message="No IMDB ID found"
                        ))
                        continue

                    skipdb_entry = _submitted_entry(submitted, "skipdb", imdb_id, season, number)

                    task["log"].append(LogEntry(
                        status="matched",
                        message=f"<span class='intro-time'>{intro_start}s – {intro_end}s</span> → {imdb_id} S{season}E{number}"
                    ))
                    task["results"].append(EpisodeResult(
                        show_title=parent_title,
                        title=title,
                        season=season,
                        episode=number,
                        tvdb_id=tvdb_id,
                        imdb_id=imdb_id,
                        intro_start=intro_start,
                        intro_end=intro_end,
                        start_ms=start_ms,
                        end_ms=end_ms,
                        duration_ms=duration_ms,
                        status="matched",
                        message="Ready to submit",
                        previously_submitted_introdb=_was_submitted(submitted, "introdb", imdb_id, season, number),
                        previously_submitted_skipdb=_was_submitted(submitted, "skipdb", imdb_id, season, number),
                        skipdb_submitted_duration_ms=skipdb_entry.get("duration_ms") if skipdb_entry else None,
                    ))

                except Exception as ep_err:
                    task["log"].append(LogEntry(status="failed", message=f"Error: {str(ep_err)[:100]}"))
                    task["results"].append(EpisodeResult(
                        show_title=parent_title, title=title, season=season, episode=number,
                        tvdb_id="", status="failed", message=str(ep_err)[:100]
                    ))

            task["status"] = "completed"

        except Exception as err:
            task["status"] = "failed"
            task["log"].append(LogEntry(status="failed", message=f"Scan error: {str(err)}"))

# --- Per-API rate limiting ---
#
# Each destination (IntroDB, SkipDB) gets its own gate. When one of them answers 429, only that
# gate closes: work for the other destination keeps flowing, and the paused one waits until its
# limit resets and then carries on from the same episode — nothing is dropped as "rate limited".
#
# Known limits: SkipDB documents 30 writes/min per account and 120 reads/min (skipdb.tv/docs).
# IntroDB doesn't publish numbers, so it's paced gently and otherwise driven by its 429 replies.

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import time

# Minimum seconds between write calls per destination (proactive pacing, so we rarely hit a 429).
WRITE_INTERVAL = {
    "introdb": float(os.environ.get("INTRODB_WRITE_INTERVAL", "1.0")),
    "skipdb":  float(os.environ.get("SKIPDB_WRITE_INTERVAL", "2.1")),  # 30/min documented
}
# When a 429 carries no hint of when the limit resets: 60s, then doubling, up to an hour.
UNHINTED_PAUSE_START = 60
UNHINTED_PAUSE_MAX = 3600
# A destination that has been continuously rate limited this long is given up on for this job;
# its remaining items are reported as rate_limited and the next scheduled run picks them up.
GIVE_UP_AFTER = float(os.environ.get("RATE_LIMIT_GIVE_UP_HOURS", "26")) * 3600
# Small cushion past the advertised reset, so we don't arrive a hair early and get a fresh 429.
RESET_BUFFER = 2

DEST_LABELS = {"introdb": "IntroDB", "skipdb": "SkipDB"}

class RateLimitGaveUp(Exception):
    pass

class JobCancelled(Exception):
    pass

def _parse_reset_value(raw, now: float) -> Optional[float]:
    """Turn one reset hint (header or body field) into seconds-from-now. Accepts delta-seconds,
    epoch seconds/milliseconds, ISO-8601 timestamps and HTTP-dates."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        num = float(text)
        if num > 1e12:      # epoch milliseconds
            return num / 1000 - now
        if num > 1e9:       # epoch seconds
            return num - now
        return num          # delta seconds
    except ValueError:
        pass
    for parse in (
        lambda t: datetime.fromisoformat(t.replace("Z", "+00:00")),
        parsedate_to_datetime,
    ):
        try:
            dt = parse(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp() - now
        except Exception:
            continue
    return None

def _reset_hint_seconds(resp: httpx.Response) -> Optional[float]:
    """How long the API told us to wait, if it said at all."""
    now = time.time()
    hints = []
    for name in ("Retry-After", "X-RateLimit-Reset", "RateLimit-Reset", "X-Rate-Limit-Reset",
                 "X-RateLimit-Reset-After"):
        val = _parse_reset_value(resp.headers.get(name), now)
        if val is not None:
            hints.append(val)
    try:
        body = resp.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        nested = body.get("error") if isinstance(body.get("error"), dict) else {}
        for src in (body, nested):
            for key in ("retry_after", "retryAfter", "retry_after_seconds", "reset", "reset_at",
                        "resetAt", "reset_in", "resets_at", "resetsAt"):
                val = _parse_reset_value(src.get(key), now)
                if val is not None:
                    hints.append(val)
    hints = [h for h in hints if h > 0]
    # If several hints disagree, trust the longest — arriving early just earns another 429.
    return max(hints) if hints else None

def _load_rate_state() -> dict:
    try:
        if RATE_STATE_FILE.exists():
            return json.loads(RATE_STATE_FILE.read_text())
    except Exception:
        pass
    return {}

def _atomic_write_json(path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

def _save_rate_state() -> None:
    try:
        _atomic_write_json(RATE_STATE_FILE, {d: g.to_state() for d, g in rate_gates.items()})
    except Exception as e:
        logger.warning(f"Could not save rate-limit state: {e}")

class RateGate:
    def __init__(self, destination: str, state: Optional[dict] = None):
        state = state or {}
        self.destination = destination
        self.paused_until: float = float(state.get("paused_until") or 0)
        self.reason: str = state.get("reason") or ""
        self.strikes: int = int(state.get("strikes") or 0)
        self.limited_since: Optional[float] = state.get("limited_since")
        self.last_write: float = 0.0
        self.lock = asyncio.Lock()

    def to_state(self) -> dict:
        return {
            "paused_until": self.paused_until,
            "reason": self.reason,
            "strikes": self.strikes,
            "limited_since": self.limited_since,
        }

    def remaining(self) -> float:
        return max(0.0, self.paused_until - time.time())

    def status(self) -> dict:
        rem = self.remaining()
        return {
            "destination": self.destination,
            "paused": rem > 0,
            "paused_until": datetime.fromtimestamp(self.paused_until, timezone.utc).isoformat() if rem > 0 else None,
            "seconds_left": round(rem),
            "reason": self.reason if rem > 0 else "",
        }

    async def wait_open(self, cancel: Optional[asyncio.Event] = None) -> None:
        while True:
            rem = self.remaining()
            if rem <= 0:
                return
            if cancel is not None and cancel.is_set():
                raise JobCancelled()
            # Sleep in short slices so cancel and status stay responsive during an hours-long pause.
            await asyncio.sleep(min(rem, 5))

    async def pace(self) -> None:
        async with self.lock:
            gap = WRITE_INTERVAL.get(self.destination, 1.0) - (time.monotonic() - self.last_write)
            if gap > 0:
                await asyncio.sleep(gap)
            self.last_write = time.monotonic()

    def on_rate_limited(self, resp: httpx.Response) -> float:
        now = time.time()
        if self.limited_since is None:
            self.limited_since = now
        if now - self.limited_since > GIVE_UP_AFTER:
            raise RateLimitGaveUp(
                f"{DEST_LABELS.get(self.destination, self.destination)} has been rate limiting us for "
                f"over {GIVE_UP_AFTER / 3600:.0f}h — leaving the rest for the next run"
            )
        hint = _reset_hint_seconds(resp)
        if hint is not None:
            wait = min(hint + RESET_BUFFER, GIVE_UP_AFTER)
            if wait < hint + RESET_BUFFER:
                self.reason = f"Rate limited (HTTP 429); API reset hint was {round(hint)}s (capped to {round(wait)}s)"
            else:
                self.reason = f"Rate limited (HTTP 429); API says the limit resets in {round(hint)}s"
        else:
            wait = min(UNHINTED_PAUSE_START * (2 ** self.strikes), UNHINTED_PAUSE_MAX)
            self.reason = "Rate limited (HTTP 429); no reset time given, backing off"
        self.strikes += 1
        # Never shorten a pause another worker already set for this API.
        self.paused_until = max(self.paused_until, now + wait)
        _save_rate_state()
        logger.info(
            f"{DEST_LABELS.get(self.destination, self.destination)} paused until "
            f"{datetime.fromtimestamp(self.paused_until, timezone.utc).isoformat()} ({self.reason})"
        )
        return wait

    def on_ok(self, request_started_at: Optional[float] = None) -> None:
        # Don't let an already-in-flight request that returns 200 clear a pause set after it started.
        if request_started_at is not None and self.paused_until > request_started_at:
            return
        if self.strikes or self.limited_since is not None or self.paused_until:
            self.strikes = 0
            self.limited_since = None
            self.reason = ""
            self.paused_until = 0
            _save_rate_state()

_rate_state = _load_rate_state()
rate_gates = {d: RateGate(d, _rate_state.get(d)) for d in ("introdb", "skipdb")}

async def _gated_request(
    client: httpx.AsyncClient, destination: str, method: str, url: str, *,
    write: bool, cancel: Optional[asyncio.Event] = None, **kwargs,
) -> httpx.Response:
    """Send a request through the destination's gate: wait out any pause, pace writes, and on a
    429 pause just this destination and try the same request again once the limit resets."""
    gate = rate_gates[destination]
    while True:
        await gate.wait_open(cancel)
        if cancel is not None and cancel.is_set():
            raise JobCancelled()
        if write:
            await gate.pace()
        started_at = time.time()
        resp = await client.request(method, url, **kwargs)
        if resp.status_code == 429:
            gate.on_rate_limited(resp)
            continue
        if write:
            # Only a successful write proves the write limit has reset (SkipDB reads have a
            # separate, higher limit, so a read getting through says nothing about writes).
            gate.on_ok(started_at)
        return resp

# --- Submit background task ---

async def _find_skipdb_segment_id(
    client: httpx.AsyncClient, imdb_id: str, season: int, episode: int,
    cancel: Optional[asyncio.Event] = None,
) -> Optional[str]:
    """Look up whether an intro segment already exists on SkipDB for this episode, straight from
    their own API — not our local tracking, which may be missing an id (e.g. pre-dates id capture,
    or drifted out of sync). This is what lets us PATCH an existing segment instead of blindly
    POSTing a duplicate."""
    try:
        # Gated, so a 429 here waits for the reset instead of reading as "no segment yet" and
        # leading to a duplicate POST.
        resp = await _gated_request(
            client, "skipdb", "GET", "https://api.skipdb.tv/api/segments", write=False, cancel=cancel,
            params={"imdb_id": imdb_id, "season": season, "episode": episode, "type": "intro"},
        )
        if not resp.is_success:
            return None
        segments = (resp.json() or {}).get("segments") or {}
        intro = segments.get("intro")
        if not intro:
            return None
        seg_id = intro.get("id")
        return str(seg_id) if seg_id is not None else None
    except (JobCancelled, RateLimitGaveUp):
        raise
    except Exception:
        return None

async def _handle_skipdb_conflict(
    client: httpx.AsyncClient, resp: httpx.Response, headers: dict, ep: SubmitEpisode,
    cancel: Optional[asyncio.Event] = None,
):
    """SkipDB returned 409 because an identical segment is already approved. It hands us a
    vote_url instead of letting us write a duplicate — SkipDB's own vote endpoint already knows
    whether it's our segment (403) or someone else's (in which case we upvote it). Returns
    (status, message, external_id)."""
    try:
        conflict_body = resp.json()
    except Exception:
        conflict_body = {}

    conflict_id = conflict_body.get("id")
    conflict_id_str = str(conflict_id) if conflict_id is not None else None
    vote_url = conflict_body.get("vote_url")

    if not vote_url:
        return "rejected", f"HTTP 409: {resp.text[:200].strip()}", None

    vote_full_url = vote_url if vote_url.startswith("http") else f"https://api.skipdb.tv{vote_url}"

    try:
        vote_resp = await _gated_request(
            client, "skipdb", "POST", vote_full_url, write=True, cancel=cancel,
            headers=headers, json={"value": 1},
        )
    except (JobCancelled, RateLimitGaveUp):
        raise
    except Exception as e:
        return "rejected", f"Duplicate exists (id {conflict_id_str}); vote attempt failed: {str(e)[:120]}", None
    if vote_resp.is_success:
        _mark_submitted("skipdb", ep.imdb_id, ep.season, ep.episode, external_id=conflict_id_str, duration_ms=ep.duration_ms)
        return "submitted", f"Voted up existing segment (id {conflict_id_str})", conflict_id_str
    if vote_resp.status_code == 403:
        # SkipDB itself confirms this is already our own segment
        _mark_submitted("skipdb", ep.imdb_id, ep.season, ep.episode, external_id=conflict_id_str, duration_ms=ep.duration_ms)
        return "submitted", f"Already your own segment (id {conflict_id_str})", conflict_id_str
    if vote_resp.status_code == 401:
        return "rejected", f"Duplicate exists (id {conflict_id_str}) — voting needs a registered SkipDB account, not an anonymous API key", None

    return "rejected", f"Duplicate exists (id {conflict_id_str}); vote attempt failed: HTTP {vote_resp.status_code}: {vote_resp.text[:120].strip()}", None

async def _build_submission(
    client: httpx.AsyncClient, destination: str, api_key: str, ep: SubmitEpisode,
    cancel: Optional[asyncio.Event] = None,
):
    """Returns (method, url, headers, payload, existing_id). existing_id is the SkipDB segment id
    used for a PATCH, when applicable (None otherwise)."""
    if destination == "introdb":
        return (
            "POST",
            "https://api.introdb.app/submit",
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-API-Key": api_key,
            },
            {
                "imdb_id": ep.imdb_id,
                "segment_type": "intro",
                "season": ep.season,
                "episode": ep.episode,
                "start_sec": round(ep.start_ms / 1000, 3),
                "end_sec": round(ep.end_ms / 1000, 3),
            },
            None,
        )
    elif destination == "skipdb":
        payload = {
            "imdb_id": ep.imdb_id,
            "segment_type": "intro",
            "season": ep.season,
            "episode": ep.episode,
            "start_ms": ep.start_ms,
            "end_ms": ep.end_ms,
        }
        if ep.duration_ms:
            payload["duration_ms"] = ep.duration_ms
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        existing_id = await _find_skipdb_segment_id(client, ep.imdb_id, ep.season, ep.episode, cancel)
        if existing_id:
            return ("PATCH", f"https://api.skipdb.tv/api/segments/{existing_id}", headers, payload, existing_id)
        return ("POST", "https://api.skipdb.tv/api/segments", headers, payload, None)
    raise ValueError(f"Unknown destination: {destination}")

def _effective_destinations(ep: SubmitEpisode, default_destinations: List[str]) -> List[str]:
    return ep.destinations if ep.destinations is not None else default_destinations

# Unfinished jobs on disk, keyed by task id. Each holds what's still left to send, so a restart
# (or an image update) mid-pause resumes the queue rather than losing it.

def _load_pending() -> dict:
    try:
        if PENDING_FILE.exists():
            data = json.loads(PENDING_FILE.read_text())
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}

def _save_pending(data: dict) -> None:
    try:
        if data:
            _atomic_write_json(PENDING_FILE, data)
        elif PENDING_FILE.exists():
            PENDING_FILE.unlink()
    except Exception as e:
        logger.warning(f"Could not save pending submit queue: {e}")

def _pending_drop(task_id: str) -> None:
    data = _load_pending()
    if data.pop(task_id, None) is not None:
        _save_pending(data)

async def _submit_one(
    client: httpx.AsyncClient, destination: str, api_key: str, ep: SubmitEpisode,
    cancel: Optional[asyncio.Event],
):
    """Send one episode to one destination. Rate limits are handled inside the gate (this waits
    them out), so the result is never 'rate_limited' unless the gate gave up. Returns
    (status, message, http_status, external_id)."""
    method, url, headers, payload, existing_id = await _build_submission(
        client, destination, api_key, ep, cancel
    )
    resp = await _gated_request(
        client, destination, method, url, write=True, cancel=cancel, headers=headers, json=payload,
    )
    http_status = resp.status_code
    external_id = None

    if resp.is_success:
        message = "Updated" if method == "PATCH" else "OK"
        if destination == "skipdb":
            try:
                raw_id = resp.json().get("id")
                # SkipDB's id is numeric; coerce to str to match external_id's type
                external_id = str(raw_id) if raw_id is not None else existing_id
            except Exception:
                external_id = existing_id
            if external_id:
                message = f"{message} (id {external_id})"
        _mark_submitted(
            destination, ep.imdb_id, ep.season, ep.episode,
            external_id=external_id,
            duration_ms=ep.duration_ms if destination == "skipdb" else None,
        )
        return "submitted", message, http_status, external_id
    if resp.status_code == 409 and destination == "skipdb":
        # SkipDB rejects a submission identical to an already-approved segment
        # and points us at a vote endpoint instead of letting us write a duplicate.
        status, message, external_id = await _handle_skipdb_conflict(client, resp, headers, ep, cancel)
        return status, message, http_status, external_id
    return "rejected", f"HTTP {resp.status_code}: {resp.text[:200].strip()}", http_status, None

async def submit_episodes_task(
    task_id: str,
    introdb_api_key: Optional[str],
    skipdb_api_key: Optional[str],
    default_destinations: List[str],
    episodes: List[SubmitEpisode],
    source: str = "manual",
):
    task = submit_tasks[task_id]
    task["status"] = "running"
    cancel: asyncio.Event = task.setdefault("cancel", asyncio.Event())
    api_keys = {"introdb": introdb_api_key, "skipdb": skipdb_api_key}

    # One queue per destination, worked side by side: a pause on one API never holds up the other.
    queues = {d: [] for d in ("introdb", "skipdb")}
    for ep in episodes:
        for d in _effective_destinations(ep, default_destinations):
            if d in queues:
                queues[d].append(ep)
    queues = {d: q for d, q in queues.items() if q}
    task["destinations"] = {d: {"state": "running", "total": len(q), "done": 0} for d, q in queues.items()}

    # Persist what's left, so a restart can resume it.
    from datetime import datetime, timezone
    remaining = [
        {**ep.model_dump(exclude={"destinations"}), "destinations": list(_effective_destinations(ep, default_destinations))}
        for ep in episodes
    ]
    pending = _load_pending()
    pending[task_id] = {
        "source": source,
        "created_at": task.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "remaining": remaining,
    }
    _save_pending(pending)
    remaining_index = {id(ep): row for ep, row in zip(episodes, remaining)}

    def record(ep: SubmitEpisode, destination: str, status: str, message: str,
               http_status: Optional[int] = None, external_id: Optional[str] = None, finished: bool = True):
        # Recording the result must never be able to abort the whole batch — an
        # unexpected value here should surface as one failed row, not a silent hang.
        try:
            task["results"].append(SubmitResult(
                title=ep.title, season=ep.season, episode=ep.episode, destination=destination,
                status=status, message=message, http_status=http_status, external_id=external_id,
            ))
        except Exception as e:
            task["results"].append(SubmitResult(
                title=ep.title, season=ep.season, episode=ep.episode, destination=destination,
                status="error", message=f"Internal error recording result: {str(e)[:150]}",
            ))
        task["current"] += 1
        task["percent"] = round((task["current"] / task["total"]) * 100) if task["total"] else 100
        task["destinations"][destination]["done"] += 1
        if finished:
            row = remaining_index.get(id(ep))
            if row and destination in row["destinations"]:
                row["destinations"].remove(destination)
                data = _load_pending()
                if task_id in data:
                    data[task_id]["remaining"] = [r for r in remaining if r["destinations"]]
                    _save_pending(data)

    async def worker(destination: str, queue: List[SubmitEpisode], client: httpx.AsyncClient):
        state = task["destinations"][destination]
        for i, ep in enumerate(queue):
            try:
                status, message, http_status, external_id = await _submit_one(
                    client, destination, api_keys[destination], ep, cancel
                )
            except JobCancelled:
                state["state"] = "cancelled"
                return
            except RateLimitGaveUp as e:
                for rest in queue[i:]:
                    record(rest, destination, "rate_limited", str(e), http_status=429, finished=False)
                state["state"] = "gave_up"
                return
            except Exception as e:
                status, message, http_status, external_id = "error", str(e)[:200], None, None
            record(ep, destination, status, message, http_status, external_id)
        state["state"] = "done"

    # Nothing in here should be able to wedge the task in "running" forever.
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            await asyncio.gather(*(worker(d, q, client) for d, q in queues.items()))
    except Exception as e:
        logger.error(f"Submit task {task_id} aborted unexpectedly: {e}")

    task["status"] = "cancelled" if cancel.is_set() else "completed"
    _pending_drop(task_id)

# --- SkipDB duration backfill background task ---
#
# For episodes already submitted to SkipDB before we started sending duration_ms (or before
# Plex had reported a duration at scan time), this PATCHes the existing segment in place rather
# than creating a new one — SkipDB treats a differently-timed duration as a distinct submission,
# so this only ever fires for episodes recorded with no duration yet.

class BackfillEpisode(BaseModel):
    imdb_id: str
    season: int
    episode: int
    title: str
    duration_ms: int

class BackfillRequest(BaseModel):
    skipdb_api_key: str
    episodes: List[BackfillEpisode]

class BackfillResult(BaseModel):
    title: str
    season: int
    episode: int
    # updated | not_submitted | rejected | rate_limited | error
    status: str
    message: str
    http_status: Optional[int] = None

class BackfillStartResponse(BaseModel):
    task_id: str
    total: int

class BackfillTaskStatus(BaseModel):
    status: str
    current: int
    total: int
    percent: float
    results: List[BackfillResult] = []

backfill_tasks = {}

async def backfill_duration_task(task_id: str, skipdb_api_key: str, episodes: List[BackfillEpisode]):
    task = backfill_tasks[task_id]
    task["status"] = "running"
    submitted = _load_submitted()

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {skipdb_api_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            for ep in episodes:
                result_status = "error"
                result_message = "Unknown error"
                http_status = None

                try:
                    entry = _submitted_entry(submitted, "skipdb", ep.imdb_id, ep.season, ep.episode)
                    segment_id = entry.get("id") if entry else None
                    if not segment_id:
                        # Not tracked locally (e.g. this predates id capture) — ask SkipDB directly
                        segment_id = await _find_skipdb_segment_id(client, ep.imdb_id, ep.season, ep.episode)

                    if not segment_id:
                        result_status = "not_submitted"
                        result_message = "No SkipDB submission found for this episode"
                    else:
                        try:
                            resp = await _gated_request(
                                client, "skipdb", "PATCH",
                                f"https://api.skipdb.tv/api/segments/{segment_id}",
                                write=True, headers=headers, json={"duration_ms": ep.duration_ms},
                            )
                        except RateLimitGaveUp as e:
                            resp = None
                            result_status = "rate_limited"
                            result_message = str(e)

                        http_status = resp.status_code if resp else http_status

                        if resp is None:
                            pass
                        elif resp and resp.is_success:
                            result_status = "updated"
                            result_message = "Duration updated"
                            _mark_submitted(
                                "skipdb", ep.imdb_id, ep.season, ep.episode,
                                external_id=segment_id, duration_ms=ep.duration_ms,
                            )
                        elif resp:
                            result_status = "rejected"
                            body = resp.text[:200].strip()
                            result_message = f"HTTP {resp.status_code}: {body}"

                except Exception as e:
                    result_status = "error"
                    result_message = str(e)[:200]

                try:
                    task["results"].append(BackfillResult(
                        title=ep.title,
                        season=ep.season,
                        episode=ep.episode,
                        status=result_status,
                        message=result_message,
                        http_status=http_status,
                    ))
                except Exception as e:
                    task["results"].append(BackfillResult(
                        title=ep.title,
                        season=ep.season,
                        episode=ep.episode,
                        status="error",
                        message=f"Internal error recording result: {str(e)[:150]}",
                    ))
                task["current"] += 1
                task["percent"] = round((task["current"] / task["total"]) * 100)
    except Exception as e:
        logger.error(f"Backfill task {task_id} aborted unexpectedly: {e}")

    task["status"] = "completed"

# --- Endpoints ---

class AppConfig(BaseModel):
    plexUrl: Optional[str] = None
    plexToken: Optional[str] = None
    tmdbKey: Optional[str] = None
    introbKey: Optional[str] = None
    skipdbKey: Optional[str] = None
    library: Optional[str] = None
    submitIntrodb: Optional[bool] = None
    submitSkipdb: Optional[bool] = None
    scheduleEnabled: Optional[bool] = None
    scheduleHour: Optional[int] = None
    scheduleMinute: Optional[int] = None

def _read_config() -> dict:
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text())
            # Migrate old field name
            if "tidbKey" in data and "introbKey" not in data:
                data["introbKey"] = data.pop("tidbKey")
            return data
    except Exception:
        pass
    return {}

def _write_config(data: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(data, indent=2))

# --- Scheduled (unattended) scan + submit ---

class ScheduleRunLogEntry(BaseModel):
    started_at: str
    finished_at: Optional[str] = None
    status: str  # running | completed | skipped | failed
    scanned: int = 0
    matched: int = 0
    to_submit: int = 0
    submitted: int = 0
    rejected: int = 0
    rate_limited: int = 0
    error: int = 0
    message: str = ""

class ScheduleStatus(BaseModel):
    enabled: bool
    hour: int
    minute: int
    running: bool
    next_run: Optional[str] = None
    history: List[ScheduleRunLogEntry] = []
    rate_limits: dict = {}

def _reschedule_from_config() -> None:
    cfg = _read_config()
    try:
        scheduler.remove_job("auto_run")
    except Exception:
        pass
    if cfg.get("scheduleEnabled"):
        hour = cfg.get("scheduleHour", 3)
        minute = cfg.get("scheduleMinute", 0)
        scheduler.add_job(
            run_scheduled_pipeline, "cron", hour=hour, minute=minute,
            id="auto_run", replace_existing=True,
        )
        logger.info(f"Scheduled run enabled: daily at {hour:02d}:{minute:02d}")
    else:
        logger.info("Scheduled run disabled")

async def run_scheduled_pipeline() -> None:
    """Unattended scan-then-submit: everything matched and not already fully sent to whichever
    destinations are configured/enabled. No human is present to pick episodes, so this is the
    closest equivalent of clicking 'select all not-yet-sent' and 'Submit'."""
    from datetime import datetime, timezone
    if schedule_state["running"]:
        logger.info("Scheduled run skipped — a run is already in progress")
        now_iso = datetime.now(timezone.utc).isoformat()
        _append_schedule_log({
            "started_at": now_iso, "finished_at": now_iso, "status": "skipped",
            "message": "Previous run is still going (likely waiting out an API rate limit)",
        })
        return
    schedule_state["running"] = True
    entry = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "status": "running",
        "scanned": 0, "matched": 0, "to_submit": 0,
        "submitted": 0, "rejected": 0, "rate_limited": 0, "error": 0,
        "message": "",
    }

    try:
        cfg = _read_config()
        plex_url = cfg.get("plexUrl") or "http://localhost:32400"
        plex_token = cfg.get("plexToken") or ""
        library = cfg.get("library")
        tmdb_key = cfg.get("tmdbKey")
        introdb_key = cfg.get("introbKey")
        skipdb_key = cfg.get("skipdbKey")

        destinations = []
        if cfg.get("submitIntrodb", True) and introdb_key:
            destinations.append("introdb")
        if cfg.get("submitSkipdb", False) and skipdb_key:
            destinations.append("skipdb")

        if not library or not tmdb_key:
            entry["status"] = "skipped"
            entry["message"] = "No library or TMDB key configured"
            return
        if not destinations:
            entry["status"] = "skipped"
            entry["message"] = "No submission destination configured (check API keys and Submit-to toggles)"
            return

        logger.info(f"Scheduled run starting: library={library} destinations={destinations}")

        scan_task_id = str(uuid.uuid4())
        scan_tasks[scan_task_id] = {
            "status": "pending", "current": 0, "total": 0, "percent": 0,
            "log": [], "results": [],
        }
        await scan_library_task(scan_task_id, plex_url, plex_token, library, tmdb_key)
        scan_result = scan_tasks[scan_task_id]

        entry["scanned"] = len(scan_result["results"])
        matched = [r for r in scan_result["results"] if r.status == "matched"]
        entry["matched"] = len(matched)

        if scan_result["status"] != "completed":
            entry["status"] = "failed"
            entry["message"] = "Scan did not complete"
            return

        to_submit = []
        for r in matched:
            needed = [
                d for d in destinations
                if not (r.previously_submitted_introdb if d == "introdb" else r.previously_submitted_skipdb)
            ]
            if needed:
                to_submit.append((r, needed))

        entry["to_submit"] = len(to_submit)

        if not to_submit:
            entry["status"] = "completed"
            entry["message"] = "No new episodes to submit"
            return

        episodes = [
            SubmitEpisode(
                imdb_id=r.imdb_id, season=r.season, episode=r.episode, title=r.title,
                start_ms=r.start_ms, end_ms=r.end_ms, duration_ms=r.duration_ms,
                destinations=needed,
            )
            for r, needed in to_submit
        ]
        total = sum(len(needed) for _, needed in to_submit)

        submit_task_id = str(uuid.uuid4())
        submit_tasks[submit_task_id] = _new_submit_task(total, source="scheduled")
        await submit_episodes_task(
            submit_task_id, introdb_key, skipdb_key, destinations, episodes, source="scheduled"
        )
        _summarize_submit(entry, submit_tasks[submit_task_id], total, len(to_submit))
        logger.info(f"Scheduled run finished: {entry['message']}")

    except Exception as e:
        entry["status"] = "failed"
        entry["message"] = f"Unexpected error: {str(e)[:200]}"
        logger.error(f"Scheduled run failed: {e}")
    finally:
        entry["finished_at"] = datetime.now(timezone.utc).isoformat()
        _append_schedule_log(entry)
        schedule_state["running"] = False

def _new_submit_task(total: int, source: str = "manual") -> dict:
    from datetime import datetime, timezone
    return {
        "status": "pending", "current": 0, "total": total, "percent": 0, "results": [],
        "destinations": {}, "source": source, "cancel": asyncio.Event(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

def _summarize_submit(entry: dict, task: dict, total: int, episode_count: int) -> None:
    for r in task["results"]:
        if r.status in entry:
            entry[r.status] += 1
    entry["status"] = "completed"
    msg = f"Submitted {entry['submitted']} of {total} destination calls for {episode_count} episodes"
    gave_up = [DEST_LABELS.get(d, d) for d, st in task.get("destinations", {}).items() if st.get("state") == "gave_up"]
    if gave_up:
        msg += f"; gave up waiting on {', '.join(gave_up)} rate limit (rest goes in the next run)"
    if task.get("status") == "cancelled":
        msg += " (stopped by user)"
    entry["message"] = msg

async def _resume_pending_jobs() -> None:
    """Pick up submission jobs that were still in flight when the container stopped."""
    from datetime import datetime, timezone
    pending = _load_pending()
    cfg = _read_config()
    keys = {"introdb": cfg.get("introbKey"), "skipdb": cfg.get("skipdbKey")}
    for task_id, job in list(pending.items()):
        try:
            episodes = [SubmitEpisode(**row) for row in job.get("remaining", []) if row.get("destinations")]
            # A destination whose key has since been removed can't be resumed — drop it.
            for ep in episodes:
                ep.destinations = [d for d in (ep.destinations or []) if keys.get(d)]
            episodes = [ep for ep in episodes if ep.destinations]
            if not episodes:
                _pending_drop(task_id)
                continue
            total = sum(len(ep.destinations) for ep in episodes)
            source = job.get("source", "manual")
            submit_tasks[task_id] = _new_submit_task(total, source=source)
            submit_tasks[task_id]["created_at"] = job.get("created_at") or submit_tasks[task_id]["created_at"]
            logger.info(f"Resuming unfinished {source} submit job {task_id}: {total} calls left")

            if source == "scheduled":
                async def _run(task_id=task_id, episodes=episodes, keys=keys, total=total):
                    schedule_state["running"] = True
                    entry = {
                        "started_at": datetime.now(timezone.utc).isoformat(), "finished_at": None,
                        "status": "running", "scanned": 0, "matched": 0, "to_submit": len(episodes),
                        "submitted": 0, "rejected": 0, "rate_limited": 0, "error": 0, "message": "",
                    }
                    try:
                        await submit_episodes_task(task_id, keys["introdb"], keys["skipdb"], [], episodes, source="scheduled")
                        _summarize_submit(entry, submit_tasks[task_id], total, len(episodes))
                        entry["message"] = "Resumed after restart: " + entry["message"]
                    except Exception as e:
                        entry["status"] = "failed"
                        entry["message"] = f"Resume failed: {str(e)[:200]}"
                    finally:
                        entry["finished_at"] = datetime.now(timezone.utc).isoformat()
                        _append_schedule_log(entry)
                        schedule_state["running"] = False
                asyncio.create_task(_run())
            else:
                asyncio.create_task(submit_episodes_task(task_id, keys["introdb"], keys["skipdb"], [], episodes))
        except Exception as e:
            logger.error(f"Could not resume submit job {task_id}: {e}")
            _pending_drop(task_id)

@app.on_event("startup")
async def _on_startup():
    scheduler.start()
    _reschedule_from_config()
    await _resume_pending_jobs()

@app.get("/api/health")
async def health_check():
    return JSONResponse(content={"status": "ok"})

@app.get("/api/config")
async def get_config():
    return JSONResponse(content=_read_config())

@app.post("/api/config")
async def save_config(config: AppConfig):
    _write_config(config.model_dump(exclude_none=True))
    _reschedule_from_config()
    return JSONResponse(content={"status": "ok"})

@app.get("/api/libraries")
async def get_libraries(plex_url: str, plex_token: str):
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{plex_url}/library/sections",
                headers={"X-Plex-Token": plex_token}
            )
            response.raise_for_status()
            libraries = [
                s.get("title", "Unknown")
                for s in response.json().get("MediaContainer", {}).get("Directory", [])
                if s.get("type") == "show"
            ]
            return {"libraries": libraries}
    except httpx.HTTPError as e:
        raise HTTPException(status_code=500, detail=f"Plex API error: {str(e)}")

@app.post("/api/scan", response_model=ScanResponse)
async def start_scan(request: ScanRequest):
    logger.info(f"Scan started: library={request.library_name}")
    task_id = str(uuid.uuid4())
    scan_tasks[task_id] = {
        "status": "pending", "current": 0, "total": 0, "percent": 0,
        "log": [], "results": [],
    }
    asyncio.create_task(scan_library_task(
        task_id=task_id,
        plex_url=request.plex_url or "http://localhost:32400",
        plex_token=request.plex_token or "",
        library_name=request.library_name,
        tmdb_api_key=request.tmdb_api_key,
    ))
    return ScanResponse(task_id=task_id, message="Scan started")

@app.get("/api/scan/results")
async def get_scan_results(task_id: str):
    if task_id not in scan_tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    task = scan_tasks[task_id]
    return ScanStatus(
        status=task["status"],
        progress=ScanProgress(current=task["current"], total=task["total"], percent=task["percent"]),
        log=task["log"],
        results=task["results"]
    )

@app.post("/api/submit", response_model=SubmitStartResponse)
async def start_submit(request: SubmitRequest):
    default_destinations = request.destinations

    per_episode = [_effective_destinations(ep, default_destinations) for ep in request.episodes]
    used_destinations = {d for eps in per_episode for d in eps}

    if not used_destinations:
        raise HTTPException(status_code=400, detail="No submission destination selected")
    for d in used_destinations:
        if d not in ("introdb", "skipdb"):
            raise HTTPException(status_code=400, detail=f"Unknown destination: {d}")
    if "introdb" in used_destinations and not request.introdb_api_key:
        raise HTTPException(status_code=400, detail="IntroDB API key is required")
    if "skipdb" in used_destinations and not request.skipdb_api_key:
        raise HTTPException(status_code=400, detail="SkipDB API key is required")

    total = sum(len(eps) for eps in per_episode)
    logger.info(f"Submit started: {len(request.episodes)} episodes -> {sorted(used_destinations)}")
    task_id = str(uuid.uuid4())
    submit_tasks[task_id] = _new_submit_task(total)
    asyncio.create_task(submit_episodes_task(
        task_id, request.introdb_api_key, request.skipdb_api_key, default_destinations, request.episodes
    ))
    return SubmitStartResponse(task_id=task_id, total=total)

@app.get("/api/submit/results")
async def get_submit_results(task_id: str):
    if task_id not in submit_tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    return _submit_status(submit_tasks[task_id])

def _submit_status(task: dict) -> SubmitTaskStatus:
    dests = []
    for d, st in task.get("destinations", {}).items():
        gate = rate_gates[d].status()
        state = st["state"]
        if state == "running" and gate["paused"]:
            state = "paused"
        dests.append(DestinationProgress(
            destination=d, state=state, total=st["total"], done=st["done"],
            paused_until=gate["paused_until"] if state == "paused" else None,
            seconds_left=gate["seconds_left"] if state == "paused" else 0,
            reason=gate["reason"] if state == "paused" else "",
        ))
    return SubmitTaskStatus(
        status=task["status"],
        current=task["current"],
        total=task["total"],
        percent=task["percent"],
        results=task["results"],
        destinations=dests,
        source=task.get("source", "manual"),
    )

@app.get("/api/submit/active")
async def get_active_submit():
    """The submission job currently in flight (manual, scheduled or resumed after a restart), so
    the UI can reattach to it after a page reload."""
    for task_id, task in reversed(list(submit_tasks.items())):
        if task["status"] in ("pending", "running"):
            return JSONResponse(content={"task_id": task_id, **_submit_status(task).model_dump()})
    return JSONResponse(content={"task_id": None})

@app.post("/api/submit/cancel")
async def cancel_submit(task_id: str):
    task = submit_tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    task.setdefault("cancel", asyncio.Event()).set()
    return JSONResponse(content={"status": "cancelling"})

@app.get("/api/rate-limits")
async def get_rate_limits():
    return JSONResponse(content={d: g.status() for d, g in rate_gates.items()})

@app.post("/api/skipdb/backfill-duration", response_model=BackfillStartResponse)
async def start_backfill_duration(request: BackfillRequest):
    if not request.skipdb_api_key:
        raise HTTPException(status_code=400, detail="SkipDB API key is required")
    if not request.episodes:
        raise HTTPException(status_code=400, detail="No episodes provided")

    logger.info(f"Duration backfill started: {len(request.episodes)} episodes")
    task_id = str(uuid.uuid4())
    backfill_tasks[task_id] = {
        "status": "pending",
        "current": 0,
        "total": len(request.episodes),
        "percent": 0,
        "results": [],
    }
    asyncio.create_task(backfill_duration_task(task_id, request.skipdb_api_key, request.episodes))
    return BackfillStartResponse(task_id=task_id, total=len(request.episodes))

@app.get("/api/skipdb/backfill-duration/results")
async def get_backfill_results(task_id: str):
    if task_id not in backfill_tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    task = backfill_tasks[task_id]
    return BackfillTaskStatus(
        status=task["status"],
        current=task["current"],
        total=task["total"],
        percent=task["percent"],
        results=task["results"]
    )

@app.get("/api/schedule/status", response_model=ScheduleStatus)
async def get_schedule_status():
    cfg = _read_config()
    job = scheduler.get_job("auto_run")
    next_run = job.next_run_time.isoformat() if job and job.next_run_time else None
    return ScheduleStatus(
        enabled=bool(cfg.get("scheduleEnabled", False)),
        hour=cfg.get("scheduleHour", 3),
        minute=cfg.get("scheduleMinute", 0),
        running=schedule_state["running"],
        next_run=next_run,
        history=_load_schedule_log(),
        rate_limits={d: g.status() for d, g in rate_gates.items()},
    )

@app.post("/api/schedule/run-now")
async def run_schedule_now():
    if schedule_state["running"]:
        return JSONResponse(content={"status": "already_running"})
    asyncio.create_task(run_scheduled_pipeline())
    return JSONResponse(content={"status": "started"})

# Serve the built React frontend (Docker/production only).
# Only activates if dist/ exists — dev mode is unaffected since Vite serves the frontend.
_dist = Path(__file__).parent / "dist"
if _dist.exists():
    app.mount("/", StaticFiles(directory=str(_dist), html=True), name="static")
