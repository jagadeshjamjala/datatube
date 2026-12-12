"""YouTube Data API v3: resolve channel handles and ingest their uploads.

Only 1-unit endpoints are used (channels, playlistItems, videos); never search.list.
The API key travels in the X-Goog-Api-Key header, never in a URL that errors, logs or proxies could record.
"""
import re
import time
from datetime import datetime, timezone

import requests

from datatube.db import upsert

BASE_URL = "https://www.googleapis.com/youtube/v3/"
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "backendError"}
BATCH = 50  # max ids per videos.list call and items per playlistItems page


class YouTubeError(RuntimeError):
    pass


class QuotaExceeded(RuntimeError):
    pass


class YouTube:
    def __init__(self, api_key: str, session=None, sleep=time.sleep, retries: int = 4):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.sleep = sleep
        self.retries = retries
        self.units = 0

    def get(self, endpoint: str, **params) -> dict:
        problem = ""
        for attempt in range(self.retries + 1):
            if attempt:
                self.sleep(2 ** (attempt - 1))
            self.units += 1
            try:
                # No redirects: requests would forward the key header to whatever host a redirect names.
                resp = self.session.get(BASE_URL + endpoint, params=params, headers={"X-Goog-Api-Key": self.api_key},
                                        timeout=30, allow_redirects=False)
            except requests.RequestException as e:
                problem = type(e).__name__  # type only: request details never reach the logs
                continue
            if resp.status_code == 200:
                return resp.json()
            reasons = _error_reasons(resp)
            if "quotaExceeded" in reasons:
                raise QuotaExceeded(f"YouTube daily quota exceeded after {self.units} units this run")
            problem = f"HTTP {resp.status_code} {sorted(reasons)}"
            if resp.status_code not in RETRY_STATUS and not reasons & RETRY_REASONS:
                raise YouTubeError(f"{endpoint}: {problem}")
        raise YouTubeError(f"{endpoint}: gave up after {self.retries + 1} attempts ({problem})")


def _error_reasons(resp) -> set[str]:
    try:
        return {e.get("reason", "") for e in resp.json()["error"]["errors"]}
    except (ValueError, KeyError, TypeError):
        return set()


_DURATION = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")


def parse_duration(value: str | None) -> int | None:
    """ISO-8601 duration ("PT1H2M3S") to seconds; None if missing or malformed."""
    match = _DURATION.fullmatch(value or "")
    if not match:
        return None
    days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


def _int(value) -> int | None:
    return int(value) if value is not None else None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).replace(tzinfo=None) if value else None


def _channel_row(item: dict, cfg: dict) -> dict:
    return {
        "channel_id": item["id"],
        "handle": cfg["handle"],
        "title": item["snippet"]["title"],
        "group_name": cfg["group"],
        "tier": cfg["tier"],
        "uploads_playlist": item["contentDetails"]["relatedPlaylists"]["uploads"],
        "subscribers": _int(item.get("statistics", {}).get("subscriberCount")),  # absent when hidden
        "fetched_at": _now(),
    }


def _video_row(item: dict) -> dict:
    snippet, stats = item["snippet"], item.get("statistics", {})
    thumbs = snippet.get("thumbnails", {})
    thumb = thumbs.get("high") or thumbs.get("medium") or thumbs.get("default") or {}
    return {
        "video_id": item["id"],
        "channel_id": snippet["channelId"],
        "title": snippet["title"],
        "description": snippet.get("description", ""),
        "published_at": _timestamp(snippet.get("publishedAt")),
        "duration_seconds": parse_duration(item.get("contentDetails", {}).get("duration")),
        "views": _int(stats.get("viewCount")),
        "likes": _int(stats.get("likeCount")),  # absent when likes are hidden
        "comments": _int(stats.get("commentCount")),
        "thumbnail_url": thumb.get("url"),
        "embeddable": item.get("status", {}).get("embeddable"),
        "unavailable_since": None,  # YouTube returned it, so it's available (again)
        "fetched_at": _now(),
    }


def resolve(con, yt: YouTube, channels: list[dict], refresh: bool = False) -> list[str]:
    """Store channel ID and uploads playlist for each handle. Returns handles not found."""
    known = {h for (h,) in con.execute("SELECT lower(handle) FROM channels").fetchall()}
    unresolved = []
    for cfg in channels:
        if not refresh and cfg["handle"].lower() in known:
            continue
        data = yt.get("channels", part="snippet,contentDetails,statistics", forHandle=cfg["handle"])
        items = data.get("items") or []
        if items:
            upsert(con, "channels", [_channel_row(items[0], cfg)])
        else:
            unresolved.append(cfg["handle"])
    return unresolved


def _playlist_video_ids(yt: YouTube, playlist_id: str, limit: int) -> list[str]:
    ids, token = [], None
    while len(ids) < limit:
        page = {"pageToken": token} if token else {}
        data = yt.get("playlistItems", part="contentDetails", playlistId=playlist_id, maxResults=BATCH, **page)
        ids += [item["contentDetails"]["videoId"] for item in data.get("items", [])]
        token = data.get("nextPageToken")
        if not token:
            break
    return ids[:limit]


def fetch_videos(con, yt: YouTube, video_ids: list[str]) -> set[str]:
    """videos.list in batches of 50, upserting what comes back. IDs YouTube no longer returns
    (deleted or private) are marked unavailable. Returns the IDs stored."""
    stored = set()
    for i in range(0, len(video_ids), BATCH):
        batch = video_ids[i:i + BATCH]
        data = yt.get("videos", part="snippet,contentDetails,statistics,status", id=",".join(batch))
        rows = [_video_row(item) for item in data.get("items", [])]
        upsert(con, "videos", rows)
        stored |= {r["video_id"] for r in rows}
        gone = [v for v in batch if v not in stored]
        if gone:
            con.execute("UPDATE videos SET unavailable_since = ? WHERE list_contains(?, video_id) AND unavailable_since IS NULL",
                        [_now(), gone])
    return stored


def ingest(con, yt: YouTube, channels: list[dict], refresh: bool = False) -> dict:
    """Fetch each resolved channel's uploads. Skips stored videos unless refresh."""
    resolved = {h: (p, c) for h, p, c in con.execute("SELECT lower(handle), uploads_playlist, channel_id FROM channels").fetchall()}
    known = {v for (v,) in con.execute("SELECT video_id FROM videos").fetchall()}
    stats = {"added": 0, "refreshed": 0, "unavailable": 0, "failed_channels": []}
    for cfg in channels:
        if cfg["handle"].lower() not in resolved:
            continue  # not resolved yet
        playlist, channel_id = resolved[cfg["handle"].lower()]
        try:
            ids = _playlist_video_ids(yt, playlist, cfg["max_videos"])
            new = [v for v in ids if v not in known]
            if refresh:  # also re-check stored videos missing from the playlist: deleted ones leave it
                stored = [v for (v,) in con.execute("SELECT video_id FROM videos WHERE channel_id = ?", [channel_id]).fetchall()]
                wanted = list(dict.fromkeys(ids + stored))
            else:
                wanted = new
            got = fetch_videos(con, yt, wanted)
        except YouTubeError as e:
            # One broken channel shouldn't stop the run; a re-run picks up where it left off.
            stats["failed_channels"].append(f"{cfg['handle']}: {e}")
            continue
        # Count what was stored, not what was requested.
        added = len(got & set(new))
        stats["added"] += added
        stats["refreshed"] += len(got) - added
        stats["unavailable"] += len(wanted) - len(got)
        known.update(got)
    return stats
