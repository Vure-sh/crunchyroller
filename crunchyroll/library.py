"""Local media library indexing and browser playback preparation."""

from __future__ import annotations

import concurrent.futures
import contextlib
import glob
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .auth import DATA_DIR
from .merger import find_ffmpeg
from .utils import get_subprocess_kwargs

logger = logging.getLogger("crunchyroller.library")

VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".webm", ".mov", ".avi"}
SUBTITLE_EXTENSIONS = {".ass", ".ssa", ".srt", ".vtt"}
HLS_MIME_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".vtt": "text/vtt; charset=utf-8",
}
# A cached episode that was served within this window is never reclaimed, so a
# cleanup pass can't pull the files out from under a player that is using them.
_RECENTLY_SERVED_SECONDS = 6 * 60 * 60
_PROGRESS_PATH = os.path.join(DATA_DIR, "library_progress.json")
_PROGRESS_LOCK = threading.RLock()
_PROBE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[Tuple[str, int, int], Dict[str, Any]] = {}
_PROGRESS_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def _safe_language(value: str) -> str:
    value = (value or "").strip()
    return re.sub(r"[^A-Za-z0-9-]", "", value)[:24]


def _track_label(stream: Dict[str, Any], fallback: str) -> str:
    tags = stream.get("tags") or {}
    title = str(tags.get("title") or "").strip()
    language = str(tags.get("language") or "").strip()
    if title and language and language.lower() not in title.lower():
        return f"{title} ({language})"
    if title:
        return title
    if language:
        return language
    return fallback


def _probe_media(path: str) -> Dict[str, Any]:
    """Return the lightweight stream inventory needed by the library and player."""
    stat = os.stat(path)
    key = (os.path.realpath(path), stat.st_size, stat.st_mtime_ns)
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(key)
        if cached is not None:
            return dict(cached)

    from .integrity import find_ffprobe

    ffprobe = find_ffprobe()
    command = [
        ffprobe,
        "-v", "error",
        "-show_entries",
        "format=duration,size:format_tags=title,show,season_number,episode_number:" 
        "stream=index,codec_type,codec_name,profile,pix_fmt,width,height,channels:" 
        "stream_tags=language,title",
        "-of", "json",
        path,
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=90,
        **get_subprocess_kwargs(),
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "ffprobe could not read this media file")
    payload = json.loads(result.stdout or "{}")
    streams = payload.get("streams") or []
    format_data = payload.get("format") or {}
    raw_tags = format_data.get("tags") or {}
    tags = {str(k).lower(): str(v) for k, v in raw_tags.items()}
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subtitles = [s for s in streams if s.get("codec_type") == "subtitle"]
    duration = 0.0
    try:
        duration = max(0.0, float(format_data.get("duration") or 0.0))
    except (TypeError, ValueError):
        pass
    inventory = {
        "duration": duration,
        "size": int(format_data.get("size") or stat.st_size),
        "tags": tags,
        "video": dict(video) if video else None,
        "audio": [dict(s) for s in audio],
        "subtitles": [dict(s) for s in subtitles],
    }
    with _PROBE_LOCK:
        _PROBE_CACHE[key] = inventory
        if len(_PROBE_CACHE) > 3000:
            oldest = next(iter(_PROBE_CACHE))
            _PROBE_CACHE.pop(oldest, None)
    return dict(inventory)


def _load_progress() -> Dict[str, Dict[str, Any]]:
    global _PROGRESS_CACHE
    with _PROGRESS_LOCK:
        if _PROGRESS_CACHE is not None:
            return _PROGRESS_CACHE
        try:
            with open(_PROGRESS_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f)
            _PROGRESS_CACHE = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            _PROGRESS_CACHE = {}
        return _PROGRESS_CACHE


def _save_progress(progress: Dict[str, Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(_PROGRESS_PATH), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="library_progress_", suffix=".tmp", dir=os.path.dirname(_PROGRESS_PATH))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(progress, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, _PROGRESS_PATH)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def record_playback_progress(
    root: str,
    item_id: str,
    position: float,
    duration: float,
    completed: bool = False,
) -> Dict[str, Any]:
    path = resolve_library_path(root, item_id)
    stat = os.stat(path)
    try:
        duration = float(duration)
        position = float(position)
    except (TypeError, ValueError):
        raise ValueError("Playback position and duration must be numbers")
    if not math.isfinite(duration) or not math.isfinite(position):
        raise ValueError("Playback position and duration must be finite numbers")
    duration = max(0.0, duration)
    position = max(0.0, position)
    if duration > 0:
        position = min(position, duration)
    watched = bool(completed or (duration > 0 and position / duration >= 0.95))
    if watched:
        position = duration
    record = {
        "position": round(position, 2),
        "duration": round(duration, 2),
        "watched": watched,
        "updated_at": time.time(),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }
    with _PROGRESS_LOCK:
        progress = _load_progress()
        progress[item_id] = record
        if len(progress) > 5000:
            ordered = sorted(progress.items(), key=lambda pair: float(pair[1].get("updated_at", 0)), reverse=True)
            progress.clear()
            progress.update(ordered[:5000])
        _save_progress(progress)
    return record


def resolve_library_path(root: str, item_id: str) -> str:
    """Resolve a relative library ID and refuse paths outside the configured root."""
    root_real = os.path.realpath(os.path.abspath(os.path.expanduser(root or "")))
    if not os.path.isdir(root_real):
        raise FileNotFoundError("The configured download folder does not exist")
    relative = str(item_id or "").replace("\\", "/").strip()
    if not relative or relative.startswith("/") or "\x00" in relative:
        raise ValueError("Invalid library item")
    candidate = os.path.realpath(os.path.join(root_real, *relative.split("/")))
    try:
        if os.path.commonpath((root_real, candidate)) != root_real:
            raise ValueError("Library item is outside the configured download folder")
    except ValueError as exc:
        raise ValueError("Library item is outside the configured download folder") from exc
    if not os.path.isfile(candidate) or os.path.splitext(candidate)[1].lower() not in VIDEO_EXTENSIONS:
        raise FileNotFoundError("Library item is missing or is not a supported video")
    return candidate


def _format_item(root: str, path: str, progress: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    rel = os.path.relpath(path, root).replace(os.sep, "/")
    stat = os.stat(path)
    meta = _probe_media(path)
    tags = meta["tags"]
    parts = rel.split("/")
    filename = os.path.basename(path)
    stem = os.path.splitext(filename)[0]
    season_match = re.search(r"(?:season\s*|s)(\d{1,2})", "/".join(parts[:-1]), re.IGNORECASE)
    episode_match = re.search(r"S(\d{1,2})E(\d{1,3})\s*[-_. ]*([^/]+)?", stem, re.IGNORECASE)
    try:
        season_number = int(tags.get("season_number") or (season_match.group(1) if season_match else 0))
    except (TypeError, ValueError):
        season_number = 0
    try:
        episode_number = int(tags.get("episode_number") or (episode_match.group(2) if episode_match else 0))
    except (TypeError, ValueError):
        episode_number = 0
    series = tags.get("show") or (parts[0] if len(parts) > 1 else "Library")
    episode_title = tags.get("title") or (episode_match.group(3).strip(" -_") if episode_match and episode_match.group(3) else stem)
    progress_item = progress.get(rel) or {}
    if progress_item.get("size") != stat.st_size or progress_item.get("mtime_ns") != stat.st_mtime_ns:
        progress_item = {}
    audio_tracks = [
        {
            "index": int(s.get("index", i)),
            "language": _safe_language(str((s.get("tags") or {}).get("language") or "")),
            "label": _track_label(s, f"Audio {i + 1}"),
            "codec": str(s.get("codec_name") or ""),
        }
        for i, s in enumerate(meta["audio"])
    ]
    subtitle_tracks = [
        {
            "index": int(s.get("index", i)),
            "language": _safe_language(str((s.get("tags") or {}).get("language") or "")),
            "label": _track_label(s, f"Subtitle {i + 1}"),
        }
        for i, s in enumerate(meta["subtitles"])
    ]
    return {
        "id": rel,
        "title": episode_title,
        "series": series,
        "season_number": season_number,
        "episode_number": episode_number,
        "filename": filename,
        "folder": "/".join(parts[:-1]),
        "duration": meta["duration"],
        "size": stat.st_size,
        "modified_at": stat.st_mtime,
        "video_codec": str((meta["video"] or {}).get("codec_name") or ""),
        "width": int((meta["video"] or {}).get("width") or 0),
        "height": int((meta["video"] or {}).get("height") or 0),
        "audio_tracks": audio_tracks,
        "subtitle_tracks": subtitle_tracks,
        "resume_position": float(progress_item.get("position") or 0.0),
        "watched": bool(progress_item.get("watched", False)),
    }


def list_library(root: str, limit: int = 2000) -> Dict[str, Any]:
    root_real = os.path.realpath(os.path.abspath(os.path.expanduser(root or "")))
    if not os.path.isdir(root_real):
        return {"items": [], "count": 0, "truncated": False, "error": "Download folder not found"}
    candidates: List[str] = []
    skipped_dirs = {"playback_cache"}
    truncated = False
    for current, dirs, files in os.walk(root_real, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in skipped_dirs]
        for name in files:
            if os.path.splitext(name)[1].lower() not in VIDEO_EXTENSIONS or name.lower().endswith((".tmp", ".part")):
                continue
            path = os.path.join(current, name)
            if os.path.islink(path):
                continue
            candidates.append(path)
            if len(candidates) >= max(1, min(int(limit), 5000)):
                truncated = True
                break
        if truncated:
            break

    progress = _load_progress()
    items: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        future_map = {executor.submit(_format_item, root_real, path, progress): path for path in candidates}
        for future in concurrent.futures.as_completed(future_map):
            path = future_map[future]
            try:
                items.append(future.result())
            except Exception as exc:
                logger.debug("Could not index media file %s: %s", path, exc)
                errors.append({"filename": os.path.basename(path), "error": str(exc)})
    items.sort(key=lambda item: (item["series"].casefold(), item["season_number"], item["episode_number"], item["title"].casefold()))
    return {"items": items, "count": len(items), "truncated": truncated, "unreadable_count": len(errors)}


def _run_ffmpeg(command: List[str], timeout: float = 7200) -> None:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        **get_subprocess_kwargs(),
    )
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "FFmpeg failed to prepare playback").strip()
        raise RuntimeError(message[-1600:])


def _hls_text(value: str) -> str:
    value = re.sub(r"[\r\n\"]", " ", str(value or "")).strip()
    return value[:120] or "Track"


def _collect_sidecars(source: str, library_root: str) -> List[str]:
    """Sidecar subtitle files next to the video, deduplicated and inside the library."""
    candidates = []
    for ext in SUBTITLE_EXTENSIONS:
        candidates.extend(glob.glob(os.path.splitext(source)[0] + ".*" + ext))
        direct = os.path.splitext(source)[0] + ext
        if os.path.isfile(direct):
            candidates.append(direct)
    sidecars: List[str] = []
    seen = set()
    for sidecar in sorted(set(candidates)):
        real_sidecar = os.path.realpath(sidecar)
        try:
            inside_library = os.path.commonpath((library_root, real_sidecar)) == library_root
        except ValueError:
            inside_library = False
        if (not os.path.islink(sidecar) and inside_library
                and real_sidecar != os.path.realpath(source) and real_sidecar not in seen):
            seen.add(real_sidecar)
            sidecars.append(sidecar)
    return sidecars


def _sidecar_fingerprint(sidecars: List[str]) -> str:
    """Identify the sidecar subtitle set so edits and additions invalidate the cache."""
    parts = []
    for sidecar in sidecars:
        try:
            stat = os.stat(sidecar)
            parts.append(f"{os.path.basename(sidecar)}:{stat.st_size}:{stat.st_mtime_ns}")
        except OSError:
            parts.append(f"{os.path.basename(sidecar)}:missing")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


class PlaybackManager:
    """Create cached HLS assets and expose only assets from active player sessions."""

    def __init__(self) -> None:
        # Guards the session registry and the per-episode prepare locks. It is never
        # held while FFmpeg runs, so serving one episode never waits on another
        # episode's preparation.
        self._lock = threading.RLock()
        self._sessions: Dict[str, str] = {}
        self._served_at: Dict[str, float] = {}
        self._prepare_locks: Dict[str, threading.Lock] = {}
        self._prepare_users: Dict[str, int] = {}
        self.cache_dir = os.path.join(DATA_DIR, "playback_cache")

    def _prepare_lock(self, session_id: str) -> threading.Lock:
        """The lock that serializes preparations of one episode, and only that episode."""
        with self._lock:
            lock = self._prepare_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._prepare_locks[session_id] = lock
            self._prepare_users[session_id] = self._prepare_users.get(session_id, 0) + 1
            return lock

    def _drop_prepare_lock(self, session_id: str) -> None:
        with self._lock:
            users = self._prepare_users.get(session_id, 0) - 1
            if users > 0:
                self._prepare_users[session_id] = users
            else:
                self._prepare_users.pop(session_id, None)
                self._prepare_locks.pop(session_id, None)

    @contextlib.contextmanager
    def _prepare_slot(self, session_id: str):
        lock = self._prepare_lock(session_id)
        try:
            with lock:
                yield
        finally:
            self._drop_prepare_lock(session_id)

    def _cleanup(self) -> None:
        os.makedirs(self.cache_dir, exist_ok=True)
        cutoff = time.time() - 7 * 24 * 60 * 60
        try:
            stale = [
                entry.path for entry in os.scandir(self.cache_dir)
                if entry.is_dir() and entry.stat().st_mtime < cutoff
            ]
        except OSError:
            return
        for path in stale:
            self._reclaim_cache_dir(path)

    def _reclaim_cache_dir(self, path: str) -> None:
        """Delete a stale cache directory only if nothing is using it.

        The episode's prepare lock is taken without blocking, so a preparation
        in flight (including this one) is never disturbed, and the directory is
        renamed before it is deleted, so a rebuild that lands at the same path
        keeps its files.
        """
        session_id = os.path.basename(path)
        lock = self._prepare_lock(session_id)
        try:
            if not lock.acquire(blocking=False):
                return
            try:
                with self._lock:
                    served_at = self._served_at.get(session_id)
                    if served_at is not None and time.time() - served_at < _RECENTLY_SERVED_SECONDS:
                        return
                    self._sessions.pop(session_id, None)
                    self._served_at.pop(session_id, None)
                detached = f"{path}.stale.{uuid.uuid4().hex[:8]}"
                try:
                    os.rename(path, detached)
                except OSError:
                    return
                shutil.rmtree(detached, ignore_errors=True)
            finally:
                lock.release()
        finally:
            self._drop_prepare_lock(session_id)

    def _build_subtitle_assets(
        self,
        source: str,
        meta: Dict[str, Any],
        sidecars: List[str],
        out_dir: str,
        ffmpeg: str,
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Convert every embedded and sidecar subtitle track into WebVTT in `out_dir`.

        Returns the converted assets and the labels that could not be converted,
        so a caller can decide whether a partial result is good enough.
        """
        subtitle_sources = [
            (source, stream, _track_label(stream, f"Subtitle {i + 1}"), _safe_language(str((stream.get("tags") or {}).get("language") or "")))
            for i, stream in enumerate(meta.get("subtitles") or [])
        ]
        for sidecar in sidecars:
            subtitle_sources.append((sidecar, None, os.path.basename(sidecar), ""))

        assets: List[Dict[str, Any]] = []
        failed: List[str] = []
        for sub_index, (sub_source, stream, label, language) in enumerate(subtitle_sources):
            asset = f"subtitle_{sub_index}.vtt"
            command = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", sub_source]
            if stream is not None:
                command.extend(["-map", f"0:{stream['index']}"])
            else:
                command.extend(["-map", "0:s:0"])
            command.extend(["-c:s", "webvtt", "-f", "webvtt", os.path.join(out_dir, asset)])
            try:
                _run_ffmpeg(command, timeout=600)
                assets.append({
                    "label": _hls_text(label),
                    "language": language,
                    "asset": asset,
                })
            except Exception as exc:
                logger.info("Skipping unconvertible subtitle %s: %s", label, exc)
                failed.append(_hls_text(label))
        return assets, failed

    def _read_playback_meta(self, target_dir: str) -> Optional[Dict[str, Any]]:
        try:
            with open(os.path.join(target_dir, "playback.json"), "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _write_playback_meta(
        self,
        out_dir: str,
        subtitle_assets: List[Dict[str, Any]],
        sidecar_fingerprint: str,
    ) -> None:
        payload = {"subtitle_tracks": subtitle_assets, "sidecar_fingerprint": sidecar_fingerprint}
        path = os.path.join(out_dir, "playback.json")
        temp_path = f"{path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(temp_path, path)

    def _subtitle_assets(self, target_dir: str) -> List[Dict[str, Any]]:
        stored = self._read_playback_meta(target_dir)
        if stored is not None:
            tracks = stored.get("subtitle_tracks")
            if isinstance(tracks, list):
                return [track for track in tracks if isinstance(track, dict) and track.get("asset")]
        assets: List[Dict[str, Any]] = []
        try:
            for name in os.listdir(target_dir):
                match = re.fullmatch(r"subtitle_(\d+)\.vtt", name)
                if match:
                    assets.append({"label": f"Subtitle {int(match.group(1)) + 1}", "language": "", "asset": name})
        except OSError:
            pass
        return assets

    def _refresh_subtitles(
        self,
        target_dir: str,
        source: str,
        meta: Dict[str, Any],
        sidecars: List[str],
        sidecar_fingerprint: str,
        ffmpeg: str,
    ) -> None:
        """Re-convert only the subtitle tracks when the sidecar set changed.

        The video and audio assets are kept, so editing or adding a sidecar
        subtitle does not re-encode the episode.
        """
        parent = os.path.dirname(target_dir)
        temp_dir = tempfile.mkdtemp(prefix=f"{os.path.basename(target_dir)}.subs.", dir=parent)
        try:
            assets, failed = self._build_subtitle_assets(source, meta, sidecars, temp_dir, ffmpeg)
            if failed:
                # Leave the previous tracks and fingerprint in place so the next
                # play retries instead of serving a hole where a track used to be.
                logger.warning(
                    "Keeping the previous subtitle tracks for %s; could not convert %s",
                    source, ", ".join(failed),
                )
                return
            keep = set()
            for asset in assets:
                os.replace(os.path.join(temp_dir, asset["asset"]), os.path.join(target_dir, asset["asset"]))
                keep.add(asset["asset"])
            for name in os.listdir(target_dir):
                if re.fullmatch(r"subtitle_\d+\.vtt", name) and name not in keep:
                    try:
                        os.remove(os.path.join(target_dir, name))
                    except OSError:
                        pass
            self._write_playback_meta(target_dir, assets, sidecar_fingerprint)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def prepare(self, root: str, item_id: str) -> Dict[str, Any]:
        source = resolve_library_path(root, item_id)
        library_root = os.path.realpath(os.path.abspath(os.path.expanduser(root or "")))
        meta = _probe_media(source)
        video = meta.get("video")
        if not video:
            raise ValueError("This file does not contain a video track")
        stat = os.stat(source)
        session_id = hashlib.sha256(
            f"{os.path.realpath(source)}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")
        ).hexdigest()[:32]
        target_dir = os.path.join(self.cache_dir, session_id)
        ffmpeg = find_ffmpeg()
        sidecars = _collect_sidecars(source, library_root)
        sidecar_fingerprint = _sidecar_fingerprint(sidecars)

        with self._prepare_slot(session_id):
            self._cleanup()
            if not os.path.isfile(os.path.join(target_dir, "master.m3u8")):
                parent = os.path.dirname(target_dir)
                os.makedirs(parent, exist_ok=True)
                temp_dir = tempfile.mkdtemp(prefix=f"{session_id}.", dir=parent)
                try:
                    video_codec = str(video.get("codec_name") or "").lower()
                    pix_fmt = str(video.get("pix_fmt") or "").lower()
                    video_args = ["-c:v", "copy"] if video_codec in ("h264", "avc") and pix_fmt in ("yuv420p", "") else [
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p"
                    ]
                    video_cmd = [
                        ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", source,
                        "-map", f"0:{video['index']}", "-an", *video_args,
                        "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
                        "-hls_flags", "independent_segments+temp_file",
                        "-hls_segment_filename", os.path.join(temp_dir, "video_%05d.ts"),
                        os.path.join(temp_dir, "video.m3u8"),
                    ]
                    _run_ffmpeg(video_cmd)

                    audio_tracks = meta.get("audio") or []
                    for audio_index, stream in enumerate(audio_tracks):
                        audio_codec = str(stream.get("codec_name") or "").lower()
                        audio_args = ["-c:a", "copy"] if audio_codec == "aac" else ["-c:a", "aac", "-b:a", "192k"]
                        audio_cmd = [
                            ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", source,
                            "-map", f"0:{stream['index']}", "-vn", *audio_args,
                            "-f", "hls", "-hls_time", "6", "-hls_playlist_type", "vod",
                            "-hls_flags", "independent_segments+temp_file",
                            "-hls_segment_filename", os.path.join(temp_dir, f"audio_{audio_index}_%05d.ts"),
                            os.path.join(temp_dir, f"audio_{audio_index}.m3u8"),
                        ]
                        _run_ffmpeg(audio_cmd)

                    subtitle_assets, failed_subtitles = self._build_subtitle_assets(
                        source, meta, sidecars, temp_dir, ffmpeg
                    )
                    if failed_subtitles:
                        logger.warning(
                            "Subtitle conversion for %s was incomplete (%s); the next play will retry",
                            source, ", ".join(failed_subtitles),
                        )

                    master = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS"]
                    audio_tracks = meta.get("audio") or []
                    if audio_tracks:
                        for audio_index, stream in enumerate(audio_tracks):
                            language = _safe_language(str((stream.get("tags") or {}).get("language") or ""))
                            label = _hls_text(_track_label(stream, f"Audio {audio_index + 1}"))
                            default = ",DEFAULT=YES" if audio_index == 0 else ",DEFAULT=NO"
                            lang_field = f',LANGUAGE="{language}"' if language else ""
                            master.append(
                                f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{label}"{lang_field}'
                                f'{default},AUTOSELECT=YES,URI="audio_{audio_index}.m3u8"'
                            )
                        master.extend(['#EXT-X-STREAM-INF:BANDWIDTH=12000000,AUDIO="audio"', "video.m3u8"])
                    else:
                        master.extend(["#EXT-X-STREAM-INF:BANDWIDTH=12000000", "video.m3u8"])
                    with open(os.path.join(temp_dir, "master.m3u8"), "w", encoding="utf-8", newline="\n") as f:
                        f.write("\n".join(master) + "\n")
                    # Recording the fingerprint would tell the next play there is
                    # nothing to redo, so only commit it once every track converted.
                    self._write_playback_meta(
                        temp_dir, subtitle_assets, "" if failed_subtitles else sidecar_fingerprint
                    )
                    if os.path.isdir(target_dir):
                        shutil.rmtree(target_dir, ignore_errors=True)
                    os.replace(temp_dir, target_dir)
                except Exception:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    raise
            else:
                stored = self._read_playback_meta(target_dir)
                if stored is None or stored.get("sidecar_fingerprint") != sidecar_fingerprint:
                    try:
                        self._refresh_subtitles(
                            target_dir, source, meta, sidecars, sidecar_fingerprint, ffmpeg
                        )
                    except Exception as exc:
                        logger.warning("Could not refresh subtitles for %s: %s", source, exc)
            with self._lock:
                self._sessions[session_id] = target_dir
                self._served_at[session_id] = time.time()

        subtitle_assets = self._subtitle_assets(target_dir)

        return {
            "session_id": session_id,
            "playlist_url": f"/media/{session_id}/master.m3u8",
            "duration": meta["duration"],
            "audio_tracks": [
                {
                    "index": i,
                    "language": _safe_language(str((s.get("tags") or {}).get("language") or "")),
                    "label": _track_label(s, f"Audio {i + 1}"),
                }
                for i, s in enumerate(meta.get("audio") or [])
            ],
            "subtitle_tracks": [
                {**track, "url": f"/media/{session_id}/{track['asset']}"}
                for track in subtitle_assets
            ],
        }

    def get_asset(self, session_id: str, filename: str) -> Optional[Tuple[str, str]]:
        if not re.fullmatch(r"[a-f0-9]{32}", str(session_id or "")):
            return None
        filename = str(filename or "")
        if not filename or os.path.basename(filename) != filename or filename in (".", ".."):
            return None
        if not (
            filename in ("master.m3u8", "video.m3u8")
            or re.fullmatch(r"audio_\d+\.m3u8", filename)
            or re.fullmatch(r"video_\d+\.ts", filename)
            or re.fullmatch(r"audio_\d+_\d+\.ts", filename)
            or re.fullmatch(r"subtitle_\d+\.vtt", filename)
        ):
            return None
        with self._lock:
            directory = self._sessions.get(session_id)
            if directory:
                self._served_at[session_id] = time.time()
        if not directory:
            return None
        target = os.path.realpath(os.path.join(directory, filename))
        try:
            if os.path.commonpath((os.path.realpath(directory), target)) != os.path.realpath(directory):
                return None
        except ValueError:
            return None
        if not os.path.isfile(target):
            return None
        extension = os.path.splitext(target)[1].lower()
        mime = HLS_MIME_TYPES.get(extension, "application/octet-stream")
        return target, mime


PLAYBACK_MANAGER = PlaybackManager()
