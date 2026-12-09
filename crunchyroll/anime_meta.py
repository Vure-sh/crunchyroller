"""Series poster art from public anime metadata, with a disk cache.

Files pulled from a streaming service carry no cover art, so the library's own
embedded-picture path almost always misses and every card ends up with a frame
grabbed out of the video. This module asks AniList (no key needed) for the
series cover instead, once per series name, and keeps the image on disk next to
the library cache so a rescan does not refetch it.

Matching is deliberately conservative. A candidate has to clear MIN_SCORE and
beat the runner-up by MIN_MARGIN, or nothing is returned and the caller keeps
its frame grab. When a match is still wrong, or a show should never be looked
up, pin it by hand in DATA_DIR/poster_overrides.json:

    {
      "frieren - beyond journey's end": {"anilist_id": 154587},
      "bocchi the rock":                {"skip": true},
      "some local recording":           {"cover_url": "https://example.test/p.jpg"},
      "another show":                   {"query": "the name ani means"}
    }

Keys are the series name normalised the same way _norm does it (lowercase,
punctuation to spaces); an unnormalised key is normalised on read.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .auth import DATA_DIR

logger = logging.getLogger(__name__)

ANILIST_URL = "https://graphql.anilist.co"
JIKAN_URL = "https://api.jikan.moe/v4/anime"
USER_AGENT = "crunchyroller/1.0 (local library poster lookup)"
MIN_SCORE = 0.72
MIN_MARGIN = 0.08
NO_MATCH_TTL = 7 * 24 * 3600
CACHE_DIR = os.path.join(DATA_DIR, "poster_cache")
CACHE_FILE = os.path.join(CACHE_DIR, "index.json")
OVERRIDE_FILE = os.path.join(DATA_DIR, "poster_overrides.json")

_LOCK = threading.Lock()
_SERIES_LOCKS: Dict[str, threading.Lock] = {}

_QUERY = """
query ($search: String) {
  Page(perPage: 6) {
    media(search: $search, type: ANIME, sort: SEARCH_MATCH) {
      id
      title { romaji english }
      seasonYear
      format
      coverImage { extraLarge large }
    }
  }
}
"""


def _norm(text: str) -> str:
    """Lowercase, drop a trailing year, keep words only.

    Season markers stay in: "Frieren: Beyond Journey's End" and "... Season 2" are
    different shows, and stripping the marker made both score 1.00 so the pair was
    rejected as a tie.
    """
    value = (text or "").casefold()
    value = re.sub(r"\((?:19|20)\d\d\)", " ", value)
    value = re.sub(r"[^0-9a-z]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    a_tokens, b_tokens = set(a.split()), set(b.split())
    if a_tokens and b_tokens:
        overlap = len(a_tokens & b_tokens) / len(a_tokens | b_tokens)
        ratio = max(ratio, (ratio + overlap) / 2)
    return ratio


def _series_lock(key: str) -> threading.Lock:
    with _LOCK:
        return _SERIES_LOCKS.setdefault(key, threading.Lock())


def _read_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path: str, payload: Any) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(temp, path)
    except OSError as exc:
        logger.warning("Poster cache write failed: %s", exc)


def _override(series: str) -> Optional[Dict[str, Any]]:
    data = _read_json(OVERRIDE_FILE, {})
    if not isinstance(data, dict):
        return None
    wanted = _norm(series)
    for key, value in data.items():
        if _norm(key) == wanted and isinstance(value, dict):
            return value
    return None


def _request(url: str, body: Optional[bytes] = None, timeout: float = 10.0) -> Optional[bytes]:
    request = urllib.request.Request(url, data=body, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                return None
            return response.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        logger.info("Poster lookup failed for %s: %s", url, exc)
        return None


def _candidates_anilist(query: str) -> Optional[List[Dict[str, Any]]]:
    """Candidates from AniList, or None when the API itself could not be reached."""
    payload = json.dumps({"query": _QUERY, "variables": {"search": query}}).encode("utf-8")
    raw = _request(ANILIST_URL, payload)
    if not raw:
        return None
    try:
        media = json.loads(raw)["data"]["Page"]["media"] or []
    except (ValueError, KeyError, TypeError):
        return None
    out = []
    for item in media:
        titles = [t for t in ((item.get("title") or {}).get("romaji"),
                              (item.get("title") or {}).get("english")) if t]
        cover = (item.get("coverImage") or {}).get("extraLarge") or (item.get("coverImage") or {}).get("large")
        if titles and cover:
            out.append({"id": item.get("id"), "titles": titles, "cover": cover,
                        "year": item.get("seasonYear"), "format": item.get("format"),
                        "source": "anilist"})
    return out


def _candidates_jikan(query: str) -> List[Dict[str, Any]]:
    """Fallback source. Best effort: it rate limits hard and is unreachable on some networks."""
    url = f"{JIKAN_URL}?q={urllib.request.quote(query)}&limit=6&type=tv&sfw=true"
    raw = _request(url, timeout=8.0)
    if not raw:
        return []
    try:
        data = json.loads(raw).get("data") or []
    except ValueError:
        return []
    out = []
    for item in data:
        titles = [t for t in (item.get("title"), item.get("title_english")) if t]
        images = item.get("images") or {}
        cover = (images.get("jpg") or {}).get("large_image_url") or (images.get("webp") or {}).get("large_image_url")
        if titles and cover:
            out.append({"id": item.get("mal_id"), "titles": titles, "cover": cover,
                        "year": item.get("year"), "format": item.get("type"),
                        "source": "jikan"})
    return out


def best_match(series: str, query: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Highest scoring candidate, or None when nothing clears the thresholds."""
    wanted = _norm(query or series)
    if not wanted:
        return None
    candidates = _candidates_anilist(query or series)
    if candidates is None:
        # AniList unreachable; Jikan is the fallback. A real "no such show" answer
        # from AniList is not retried there, which would just cost another timeout.
        candidates = _candidates_jikan(query or series)
    if not candidates:
        return None
    scored = []
    for item in candidates:
        score = max(_score(wanted, _norm(title)) for title in item["titles"])
        scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    margin = best_score - runner_up
    if best_score < MIN_SCORE or margin < MIN_MARGIN:
        logger.info("Poster match rejected for %r: best %.2f (%s), margin %.2f",
                    series, best_score, best["titles"][0], margin)
        return None
    best = dict(best)
    best["score"] = round(best_score, 3)
    best["margin"] = round(margin, 3)
    best["query"] = query or series
    return best


def _fetch_cover(url: str, dest: str) -> bool:
    """Download a cover and normalise it to a 480-wide JPEG. True when the file is usable."""
    raw = _request(url, timeout=20.0)
    if not raw or len(raw) < 2000:
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    temp_src = dest + ".download"
    try:
        with open(temp_src, "wb") as handle:
            handle.write(raw)
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", temp_src, "-vf", "scale=480:-2", "-q:v", "3", dest],
            capture_output=True, timeout=60,
        )
        return result.returncode == 0 and os.path.isfile(dest) and os.path.getsize(dest) > 1000
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Cover download failed for %s: %s", url, exc)
        return False
    finally:
        try:
            os.remove(temp_src)
        except OSError:
            pass


def series_poster(series: str, force: bool = False) -> Optional[str]:
    """Local JPEG path for a series poster, or None when there is no confident match.

    Cached on disk per series name. A miss is cached for NO_MATCH_TTL so a rescan
    does not hammer the API, and poster_overrides.json always wins over both.
    """
    key = _norm(series)
    if not key:
        return None
    lock = _series_lock(key)
    if not lock.acquire(timeout=25):
        return None
    try:
        cache = _read_json(CACHE_FILE, {})
        if not isinstance(cache, dict):
            cache = {}
        entry = cache.get(key) or {}
        override = _override(series)
        if override and override.get("skip"):
            return None
        if override and not force:
            target = None
            if override.get("cover_url"):
                target = _fetch_override(override["cover_url"], key)
            elif override.get("anilist_id"):
                target = _fetch_by_id(int(override["anilist_id"]), key)
            if target:
                _remember(cache, key, {"state": "match", "title": "override", "source": "override",
                                       "cover": target, "score": 1.0, "at": int(time.time())})
                return target
        cached_cover = entry.get("cover")
        if cached_cover and os.path.isfile(cached_cover):
            if entry.get("state") == "match":
                return cached_cover
        if entry.get("state") == "no_match" and not force:
            if time.time() - float(entry.get("at") or 0) < NO_MATCH_TTL:
                return None
        match = best_match(series)
        if not match:
            _remember(cache, key, {"state": "no_match", "at": int(time.time())})
            return None
        dest = os.path.join(CACHE_DIR, hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".jpg")
        if not os.path.isfile(dest) and not _fetch_cover(match["cover"], dest):
            _remember(cache, key, {"state": "error", "at": int(time.time())})
            return None
        _remember(cache, key, {
            "state": "match", "title": match["titles"][0], "source": match["source"],
            "anilist_id": match["id"], "score": match["score"], "cover": dest,
            "at": int(time.time()),
        })
        return dest
    finally:
        lock.release()


def _remember(cache: Dict[str, Any], key: str, entry: Dict[str, Any]) -> None:
    cache[key] = entry
    _write_json(CACHE_FILE, cache)


def _fetch_override(url: str, key: str) -> Optional[str]:
    dest = os.path.join(CACHE_DIR, hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".jpg")
    if os.path.isfile(dest):
        return dest
    return dest if _fetch_cover(url, dest) else None


def _fetch_by_id(anilist_id: int, key: str) -> Optional[str]:
    query = """
    query ($id: Int) {
      Media(id: $id, type: ANIME) { id title { romaji english } coverImage { extraLarge large } }
    }
    """
    raw = _request(ANILIST_URL, json.dumps({"query": query, "variables": {"id": anilist_id}}).encode("utf-8"))
    if not raw:
        return None
    try:
        media = json.loads(raw)["data"]["Media"]
        cover = (media.get("coverImage") or {}).get("extraLarge") or (media.get("coverImage") or {}).get("large")
    except (ValueError, KeyError, TypeError):
        return None
    if not cover:
        return None
    dest = os.path.join(CACHE_DIR, hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".jpg")
    if os.path.isfile(dest):
        return dest
    return dest if _fetch_cover(cover, dest) else None


def cached_source(series: str) -> Optional[str]:
    """Where a series poster came from, when one is already cached. Never hits the network."""
    key = _norm(series)
    if not key:
        return None
    entry = (_read_json(CACHE_FILE, {}) or {}).get(key) or {}
    if entry.get("state") != "match":
        return None
    cover = entry.get("cover")
    if cover and os.path.isfile(cover):
        return str(entry.get("source") or "metadata")
    return None
