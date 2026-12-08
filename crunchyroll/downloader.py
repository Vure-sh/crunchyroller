import hashlib
import inspect
import json
import logging
import os
import queue
import shutil
import random
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import requests

logger = logging.getLogger("crunchyroll.downloader")

from .api import (
    _SUBTITLE_LOCALE_ALIASES,
    delete_stream,
    get_episode,
    get_episode_chapters,
    get_episode_download,
    get_episode_info,
    get_season_episodes,
    get_series,
    purge_orphan_streams,
)
from .decryptor import decrypt_mp4, decrypt_stream
from .drm import get_license
from .http_client import CrunchyrollHttpClient
from .integrity import StreamValidator, atomic_finalize
from .merger import find_ffmpeg, merge_everything
from .mpd import (
    expand_timeline,
    get_available_cdn_mirrors,
    get_base_url,
    get_kids,
    get_manifest_subtitles,
    get_pssh,
    parse_dash_duration,
    parse_manifest,
)
from .session_pool import ConcurrencyConfig, SessionPool
from .stream_assembler import StreamAssembler
from .tools import run_n_m3u8dl_re
from .types import (
    AudioUnavailableError,
    DEFAULT_DOWNLOAD_DIR,
    DubVersion,
    EpisodeInfo,
    EpisodeMetadata,
    MediaTrack,
    PlaybackStream,
    SeasonEpisode,
)
from .utils import (
    OutputPathInfo,
    build_output_path,
    locale_base,
    resolve_season_folder,
    sanitize_filename,
    track_title,
)

MAX_WORKERS = 16
MAX_RETRIES = 5
BACKOFF_FACTOR = 1.5

_GLOBAL_SESSION_POOL: Optional[SessionPool] = None
_GLOBAL_POOL_LOCK = threading.Lock()


def _get_global_session_pool() -> SessionPool:
    global _GLOBAL_SESSION_POOL
    with _GLOBAL_POOL_LOCK:
        if _GLOBAL_SESSION_POOL is None:
            _GLOBAL_SESSION_POOL = SessionPool(
                config=ConcurrencyConfig(
                    pool_size=64,
                    min_workers=8,
                    max_workers=16,
                    initial_workers=16,
                )
            )
        return _GLOBAL_SESSION_POOL


def _clean_tag(tag: str) -> str:
    """strip xml namespace prefix"""
    return tag.split("}")[-1] if "}" in tag else tag


def build_url(
    base_url: str, representation_id: str, pattern: str, number: Optional[int] = None
) -> str:
    """build the segment url like the go version does"""
    res = pattern
    if number is not None:
        formatted_num = f"{number:05d}"
        res = res.replace("$Number%05d$", formatted_num)
        res = res.replace("$Number$", formatted_num)
    res = res.replace("$RepresentationID$", representation_id)
    return base_url + res


def _invoke_progress_cb(
    cb: Optional[Callable],
    title: str,
    completed: int,
    total: int,
    speed_str: str,
    speed_mb_s: float,
    status: str,
    eta_seconds: Optional[float] = None,
) -> None:
    """Invoke progress callback safely supporting various callback signatures."""
    if not cb:
        return
    try:
        sig = inspect.signature(cb)
        num_params = len(sig.parameters)
        if num_params == 6:
            cb(title, completed, total, speed_str, status, eta_seconds)
        elif num_params == 5:
            cb(title, completed, total, speed_str, status)
        elif num_params == 3:
            cb(completed, total, speed_mb_s)
        elif num_params == 4:
            cb(title, completed, total, speed_str)
        else:
            cb(title, completed, total, speed_str, status)
    except (TypeError, ValueError):
        try:
            cb(title, completed, total, speed_str, status)
        except Exception:
            try:
                cb(completed, total, speed_mb_s)
            except Exception:
                pass


def get_partial_dir(download_dir: Optional[str], ep_id: Union[str, int]) -> str:
    """Returns absolute path to the partial downloads directory for an episode."""
    base = download_dir or DEFAULT_DOWNLOAD_DIR
    return os.path.abspath(os.path.join(base, ".cr_partials", str(ep_id)))


def compute_manifest_sig(video_rep_id: str, audio_tracks_info: List[str], timeline_len: int = 0) -> str:
    """Computes a stable hash of stream parameters to verify partial resume compatibility."""
    raw = f"{video_rep_id}:{','.join(sorted(audio_tracks_info))}:{timeline_len}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def load_partial_manifest(partial_dir: str) -> Optional[Dict[str, Any]]:
    """Loads manifest.json from partial_dir if valid."""
    manifest_path = os.path.join(partial_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_partial_manifest(partial_dir: str, manifest: Dict[str, Any]) -> None:
    """Atomically writes manifest.json in partial_dir."""
    os.makedirs(partial_dir, exist_ok=True)
    manifest_path = os.path.join(partial_dir, "manifest.json")
    tmp_path = f"{manifest_path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, manifest_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def purge_partial(partial_dir: str) -> None:
    """Safely removes partial directory and all partial files upon successful completion."""
    if partial_dir and os.path.isdir(partial_dir):
        try:
            shutil.rmtree(partial_dir, ignore_errors=True)
        except Exception:
            pass



def download_parts(
    base_url: str,
    representation_id: str,
    adaptation_set: ET.Element,
    keys: Dict[bytes, bytes],
    ep_title: str = "",
    progress_cb: Optional[Callable] = None,
    pool: Optional[SessionPool] = None,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    track_type: str = "video",
    period_duration_seconds: Optional[float] = None,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    partial_dir: Optional[str] = None,
    track_id: Optional[str] = None,
    resume: bool = True,
) -> str:
    """Download all track segments using high-performance streaming assembly, session pool, and partial resume."""
    # SegmentTemplate may be inherited from AdaptationSet, Representation,
    # or a parent Period/MPD. Use the same descendant resolution as the
    # timeline parser so URL patterns and segment counts cannot disagree.
    seg_template = next(
        (elem for elem in adaptation_set.iter() if _clean_tag(elem.tag) == "SegmentTemplate"),
        None,
    )

    init_file = seg_template.attrib.get("initialization", "") if seg_template is not None else ""
    media_file = seg_template.attrib.get("media", "") if seg_template is not None else ""

    timeline = expand_timeline(
        adaptation_set,
        period_duration_seconds=period_duration_seconds,
    )
    total = len(timeline)

    # Use existing session pool or create a new dedicated instance
    own_pool = False
    if pool is None:
        cfg = concurrency_config or ConcurrencyConfig(
            min_workers=8,
            max_workers=16,
            initial_workers=16,
            aimd_enabled=True,
            hedging_enabled=False,
            pool_size=64,
        )
        pool = SessionPool(config=cfg)
        own_pool = True

    track_key = track_id or f"{track_type}_{representation_id}"
    is_partial = bool(partial_dir and resume)

    try:
        # Create raw output path
        if is_partial:
            os.makedirs(partial_dir, exist_ok=True)
            raw_path = os.path.join(partial_dir, f"{track_key}.raw.mp4")
        else:
            raw_tmp = tempfile.NamedTemporaryFile(suffix=".raw.mp4", delete=False)
            raw_path = raw_tmp.name
            raw_tmp.close()

        # Handle direct single-file streams (e.g. Blue Lock SegmentBase with direct BaseURL)
        if total == 0:
            media_url = build_url(base_url, representation_id, init_file) if init_file else base_url
            headers = {
                "Origin": "https://static.crunchyroll.com",
                "Referer": "https://static.crunchyroll.com/",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
            }
            chunk_size = 512 * 1024

            def _file_progress(completed_bytes: int, total_bytes: int, speed_mb_s: float) -> None:
                if total_bytes > 0:
                    percent = min(100.0, completed_bytes * 100.0 / total_bytes)
                    progress_text = (
                        f"\rDownloading {track_type}: {completed_bytes / (1024 * 1024):.1f} / "
                        f"{total_bytes / (1024 * 1024):.1f} MB ({percent:5.1f}%) "
                        f"[{speed_mb_s:.2f} MB/s]"
                    )
                    callback_total = total_bytes
                else:
                    progress_text = (
                        f"\rDownloading {track_type}: {completed_bytes / (1024 * 1024):.1f} MB "
                        f"[{speed_mb_s:.2f} MB/s]"
                    )
                    callback_total = 0
                try:
                    print(progress_text, end="", flush=True)
                except Exception:
                    pass
                if progress_cb:
                    # Calculate ETA
                    eta_seconds = None
                    if speed_mb_s > 0 and total_bytes > completed_bytes:
                        remaining_bytes = total_bytes - completed_bytes
                        eta_seconds = remaining_bytes / (speed_mb_s * 1024 * 1024)
                    
                    _invoke_progress_cb(
                        progress_cb,
                        ep_title,
                        completed_bytes,
                        callback_total,
                        f"{speed_mb_s:.2f} MB/s",
                        speed_mb_s,
                        f"{track_type}-file",
                        eta_seconds,
                    )

            total_bytes = 0
            start_time = time.time()
            total_bytes = pool.download_file_stream(
                media_url,
                raw_path,
                headers=headers,
                timeout=30,
                chunk_size=chunk_size,
                progress_callback=_file_progress,
                parallel_ranges=8,
                range_size=4 * 1024 * 1024,
                pause_event=pause_event,
                cancel_event=cancel_event,
            )
            elapsed = time.time() - start_time
            speed_mb = total_bytes / max(elapsed, 0.001) / (1024 * 1024)
            speed_str = f"{speed_mb:.2f} MB/s"
            _invoke_progress_cb(
                progress_cb,
                ep_title,
                total_bytes,
                total_bytes,
                speed_str,
                speed_mb,
                f"{track_type}-file",
            )

            if sys.stdout is not None:
                try:
                    print("\nFinished downloading!")
                except Exception:
                    pass

            # Probe the complete encrypted source before decryption. This is
            # essential for SegmentBase manifests, where one BaseURL is the
            # entire fMP4 rather than a list of independently checked parts.
            StreamValidator.log_timing(raw_path, f"{track_type} encrypted source")

            decrypted_tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
            decrypted_path = decrypted_tmp.name
            decrypted_tmp.close()

            decrypt_mp4(raw_path, keys, decrypted_path)
            StreamValidator.log_timing(decrypted_path, f"{track_type} decrypted")
            if os.path.exists(raw_path):
                try:
                    os.remove(raw_path)
                except Exception:
                    pass

            return decrypted_path

        # Check if resuming from previous partial download
        resume_from_index = 0
        resume_offset = 0
        if is_partial:
            p_manifest = load_partial_manifest(partial_dir)
            if p_manifest and "tracks" in p_manifest:
                t_info = p_manifest["tracks"].get(track_key)
                if t_info and t_info.get("total_segments") == total and os.path.exists(raw_path):
                    saved_idx = int(t_info.get("completed_segments", 0))
                    saved_bytes = int(t_info.get("bytes_written", 0))
                    actual_size = os.path.getsize(raw_path)
                    if saved_idx > 0 and actual_size >= saved_bytes:
                        resume_from_index = saved_idx
                        resume_offset = saved_bytes
                        if sys.stdout is not None:
                            try:
                                print(
                                    f"\nResuming {track_type} ({track_key}) from segment {resume_from_index + 1}/{total} "
                                    f"({resume_offset / (1024 * 1024):.1f} MB already downloaded)..."
                                )
                            except Exception:
                                pass

        # Step 1: Download and write initialization segment directly if not resuming
        init_written = False
        if resume_from_index > 0:
            init_written = True
            init_data = b""
        else:
            init_url = build_url(base_url, representation_id, init_file)
            init_data = pool.download_segment(
                init_url,
                pause_event=pause_event,
                cancel_event=cancel_event,
            )

        # Step 2: Initialize bounded streaming assembler (< 32 MB RAM)
        assembler = StreamAssembler(
            output_path=raw_path,
            total_segments=total,
            max_in_flight_mb=32,
            start_index=1,
            resume_from_index=resume_from_index,
            resume_offset=resume_offset,
            init_written=init_written,
        )
        if not init_written:
            assembler.write_init(init_data)

        # Step 3: Concurrent segment downloading with AIMD dynamic worker scaling
        job_queue: queue.Queue = queue.Queue()
        for i, item in enumerate(timeline, start=1):
            if i <= resume_from_index:
                continue
            seg_url = build_url(base_url, representation_id, media_file, item)
            job_queue.put((i, seg_url))

        completed_count = resume_from_index
        downloaded_bytes = resume_offset
        start_time = time.time()
        progress_lock = threading.Lock()
        worker_error: List[Exception] = []
        active_requests = 0

        checkpoint_lock = threading.Lock()
        last_checkpoint_idx = resume_from_index

        def _save_checkpoint(force: bool = False):
            nonlocal last_checkpoint_idx
            if not is_partial:
                return
            with checkpoint_lock:
                current_flushed_idx, current_flushed_bytes = assembler.get_checkpoint()
                if not force and (current_flushed_idx - last_checkpoint_idx < 25):
                    return
                last_checkpoint_idx = current_flushed_idx
                cur_m = load_partial_manifest(partial_dir) or {"schema": 1, "tracks": {}}
                cur_m.setdefault("tracks", {})
                cur_m["tracks"][track_key] = {
                    "completed_segments": current_flushed_idx,
                    "total_segments": total,
                    "bytes_written": current_flushed_bytes,
                    "raw_file": os.path.basename(raw_path),
                }
                save_partial_manifest(partial_dir, cur_m)

        # Global pause tracking (must not multiply across 16 threads)
        pause_state_lock = threading.Lock()
        is_paused = False
        pause_start_time = 0.0
        total_paused_time = 0.0

        # Smooth rolling speed calculation
        last_speed_time = time.time()
        last_speed_bytes = 0
        current_speed_mb = 0.0

        max_allowed_workers = pool.config.max_workers

        def _worker_loop():
            nonlocal completed_count, downloaded_bytes, active_requests
            nonlocal is_paused, pause_start_time, total_paused_time
            nonlocal last_speed_time, last_speed_bytes, current_speed_mb

            while not job_queue.empty() and not worker_error:
                if cancel_event and cancel_event.is_set():
                    _save_checkpoint(force=True)
                    assembler.abort(InterruptedError("Download cancelled by user"))
                    break
                if pause_event and not pause_event.is_set():
                    _save_checkpoint(force=True)
                    with pause_state_lock:
                        if not is_paused:
                            is_paused = True
                            pause_start_time = time.time()

                    _invoke_progress_cb(
                        progress_cb,
                        ep_title,
                        completed_count,
                        total,
                        "0 MB/s",
                        0.0,
                        f"{track_type}-paused",
                    )
                    while not pause_event.is_set():
                        if cancel_event and cancel_event.is_set():
                            break
                        pause_event.wait(timeout=0.2)

                    with pause_state_lock:
                        if is_paused:
                            is_paused = False
                            total_paused_time += max(0.0, time.time() - pause_start_time)
                            with progress_lock:
                                last_speed_time = time.time()
                                last_speed_bytes = downloaded_bytes
                                current_speed_mb = 0.0

                    if cancel_event and cancel_event.is_set():
                        _save_checkpoint(force=True)
                        assembler.abort(InterruptedError("Download cancelled by user"))
                        break

                try:
                    idx, url = job_queue.get_nowait()
                except queue.Empty:
                    break

                try:
                    with progress_lock:
                        active_requests += 1
                    seg_data = pool.download_segment(
                        url,
                        pause_event=pause_event,
                        cancel_event=cancel_event,
                    )
                    assembler.add_segment(idx, seg_data)
                    _save_checkpoint(force=False)

                    with progress_lock:
                        active_requests -= 1
                        completed_count += 1
                        downloaded_bytes += len(seg_data)
                        cur_completed = completed_count
                        cur_bytes = downloaded_bytes
                        cur_active = active_requests

                        now = time.time()
                        dt = now - last_speed_time
                        if dt >= 0.5:
                            d_bytes = cur_bytes - last_speed_bytes
                            instant_speed = (d_bytes / dt) / (1024 * 1024)
                            if current_speed_mb <= 0.0:
                                current_speed_mb = instant_speed
                            else:
                                current_speed_mb = 0.6 * instant_speed + 0.4 * current_speed_mb
                            last_speed_time = now
                            last_speed_bytes = cur_bytes
                        elif current_speed_mb <= 0.0:
                            effective_elapsed = max(0.001, (now - start_time) - total_paused_time)
                            current_speed_mb = (cur_bytes / effective_elapsed / (1024 * 1024))

                        speed_mb = current_speed_mb
                        speed_str = f"{speed_mb:.2f} MB/s"
                        percent = (100 * cur_completed) // total if total > 0 else 100

                    if sys.stdout is not None:
                        try:
                            sys.stdout.write(
                                f"\rDownloaded {cur_completed} of {total} segments ({percent}%) "
                                f"[{speed_str}; {cur_active} active]"
                            )
                            sys.stdout.flush()
                        except Exception:
                            pass

                    _invoke_progress_cb(
                        progress_cb,
                        ep_title,
                        cur_completed,
                        total,
                        speed_str,
                        speed_mb,
                        track_type,
                    )
                except Exception as ex:
                    with progress_lock:
                        active_requests = max(0, active_requests - 1)
                        worker_error.append(ex)
                        failed_count = completed_count
                    print(
                        f"\nDownload failed for {track_type} segment {idx}/{total} "
                        f"after {failed_count} completed: {type(ex).__name__}: {ex}"
                    )
                    assembler.abort(ex)
                    _save_checkpoint(force=True)
                    _invoke_progress_cb(
                        progress_cb,
                        ep_title,
                        completed_count,
                        total,
                        "0 MB/s",
                        0.0,
                        "failed",
                    )
                    break
                finally:
                    job_queue.task_done()

        # Spawn worker threads dynamically
        num_workers = min(total, max(pool.config.min_workers, pool.get_recommended_workers()))
        threads: List[threading.Thread] = []
        for _ in range(num_workers):
            t = threading.Thread(target=_worker_loop, daemon=True)
            t.start()
            threads.append(t)

        for t in threads:
            t.join()

        _save_checkpoint(force=True)

        if cancel_event and cancel_event.is_set():
            if not is_partial and os.path.exists(raw_path):
                try:
                    os.remove(raw_path)
                except Exception:
                    pass
            raise InterruptedError("Download cancelled by user")

        if worker_error:
            if sys.stdout is not None:
                try:
                    print()
                except Exception:
                    pass
            raise worker_error[0]

        try:
            if sys.stdout is not None:
                print("\nFinished downloading!")
        except Exception:
            pass

        # Finalize raw stream sequential assembly
        assembler.finish()
        _save_checkpoint(force=True)

        # Step 4: Decrypt raw MP4 to decrypted output temp file
        StreamValidator.log_timing(raw_path, f"{track_type} encrypted source")
        decrypted_tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        decrypted_path = decrypted_tmp.name
        decrypted_tmp.close()

        decrypt_mp4(raw_path, keys, decrypted_path)
        StreamValidator.log_timing(decrypted_path, f"{track_type} decrypted")
        if not is_partial and os.path.exists(raw_path):
            try:
                os.remove(raw_path)
            except Exception:
                pass

        return decrypted_path

    finally:
        if own_pool and pool:
            pool.close()



def download_subs(
    url: str,
    pool: Optional[SessionPool] = None,
    client: Optional[CrunchyrollHttpClient] = None,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    target_dir: Optional[str] = None,
) -> str:
    """grab subs and stash in a temp file, validating payload format with authentication support"""
    session_pool = pool or _get_global_session_pool()
    headers = {}
    if client and getattr(client, "token", None):
        headers["Authorization"] = f"Bearer {client.token}"
    content = session_pool.download_segment(
        url,
        headers=headers if headers else None,
        pause_event=pause_event,
        cancel_event=cancel_event,
    )
    if not content or content.strip().startswith(b"<?xml") or b"<Error>" in content:
        raise RuntimeError(f"Invalid subtitle response from {session_pool._safe_url(url)}")
    suffix = ".vtt" if b"WEBVTT" in content[:40] else ".ass"
    if target_dir and os.path.exists(target_dir):
        tmp_file = tempfile.NamedTemporaryFile(dir=target_dir, suffix=suffix, delete=False)
    else:
        tmp_file = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    tmp_path = tmp_file.name
    tmp_file.write(content)
    tmp_file.close()
    logger.info("Saved subtitle track (%d bytes, format=%s) to: %s", len(content), suffix, tmp_path)
    return tmp_path


def _find_master_version(versions: List[DubVersion], default_locale: str = "") -> Optional[DubVersion]:
    """Find the master/original audio version that hosts the full dialogue subtitle catalog."""
    if not versions:
        return None
    for v in versions:
        if (getattr(v, "audio_locale", "") or "").lower() == "ja-jp":
            return v
    if default_locale:
        def_clean = default_locale.lower()
        for v in versions:
            if (getattr(v, "audio_locale", "") or "").lower() == def_clean:
                return v
    return versions[0]


def _try_fallback_subtitles(
    client: CrunchyrollHttpClient,
    info: EpisodeInfo,
    locale: str,
    pool: Optional[SessionPool] = None,
    exclude_id: str = "",
    target_dir: Optional[str] = None,
) -> Optional[str]:
    """Attempt to find and download subtitles for locale from candidate dub versions or MPD manifests."""
    candidate_versions = [
        v for v in (getattr(info.episode_metadata, "versions", []) or [])
        if v.guid
    ]
    target_clean = locale.strip().lower()
    is_target_signs = target_clean.endswith("-signs")
    is_target_cc = target_clean.endswith("-cc")
    base_target = locale_base(target_clean).lower()
    lang_prefix = base_target.split("-")[0]

    master_v = _find_master_version(
        getattr(info.episode_metadata, "versions", []) or [],
        getattr(info.episode_metadata, "audio_locale", ""),
    )
    master_guid = getattr(master_v, "guid", "")
    master_locale = (getattr(master_v, "audio_locale", "") or "ja-jp").lower()

    def _cand_prio(v):
        v_loc = (getattr(v, "audio_locale", "") or "").lower()
        v_guid = getattr(v, "guid", "")
        if not is_target_signs and not is_target_cc:
            if v_guid == master_guid or v_loc == master_locale:
                return 0
            if v_loc in {target_clean, base_target}:
                return 1
            if v_loc.split("-")[0] == lang_prefix:
                return 2
        else:
            if v_loc in {target_clean, base_target}:
                return 0
            if v_loc.split("-")[0] == lang_prefix:
                return 1
            if v_guid == master_guid or v_loc == master_locale:
                return 2
        if v_guid != exclude_id:
            return 3
        return 4

    candidate_versions.sort(key=_cand_prio)
    logger.info(
        "Attempting fallback subtitles for '%s' across %d candidate version(s)...",
        locale,
        len(candidate_versions),
    )

    for version in candidate_versions:
        v_ep = None
        try:
            v_ep = get_episode(client, version.guid, debug=False, playback_id=version.guid, queue=1)
            v_loc = (getattr(version, "audio_locale", "") or "").lower()
            is_v_master = (version.guid == master_guid or v_loc == master_locale)
            if not is_v_master:
                v_base = locale_base(v_loc)
                for k in list(v_ep.subtitles.keys()):
                    k_c = str(k or "").strip().lower()
                    if not k_c.endswith("-cc") and not k_c.endswith("-signs"):
                        if locale_base(k_c) == v_base or k_c.split("-")[0] == v_base.split("-")[0]:
                            s = v_ep.subtitles[k]
                            s.is_signs = True
                            s.language = f"{v_base}-signs"
                            v_ep.subtitles[f"{v_base}-signs"] = s
                            del v_ep.subtitles[k]
            # 1. Check v_ep.subtitles via flexible resolver
            matched_sub = _find_matching_subtitle(v_ep.subtitles, locale)
            if matched_sub and getattr(matched_sub, "url", None):
                logger.info(
                    "Found matching fallback subtitle in version %s (%s): %s -> %s",
                    version.guid,
                    getattr(version, "audio_locale", "unknown"),
                    locale,
                    matched_sub.url,
                )
                try:
                    res = download_subs(matched_sub.url, pool=pool, client=client, target_dir=target_dir)
                    if res:
                        return res
                except Exception as exc:
                    logger.warning("Fallback subtitle download failed from version %s: %s", version.guid, exc)

            # 2. Check v_ep MPD manifest for embedded text/vtt tracks
            if v_ep.manifest_url:
                try:
                    manifest = parse_manifest(client, v_ep.manifest_url)
                    manifest_subs = get_manifest_subtitles(manifest, manifest_url=v_ep.manifest_url)
                    matched_url = _find_matching_subtitle(manifest_subs, locale)
                    if matched_url:
                        if isinstance(matched_url, str):
                            m_target = matched_url
                        else:
                            m_target = getattr(matched_url, "url", str(matched_url))
                        logger.info(
                            "Found matching manifest subtitle in version %s (%s): %s -> %s",
                            version.guid,
                            getattr(version, "audio_locale", "unknown"),
                            locale,
                            m_target,
                        )
                        res = download_subs(m_target, pool=pool, client=client, target_dir=target_dir)
                        if res:
                            return res
                except Exception as exc:
                    logger.warning("Fallback manifest subtitle parse failed for version %s: %s", version.guid, exc)
        except Exception as exc:
            logger.warning("Failed querying candidate version %s for fallback subtitles: %s", version.guid, exc)
            continue
        finally:
            if v_ep and getattr(v_ep, "token", None):
                delete_stream(client, version.guid, v_ep.token)
    logger.warning("No fallback subtitles found for '%s' across candidate versions.", locale)
    return None



def _is_all_tracks(values: List[str]) -> bool:
    """Return whether a track selection requests every available track."""
    return any(value.strip().lower() in {"all", "*"} for value in values)


def _unique_locales(values: List[str]) -> List[str]:
    """Normalize a locale list while retaining its requested order."""
    result: List[str] = []
    seen = set()
    for value in values:
        locale = value.strip()
        key = locale.lower()
        if locale and key not in seen:
            result.append(locale)
            seen.add(key)
    return result


def _locale_map(values: Dict[str, object]) -> Dict[str, object]:
    """Index locale-keyed records case-insensitively."""
    return {key.strip().lower(): value for key, value in values.items() if key.strip()}


def _find_matching_subtitle(
    subtitle_map: Dict[str, Any], requested_locale: str
) -> Optional[Any]:
    """Resolve a subtitle track flexibly matching exact locale, aliases, or base languages."""
    if not subtitle_map or not requested_locale:
        return None
    req_clean = requested_locale.strip().lower()
    if req_clean.endswith("-signs"):
        req_flavor = "signs"
        req_base = req_clean[:-6]
    elif req_clean.endswith("-cc"):
        req_flavor = "cc"
        req_base = req_clean[:-3]
    else:
        req_flavor = "full"
        req_base = req_clean

    req_canonical = _SUBTITLE_LOCALE_ALIASES.get(req_base, req_base).lower()
    req_prefix = req_canonical.split("-")[0]

    def _get_flavor(k: str, sub: Any) -> str:
        k_l = str(k or "").strip().lower()
        if k_l.endswith("-signs") or getattr(sub, "is_signs", False):
            return "signs"
        if k_l.endswith("-cc") or getattr(sub, "is_cc", False):
            return "cc"
        return "full"

    def _get_base(k: str) -> str:
        k_l = str(k or "").strip().lower()
        if k_l.endswith("-signs"):
            return k_l[:-6]
        if k_l.endswith("-cc"):
            return k_l[:-3]
        return k_l

    # 1. Exact match (e.g. "fr-fr", "fr-fr-signs", or "fr-fr-cc")
    if req_clean in subtitle_map:
        sub = subtitle_map[req_clean]
        if _get_flavor(req_clean, sub) == req_flavor:
            return sub

    # 2. Canonical alias match via _SUBTITLE_LOCALE_ALIASES
    suffix = f"-{req_flavor}" if req_flavor != "full" else ""
    alias_clean = f"{req_canonical}{suffix}"
    if alias_clean in subtitle_map:
        sub = subtitle_map[alias_clean]
        if _get_flavor(alias_clean, sub) == req_flavor:
            return sub

    # 3. Flexible match across alias and language prefixes (STRICTLY same flavor)
    for key, sub in subtitle_map.items():
        if _get_flavor(key, sub) != req_flavor:
            continue
        k_base = _get_base(key)
        k_canonical = _SUBTITLE_LOCALE_ALIASES.get(k_base, k_base).lower()
        k_prefix = k_canonical.split("-")[0]

        if k_base == req_base or k_canonical == req_canonical:
            return sub
        if k_prefix == req_prefix:
            return sub

        sub_lang = str(getattr(sub, "language", "") or "").strip().lower()
        if sub_lang:
            s_base = _get_base(sub_lang)
            s_canonical = _SUBTITLE_LOCALE_ALIASES.get(s_base, s_base).lower()
            if s_canonical == req_canonical or s_canonical.split("-")[0] == req_prefix:
                return sub

    # 4. Fallback across CC boundary ONLY between "full" and "cc" (NEVER into or out of "signs")
    if req_flavor in ("full", "cc"):
        for key, sub in subtitle_map.items():
            if _get_flavor(key, sub) not in ("full", "cc"):
                continue
            k_base = _get_base(key)
            k_canonical = _SUBTITLE_LOCALE_ALIASES.get(k_base, k_base).lower()
            k_prefix = k_canonical.split("-")[0]

            if k_base == req_base or k_canonical == req_canonical:
                return sub
            if k_prefix == req_prefix:
                return sub

            sub_lang = str(getattr(sub, "language", "") or "").strip().lower()
            if sub_lang:
                s_base = _get_base(sub_lang)
                s_canonical = _SUBTITLE_LOCALE_ALIASES.get(s_base, s_base).lower()
                if s_canonical == req_canonical or s_canonical.split("-")[0] == req_prefix:
                    return sub

    return None


def _keys_for_adaptation_set(
    keys: Dict[bytes, bytes], adaptation_set: Optional[ET.Element]
) -> Dict[bytes, bytes]:
    """Return license keys matching all CENC KIDs in an adaptation set."""
    if not keys or adaptation_set is None:
        return keys
    kids = get_kids(adaptation_set)
    if not kids:
        return keys
    normalized_keys = {}
    for candidate, value in keys.items():
        candidate_bytes = bytes(candidate)
        normalized_keys[candidate_bytes] = (candidate, value)
        if len(candidate_bytes) == 16:
            normalized_keys.setdefault(
                uuid.UUID(bytes=candidate_bytes).bytes_le,
                (candidate, value),
            )
    selected = {}
    missing = []
    for kid in kids:
        kid_bytes = bytes(kid)
        match = normalized_keys.get(kid_bytes)
        if match is None and len(kid_bytes) == 16:
            match = normalized_keys.get(uuid.UUID(bytes=kid_bytes).bytes_le)
        if match is None:
            missing.append(kid.hex())
        else:
            selected[match[0]] = match[1]
    if missing:
        print(
            "Warning: Exact adaptation-set KID(s) not matched in license keys, "
            f"falling back to all keys: {', '.join(missing)}"
        )
        return keys
    return selected


def _stream_expired_error(error: Exception) -> bool:
    """Return whether a media failure likely means signed playback URLs expired."""
    message = str(error).lower()
    return any(
        marker in message
        for marker in ("http 401", "http 403", "http 410", "unauthorized", "forbidden")
    )


def _prepare_media_track(
    client: CrunchyrollHttpClient,
    ep: PlaybackStream,
    content_id: str,
    audio_quality: str,
    video_quality: str,
    debug: bool,
    server_index: int = 0,
    bitrate_mode: str = "highest",
) -> Dict[str, object]:
    """Fetch a current MPD and license keys and resolve its media sets."""
    manifest = parse_manifest(client, ep.manifest_url, debug=debug)
    pssh = get_pssh(manifest)
    if not pssh:
        raise RuntimeError("PSSH not found in MPD manifest")

    keys = get_license(client, pssh, content_id, ep.token)
    periods = [e for e in manifest if _clean_tag(e.tag) == "Period"]
    period = periods[0] if periods else manifest
    period_duration_seconds = parse_dash_duration(period.attrib.get("duration"))
    if period_duration_seconds is None:
        period_duration_seconds = parse_dash_duration(
            manifest.attrib.get("mediaPresentationDuration")
        )
    adaptation_sets = [e for e in period if _clean_tag(e.tag) == "AdaptationSet"]

    video_set = None
    audio_set = None
    for aset in adaptation_sets:
        mime = aset.attrib.get("mimeType", "")
        ctype = aset.attrib.get("contentType", "")
        reps = [r for r in aset if _clean_tag(r.tag) == "Representation"]
        is_video = (
            "video" in mime
            or "video" in ctype
            or any("video" in r.attrib.get("mimeType", "") or "video" in r.attrib.get("contentType", "") or "height" in r.attrib for r in reps)
        )
        is_audio = (
            "audio" in mime
            or "audio" in ctype
            or any("audio" in r.attrib.get("mimeType", "") or "audio" in r.attrib.get("contentType", "") or "audio" in r.attrib.get("id", "") or "mp4a" in r.attrib.get("codecs", "") for r in reps)
        )
        if is_video and video_set is None:
            video_set = aset
        elif is_audio and audio_set is None:
            audio_set = aset

    if audio_set is None and len(adaptation_sets) > 1:
        audio_set = adaptation_sets[1]
    if video_set is None and adaptation_sets:
        video_set = adaptation_sets[0]

    if video_set is not None:
        video_mirrors = get_available_cdn_mirrors(video_set)
        if len(video_mirrors) > 1:
            print(f"[CDN] {len(video_mirrors)} mirrors detected in manifest for video track (active: #{server_index + 1})")

    audio_base_url, audio_rep_id = get_base_url(audio_set, False, audio_quality, server_index=server_index, bitrate_mode=bitrate_mode)
    if not audio_base_url or not audio_rep_id:
        raise RuntimeError("failed to get the audio base URL")

    video_base_url, video_rep_id = None, None
    video_keys = []
    if video_quality and str(video_quality).lower() != "none" and video_set is not None:
        video_base_url, video_rep_id = get_base_url(video_set, True, video_quality, server_index=server_index, bitrate_mode=bitrate_mode)
        if not video_base_url or not video_rep_id:
            raise RuntimeError("failed to get the video base URL")
        video_keys = _keys_for_adaptation_set(keys, video_set)

    return {
        "audio_set": audio_set,
        "audio_keys": _keys_for_adaptation_set(keys, audio_set),
        "audio_base_url": audio_base_url,
        "audio_rep_id": audio_rep_id,
        "video_set": video_set,
        "video_keys": video_keys,
        "video_base_url": video_base_url,
        "video_rep_id": video_rep_id,
        "period_duration_seconds": period_duration_seconds,
    }


def download_episode(
    client: CrunchyrollHttpClient,
    base_content_id: str,
    info: EpisodeInfo,
    audio_langs: List[str],
    subs_langs: List[str],
    video_quality: str,
    audio_quality: str,
    debug: bool = False,
    progress_cb: Optional[Callable] = None,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    force_download: bool = False,
    server_index: int = 0,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    download_dir: Optional[str] = None,
    resume: bool = True,
    bitrate_mode: Optional[str] = None,
    audio_fallback: Optional[bool] = None,
) -> str:
    """download all streams for an episode and mux to mkv using shared session pooling and resume support"""
    from .auth import load_config
    cfg = load_config()
    if audio_fallback is None:
        audio_fallback = bool(cfg.get("audio_fallback", True))
    if not bitrate_mode:
        bitrate_mode = cfg.get("bitrate_mode", "highest")
    if cfg.get("use_n_m3u8dl_re", False):
        return _download_episode_n_m3u8dl_re(
            client=client,
            base_content_id=base_content_id,
            info=info,
            audio_langs=audio_langs,
            subs_langs=subs_langs,
            video_quality=video_quality,
            audio_quality=audio_quality,
            debug=debug,
            progress_cb=progress_cb,
            concurrency_config=concurrency_config,
            force_download=force_download,
            server_index=server_index,
            pause_event=pause_event,
            cancel_event=cancel_event,
            download_dir=download_dir,
            audio_fallback=audio_fallback,
        )

    audio_all = _is_all_tracks(audio_langs)
    subs_all = _is_all_tracks(subs_langs)

    if audio_all:
        audio_langs = _unique_locales(
            [version.audio_locale for version in info.episode_metadata.versions if version.audio_locale]
        )
        if not audio_langs:
            audio_langs = [info.episode_metadata.audio_locale or "ja-JP"]
        print(f"Available audio tracks: {', '.join(audio_langs)}")
    else:
        audio_langs = _unique_locales(audio_langs)

    versions: List[DubVersion] = []
    versions_by_locale = {
        version.audio_locale.strip().lower(): version
        for version in info.episode_metadata.versions
        if version.audio_locale.strip()
    }
    for loc in audio_langs:
        version = versions_by_locale.get(loc.lower())
        if version:
            versions.append(version)

    missing_audio = [
        locale for locale in audio_langs
        if locale.lower() not in {version.audio_locale.lower() for version in versions}
    ]

    if not versions:
        # The base audio_locale is a real track even when the versions list
        # is empty (limited metadata): the watcher counts it as available,
        # so the downloader must not skip an episode it can actually serve.
        base_locale = (getattr(info.episode_metadata, "audio_locale", "") or "").strip().lower()
        if base_locale:
            missing_audio = [l for l in missing_audio if l.lower() != base_locale]
        if not audio_fallback and missing_audio and not audio_all:
            missing_list = ", ".join(missing_audio)
            msg = f"Requested audio [{missing_list}] is unavailable for '{info.title}' and audio fallback is disabled."
            print(f"Skipping episode: {msg}")
            logger.info("Skipping episode: %s", msg)
            raise AudioUnavailableError(msg)
        if info.episode_metadata.versions:
            versions.append(info.episode_metadata.versions[0])
        else:
            versions.append(
                DubVersion(
                    guid="",
                    media_guid="",
                    season_guid="",
                    audio_locale=info.episode_metadata.audio_locale,
                    locale="",
                )
            )

    active_streams: Dict[str, str] = {}
    playback_cache: Dict[str, PlaybackStream] = {}
    print(
        f"Downloading: {info.title} (S{info.episode_metadata.season_number:02d}E{info.episode_metadata.episode_number:02d}) from {info.episode_metadata.series_title}"
    )
    print(
        "Tracks planned: "
        f"audio=[{', '.join(track_title(version.audio_locale) for version in versions)}], "
        f"subtitles=[{', '.join(track_title(locale) for locale in subs_langs) or 'all available'}]"
    )

    series_title = sanitize_filename(info.episode_metadata.series_title or "Unknown")
    ep_title = sanitize_filename(info.title or "Unknown")
    season_num = info.episode_metadata.season_number
    ep_num = info.episode_metadata.episode_number

    if not download_dir:
        download_dir = cfg.get("download_dir", DEFAULT_DOWNLOAD_DIR)
    if not download_dir or not download_dir.strip():
        download_dir = DEFAULT_DOWNLOAD_DIR
    base_dir = os.path.abspath(os.path.expanduser(download_dir.strip()))

    partial_dir = get_partial_dir(base_dir, base_content_id) if resume else None

    if force_download and partial_dir:
        purge_partial(partial_dir)

    if partial_dir:
        needed_audio = [v.audio_locale for v in versions if getattr(v, "audio_locale", None)]
        current_sig = compute_manifest_sig(video_quality, needed_audio, 0)
        p_manifest = load_partial_manifest(partial_dir)
        if p_manifest:
            saved_sig = p_manifest.get("manifest_sig")
            if saved_sig and saved_sig != current_sig:
                purge_partial(partial_dir)
                p_manifest = None
        if not p_manifest:
            save_partial_manifest(partial_dir, {
                "schema": 1,
                "ep_id": str(base_content_id),
                "manifest_sig": current_sig,
                "tracks": {},
            })

    is_audio_only = bool(video_quality and str(video_quality).lower() == "none")
    audio_format = str(cfg.get("audio_only_format", "mka")).lower()
    if is_audio_only:
        if audio_format == "mkv":
            ext = ".mkv"
        elif audio_format == "standalone":
            ext = ".m4a"
        else:
            ext = ".mka"
        quality_tag = " [audio]"
    else:
        ext = ".mkv"
        quality_tag = f" [{video_quality}]"

    # Plex and Jellyfin standard layout: Series / Season (or Arc) / Series - SXXEYY - Title.mkv
    season_folder = resolve_season_folder(
        series_title=info.episode_metadata.series_title,
        season_number=season_num,
        season_title=getattr(info.episode_metadata, "season_title", ""),
    )
    is_standalone_audio = bool(is_audio_only and audio_format == "standalone")
    path_info = build_output_path(
        base_dir=base_dir,
        series_title=series_title,
        season_folder=season_folder,
        season_num=season_num,
        ep_num=ep_num,
        ep_title=ep_title,
        quality_tag=quality_tag,
        ext=ext,
        ep_subfolder=True if is_standalone_audio else None,
    )
    output_dir = path_info.output_dir
    os.makedirs(output_dir, exist_ok=True)
    filename = path_info.filename
    output_filename = path_info.output_filename

    # Legacy file detection and seamless migration into Season / Episode subfolder
    legacy_candidates = [
        os.path.join(base_dir, series_title, season_folder, filename),
        os.path.join(base_dir, series_title, f"Season {season_num:02d}", filename),
        os.path.join(base_dir, series_title, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title}{quality_tag}{ext}"),
        os.path.join(base_dir, series_title, f"{series_title} - S{season_num:02d}E{ep_num:02d} - {ep_title}{quality_tag}{ext}"),
        os.path.join(output_dir, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title}{quality_tag}{ext}"),
        os.path.join(".", series_title, f"Season {season_num:02d}", filename),
        os.path.join(".", series_title, season_folder, filename),
        os.path.join(".", series_title, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title}{quality_tag}{ext}"),
        os.path.join(".", series_title, f"{series_title} - S{season_num:02d}E{ep_num:02d} - {ep_title}{quality_tag}{ext}"),
    ]
    if path_info.original_filename != filename:
        legacy_candidates.extend([
            os.path.join(output_dir, path_info.original_filename),
            os.path.join(base_dir, series_title, season_folder, path_info.original_filename),
        ])
    for leg in legacy_candidates:
        if os.path.exists(leg) and not os.path.exists(output_filename):
            try:
                shutil.move(leg, output_filename)
                # If standalone, also migrate any loose companion subtitle files from parent directory
                if is_standalone_audio:
                    leg_dir = os.path.dirname(leg)
                    stem = path_info.stem
                    if os.path.exists(leg_dir):
                        for sub_candidate in os.listdir(leg_dir):
                            if (sub_candidate.startswith(stem) or sub_candidate.startswith(path_info.original_stem)) and (sub_candidate.endswith(".ass") or sub_candidate.endswith(".vtt")):
                                try:
                                    shutil.move(os.path.join(leg_dir, sub_candidate), os.path.join(output_dir, sub_candidate))
                                except Exception:
                                    pass
                break
            except Exception:
                output_filename = leg
                break

    # Check completed output before making playback/subtitle requests. This
    # avoids network work, and avoids hanging on an episode already downloaded.
    if os.path.exists(output_filename) and not force_download:
        sz = os.path.getsize(output_filename)
        min_valid_size = 1024 * 1024 if is_audio_only else 10 * 1024 * 1024
        if sz > min_valid_size:
            print(f"Skipping (file already exists): {output_filename} ({sz / (1024*1024):.1f} MB)")
            return output_filename
        print(f"Existing file is corrupted/partial ({sz} bytes), re-downloading...")
        try:
            os.remove(output_filename)
        except Exception:
            pass
    elif os.path.exists(output_filename) and force_download:
        print(f"Force download enabled; replacing existing file: {output_filename}")

    # Initialize shared SessionPool across all tracks for connection reuse
    shared_pool = SessionPool(
        config=concurrency_config
        or ConcurrencyConfig(
            pool_size=64,
            min_workers=8,
            max_workers=16,
            initial_workers=16,
            aimd_enabled=True,
            hedging_enabled=False,
        )
    )

    video_file: Optional[str] = None
    audio_tracks: List[MediaTrack] = []
    sub_tracks: List[MediaTrack] = []

    try:
        print("Requesting playback stream...")
        first_playback_id = versions[0].guid or base_content_id
        first_episode = get_episode(
            client,
            first_playback_id,
            debug=debug,
            playback_id=first_playback_id,
            queue=0,
        )
        # Upgrade to mobile /download endpoint: uses android/phone CDN path
        # which bypasses the ~1 MB/s token-bucket throttle on the standard /play CDN.
        # Falls back to the standard /play manifest silently if the endpoint rejects us.
        first_episode = get_episode_download(
            client,
            first_playback_id,
            play_stream=first_episode,
            debug=debug,
            client_type="android/phone",
            video_quality=video_quality,
        )
        playback_cache[first_playback_id] = first_episode
        active_streams[first_playback_id] = first_episode.token

        # Identify the master audio version (providing full dialogue subtitle catalog)
        master_version = _find_master_version(
            getattr(info.episode_metadata, "versions", []) or [],
            getattr(info.episode_metadata, "audio_locale", ""),
        )
        master_guid = getattr(master_version, "guid", "") if master_version else ""
        master_locale = (getattr(master_version, "audio_locale", "") or "ja-jp").lower() if master_version else "ja-jp"

        # Pre-process first_episode.subtitles:
        # If the primary stream is a Dub version (not the master version),
        # any native subtitle matching the dub audio locale is a Signs & Songs (forced narrative) track!
        primary_locale = (getattr(versions[0], "audio_locale", "") or "").lower()
        is_primary_dub = (first_playback_id != master_guid and primary_locale != master_locale)
        if is_primary_dub and first_episode.subtitles:
            primary_base = locale_base(primary_locale)
            for k in list(first_episode.subtitles.keys()):
                sub = first_episode.subtitles[k]
                k_clean = str(k or "").strip().lower()
                if not k_clean.endswith("-cc") and not k_clean.endswith("-signs"):
                    if locale_base(k_clean) == primary_base or k_clean.split("-")[0] == primary_base.split("-")[0]:
                        signs_key = f"{primary_base}-signs"
                        sub.is_signs = True
                        sub.language = signs_key
                        first_episode.subtitles[signs_key] = sub
                        del first_episode.subtitles[k]

        # Pre-fetch candidate streams for other requested audio versions (e.g. ja-JP + en-US)
        # so that CC tracks and dub-specific subtitles are merged before subtitle selection.
        if len(versions) > 1:
            for v in versions[1:]:
                if v.guid and v.guid not in playback_cache:
                    try:
                        v_ep = get_episode(
                            client,
                            v.guid,
                            debug=debug,
                            playback_id=v.guid,
                            queue=1,
                        )
                        playback_cache[v.guid] = v_ep
                        active_streams[v.guid] = v_ep.token
                        v_loc = (getattr(v, "audio_locale", "") or "").lower()
                        is_v_dub = (v.guid != master_guid and v_loc != master_locale)
                        v_base = locale_base(v_loc)
                        for loc_k, s_obj in v_ep.subtitles.items():
                            loc_k_clean = str(loc_k or "").strip().lower()
                            if is_v_dub and not loc_k_clean.endswith("-cc") and not loc_k_clean.endswith("-signs"):
                                if locale_base(loc_k_clean) == v_base or loc_k_clean.split("-")[0] == v_base.split("-")[0]:
                                    signs_key = f"{v_base}-signs"
                                    s_obj.is_signs = True
                                    s_obj.language = signs_key
                                    first_episode.subtitles.setdefault(signs_key, s_obj)
                                    continue
                            first_episode.subtitles.setdefault(loc_k, s_obj)
                    except Exception as exc:
                        logger.debug("Notice: Could not pre-fetch stream for %s: %s", getattr(v, "audio_locale", ""), exc)

        subtitle_map = _locale_map(first_episode.subtitles)
        primary_locale = (getattr(versions[0], "audio_locale", "") or "").lower()
        has_primary_subs = (primary_locale == "ja-jp" and len(first_episode.subtitles) > 0)

        # Check for any missing CC tracks from matching dub versions
        missing_cc_bases = set()
        if not subs_all:
            for loc in subs_langs:
                base = locale_base(loc).lower()
                cc_key = f"{base}-cc"
                if cc_key not in subtitle_map:
                    if any(locale_base(getattr(v, "audio_locale", "") or "").lower() == base for v in info.episode_metadata.versions if v.guid != first_playback_id):
                        missing_cc_bases.add(base)

        if subs_all:
            has_master = (first_playback_id == master_guid or primary_locale == master_locale)
            needs_more_subs = (not has_master) or (len(first_episode.subtitles) <= 1)
        else:
            needs_more_subs = (
                any(not _find_matching_subtitle(subtitle_map, loc) for loc in subs_langs)
                or bool(missing_cc_bases)
            )

        if needs_more_subs:
            print("Fetching subtitles from versions...")
            logger.info("Fetching subtitles from versions...")
            candidate_versions = [
                v for v in info.episode_metadata.versions
                if v.guid and v.guid != first_playback_id and v.guid not in playback_cache
            ]
            requested_bases = {locale_base(loc).lower() for loc in subs_langs} if not subs_all else set()
            def _version_priority(v):
                v_guid = getattr(v, "guid", "")
                v_loc = (getattr(v, "audio_locale", "") or "").lower()
                if v_guid == master_guid or v_loc == master_locale:
                    return 0
                v_base = locale_base(v_loc)
                if v_base in missing_cc_bases:
                    return 1
                if v_base in requested_bases:
                    return 2
                return 3

            candidate_versions.sort(key=_version_priority)
            selected_audio_guids = {v.guid for v in versions if v.guid}

            for v_idx, version in enumerate(candidate_versions):
                print(f"Checking subtitle source: {track_title(version.audio_locale)}...")
                logger.info("Checking subtitle source: %s...", track_title(version.audio_locale))
                if v_idx > 0:
                    time.sleep(0.5)
                v_ep = get_episode(
                    client,
                    version.guid,
                    debug=debug,
                    playback_id=version.guid,
                    queue=1,
                )
                if version.guid in selected_audio_guids:
                    playback_cache[version.guid] = v_ep
                    active_streams[version.guid] = v_ep.token
                else:
                    # Temporary session for subtitles only: release immediately to avoid hitting concurrent playback limit (KAT-3002)
                    if v_ep.token:
                        delete_stream(client, version.guid, v_ep.token)

                v_loc = (getattr(version, "audio_locale", "") or "").lower()
                is_v_master = (version.guid == master_guid or v_loc == master_locale)
                v_base = locale_base(v_loc)

                for locale, subtitle in v_ep.subtitles.items():
                    loc_clean = str(locale or "").strip().lower()
                    if is_v_master:
                        subtitle.is_signs = False
                        first_episode.subtitles[locale] = subtitle
                    else:
                        if not loc_clean.endswith("-cc") and not loc_clean.endswith("-signs"):
                            if locale_base(loc_clean) == v_base or loc_clean.split("-")[0] == v_base.split("-")[0]:
                                signs_key = f"{v_base}-signs"
                                subtitle.is_signs = True
                                subtitle.language = signs_key
                                first_episode.subtitles.setdefault(signs_key, subtitle)
                                continue
                        first_episode.subtitles.setdefault(locale, subtitle)

                subtitle_map = _locale_map(first_episode.subtitles)
                if not subs_all:
                    all_found = all(_find_matching_subtitle(subtitle_map, loc) for loc in subs_langs)
                    all_cc_found = all(f"{b}-cc" in subtitle_map for b in missing_cc_bases)
                    if all_found and all_cc_found:
                        break
                # Master version provides the complete master subtitle catalog
                if is_v_master and v_ep.subtitles and not missing_cc_bases:
                    break
                if not subs_all:
                    if v_idx >= 3 and v_base not in requested_bases and first_episode.subtitles:
                        break
                elif v_idx >= 2 and first_episode.subtitles:
                    break

            if not first_episode.subtitles:
                print("Warning: Failed to fetch subtitles!")
                logger.warning("Failed to fetch subtitles from candidate versions!")

        subtitle_map = _locale_map(first_episode.subtitles)
        if subs_all:
            subs_langs = _unique_locales(list(first_episode.subtitles.keys()))
        else:
            subs_langs = _unique_locales(subs_langs)
            # Auto-include Signs & Songs variant when base locale is requested and available
            extra_signs = [
                f"{locale_base(loc)}-signs"
                for loc in subs_langs
                if not loc.endswith("-cc") and not loc.endswith("-signs") and f"{locale_base(loc)}-signs".lower() in subtitle_map
            ]
            # Auto-include CC variant when base locale is requested and available
            # e.g. requesting 'en-US' also pulls 'en-US-cc' if present
            extra_cc = [
                f"{loc}-cc"
                for loc in subs_langs
                if not loc.endswith("-cc") and not loc.endswith("-signs") and f"{loc}-cc".lower() in subtitle_map
            ]
            if extra_signs or extra_cc:
                subs_langs = _unique_locales(subs_langs + extra_signs + extra_cc)

        available_subtitles = list(subtitle_map)
        missing_subtitles = [
            locale for locale in subs_langs
            if not _find_matching_subtitle(subtitle_map, locale)
        ]
        print(
            "Tracks selected: "
            f"audio=[{', '.join(track_title(version.audio_locale) for version in versions) or 'none'}], "
            f"subtitles=[{', '.join(track_title(locale) for locale in subs_langs) or 'none'}]"
        )
        logger.info(
            "Tracks selected: audio=[%s], subtitles=[%s]",
            ", ".join(track_title(version.audio_locale) for version in versions) or "none",
            ", ".join(track_title(locale) for locale in subs_langs) or "none",
        )
        if missing_audio:
            print(f"Warning: Audio tracks unavailable: {', '.join(missing_audio)}")
            logger.warning("Audio tracks unavailable: %s", ", ".join(missing_audio))
        if missing_subtitles:
            print(f"Warning: Subtitle tracks unavailable: {', '.join(missing_subtitles)}")
            logger.warning("Subtitle tracks unavailable: %s", ", ".join(missing_subtitles))

        sub_tracks: List[MediaTrack] = []
        for loc in subs_langs:
            subtitle = _find_matching_subtitle(subtitle_map, loc)
            is_cc = getattr(subtitle, "is_cc", False) or loc.lower().endswith("-cc")
            is_signs = getattr(subtitle, "is_signs", False) or loc.lower().endswith("-signs")
            raw_lang = getattr(subtitle, "language", None) or loc
            if is_cc:
                actual_locale = f"{locale_base(raw_lang)}-cc"
            elif is_signs:
                actual_locale = f"{locale_base(raw_lang)}-signs"
            else:
                actual_locale = raw_lang
            sub_file = None
            if subtitle and subtitle.url:
                print(f"Downloading subtitles for {track_title(actual_locale)}...")
                logger.info("Downloading subtitles for %s...", track_title(actual_locale))
                try:
                    sub_file = download_subs(
                        subtitle.url,
                        pool=shared_pool,
                        client=client,
                        pause_event=pause_event,
                        cancel_event=cancel_event,
                        target_dir=output_dir,
                    )
                except Exception as exc:
                    print(
                        f"Warning: Primary subtitle download failed for {track_title(actual_locale)} ({exc}). "
                        "Checking fallback sources..."
                    )
                    logger.warning(
                        "Primary subtitle download failed for %s (%s). Checking fallback sources...",
                        track_title(actual_locale),
                        exc,
                    )
                    sub_file = _try_fallback_subtitles(
                        client, info, actual_locale, pool=shared_pool, exclude_id=first_playback_id, target_dir=output_dir
                    )
            elif not subtitle or not subtitle.url:
                sub_file = _try_fallback_subtitles(
                    client, info, actual_locale, pool=shared_pool, exclude_id=first_playback_id, target_dir=output_dir
                )

            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Download cancelled by user")

            if sub_file:
                sub_tracks.append(
                    MediaTrack(
                        file=sub_file,
                        locale=actual_locale,
                        is_default=False,
                        is_cc=is_cc,
                        is_signs=is_signs,
                    )
                )
            else:
                print(f"Warning: Subtitle track unavailable for {track_title(actual_locale)}. Continuing download without it.")
                logger.warning("Subtitle track unavailable for %s. Continuing download without it.", track_title(actual_locale))

        # Ensure default subtitle disposition: dialogue track takes precedence over signs/CC
        has_dialogue_sub = any(
            not t.is_cc and not getattr(t, "is_signs", False) and not t.locale.endswith("-signs")
            for t in sub_tracks
        )
        first_assigned = False
        for t in sub_tracks:
            t_is_signs = getattr(t, "is_signs", False) or t.locale.endswith("-signs")
            if has_dialogue_sub:
                if not t.is_cc and not t_is_signs and not first_assigned:
                    t.is_default = True
                    first_assigned = True
                else:
                    t.is_default = False
            else:
                if not first_assigned:
                    t.is_default = True
                    first_assigned = True
                else:
                    t.is_default = False

        if sub_tracks:
            sub_summary = ", ".join(
                f"{track_title(track.locale)}"
                + (" (default)" if track.is_default else "")
                for track in sub_tracks
            )
            print(f"Downloaded subtitles: {sub_summary}")
            logger.info("Downloaded subtitles: %s", sub_summary)
        elif subs_langs:
            print("Downloaded subtitles: none")
            logger.warning("Downloaded subtitles: none (requested: %s)", ", ".join(subs_langs))

        video_file: Optional[str] = None
        audio_tracks: List[MediaTrack] = []
        video_download_args = None

        # Prepare track metadata
        audio_descriptors = []
        for i, version in enumerate(versions):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Download cancelled by user")
            content_id = version.guid or base_content_id
            stream_queue = 1 if i > 0 else 0
            ep = playback_cache.get(content_id)
            if ep is None:
                ep = get_episode(
                    client,
                    content_id,
                    debug=debug,
                    playback_id=content_id,
                    queue=stream_queue,
                )
                ep = get_episode_download(
                    client,
                    content_id,
                    play_stream=ep,
                    debug=debug,
                    client_type="android/phone",
                    video_quality=video_quality,
                )
                playback_cache[content_id] = ep
                active_streams[content_id] = ep.token
            elif i > 0:
                # Upgrading cached dub track from subtitle discovery if not yet upgraded
                ep = get_episode_download(
                    client,
                    content_id,
                    play_stream=ep,
                    debug=debug,
                    client_type="android/phone",
                    video_quality=video_quality,
                )
                playback_cache[content_id] = ep

            prepared = _prepare_media_track(
                client, ep, content_id, audio_quality, video_quality, debug, server_index=server_index, bitrate_mode=bitrate_mode
            )

            if i == 0 and not is_audio_only:
                video_download_args = (
                    prepared["video_base_url"],
                    prepared["video_rep_id"],
                    prepared["video_set"],
                    prepared["video_keys"],
                    prepared["period_duration_seconds"],
                    content_id,
                )

            print(f"Downloading {track_title(version.audio_locale)} audio...")
            track_type_name = "audio-only" if is_audio_only else "audio"
            try:
                audio_file = download_parts(
                    prepared["audio_base_url"],
                    prepared["audio_rep_id"],
                    prepared["audio_set"],
                    prepared["audio_keys"],
                    ep_title=info.title,
                    progress_cb=progress_cb,
                    pool=shared_pool,
                    track_type=track_type_name,
                    period_duration_seconds=prepared["period_duration_seconds"],
                    pause_event=pause_event,
                    cancel_event=cancel_event,
                    partial_dir=partial_dir,
                    track_id=f"audio_{version.audio_locale}",
                    resume=resume,
                )
            except Exception as exc:
                if not _stream_expired_error(exc):
                    raise
                print(
                    f"\nPlayback stream expired for {track_title(version.audio_locale)}; "
                    "refreshing MPD and retrying track...",
                    flush=True,
                )
                refreshed_ep = get_episode(
                    client,
                    content_id,
                    debug=debug,
                    playback_id=version.guid or content_id,
                    queue=stream_queue,
                )
                refreshed_ep = get_episode_download(
                    client,
                    content_id,
                    play_stream=refreshed_ep,
                    debug=debug,
                    client_type="android/phone",
                    video_quality=video_quality,
                )
                previous_token = active_streams.get(content_id)
                if previous_token and previous_token != refreshed_ep.token:
                    delete_stream(client, content_id, previous_token)
                ep = refreshed_ep
                playback_cache[content_id] = ep
                active_streams[content_id] = ep.token
                prepared = _prepare_media_track(
                    client, ep, content_id, audio_quality, video_quality, debug, server_index=server_index, bitrate_mode=bitrate_mode
                )
                audio_file = download_parts(
                    prepared["audio_base_url"],
                    prepared["audio_rep_id"],
                    prepared["audio_set"],
                    prepared["audio_keys"],
                    ep_title=info.title,
                    progress_cb=progress_cb,
                    pool=shared_pool,
                    track_type=track_type_name,
                    period_duration_seconds=prepared["period_duration_seconds"],
                    pause_event=pause_event,
                    cancel_event=cancel_event,
                    partial_dir=partial_dir,
                    track_id=f"audio_{version.audio_locale}",
                    resume=resume,
                )
            bitrate_val = None
            if audio_quality:
                try:
                    num_str = "".join(c for c in str(audio_quality) if c.isdigit())
                    if num_str:
                        bitrate_val = int(num_str) * 1000
                except (ValueError, TypeError):
                    pass

            audio_tracks.append(
                MediaTrack(
                    file=audio_file,
                    locale=version.audio_locale,
                    is_default=len(audio_tracks) == 0,
                    bitrate=bitrate_val,
                )
            )
            # Secondary audio track download is complete; release its stream immediately
            # so we do not hold multiple active playback sessions concurrently on Crunchyroll.
            if i > 0:
                token_to_del = active_streams.pop(content_id, None)
                if token_to_del:
                    delete_stream(client, content_id, token_to_del)

            print(
                f"Downloaded audio: {track_title(version.audio_locale)}"
                + (" (default)" if audio_tracks[-1].is_default else "")
            )

        # Download video only after every requested audio track has completed.
        # All playback sessions remain active until the final cleanup block,
        # because manifests and licenses for later tracks may still depend on
        # their respective tokens.
        if video_download_args is not None and not is_audio_only:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Download cancelled by user")
            (
                video_base_url,
                video_rep_id,
                video_set,
                video_keys,
                period_duration_seconds,
                video_content_id,
            ) = video_download_args
            print("Downloading video...")
            try:
                video_file = download_parts(
                    video_base_url,
                    video_rep_id,
                    video_set,
                    video_keys,
                    ep_title=info.title,
                    progress_cb=progress_cb,
                    pool=shared_pool,
                    track_type="video",
                    period_duration_seconds=period_duration_seconds,
                    pause_event=pause_event,
                    cancel_event=cancel_event,
                    partial_dir=partial_dir,
                    track_id=f"video_{video_quality}",
                    resume=resume,
                )
            except Exception as exc:
                if not _stream_expired_error(exc):
                    raise
                print(
                    "\nPlayback stream expired for video; refreshing MPD and retrying track...",
                    flush=True,
                )
                refreshed_ep = get_episode(
                    client,
                    video_content_id,
                    debug=debug,
                    playback_id=video_content_id,
                )
                refreshed_ep = get_episode_download(
                    client,
                    video_content_id,
                    play_stream=refreshed_ep,
                    debug=debug,
                    client_type="android/phone",
                    video_quality=video_quality,
                )
                previous_token = active_streams.get(video_content_id)
                if previous_token and previous_token != refreshed_ep.token:
                    delete_stream(client, video_content_id, previous_token)
                playback_cache[video_content_id] = refreshed_ep
                active_streams[video_content_id] = refreshed_ep.token
                prepared = _prepare_media_track(
                    client,
                    refreshed_ep,
                    video_content_id,
                    audio_quality,
                    video_quality,
                    debug,
                    server_index=server_index,
                    bitrate_mode=bitrate_mode,
                )
                video_file = download_parts(
                    prepared["video_base_url"],
                    prepared["video_rep_id"],
                    prepared["video_set"],
                    prepared["video_keys"],
                    ep_title=info.title,
                    progress_cb=progress_cb,
                    pool=shared_pool,
                    track_type="video",
                    period_duration_seconds=prepared["period_duration_seconds"],
                    pause_event=pause_event,
                    cancel_event=cancel_event,
                    partial_dir=partial_dir,
                    track_id=f"video_{video_quality}",
                    resume=resume,
                )

        if not video_file and not is_audio_only:
            raise RuntimeError("No video file downloaded!")
        if is_audio_only and not audio_tracks:
            raise RuntimeError("No audio file downloaded!")

        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Download cancelled by user")

        _invoke_progress_cb(
            progress_cb,
            info.title,
            1,
            1,
            "",
            0.0,
            "muxing",
        )

        chapters = []
        try:
            dur = prepared.get("period_duration_seconds")
            chapters = get_episode_chapters(base_content_id, duration_seconds=dur, client=client)
            if chapters:
                print(f"[chapters] Embedded {len(chapters)} chapter markers ({', '.join(c['name'] for c in chapters)})")
        except Exception as exc:
            logger.debug("Could not fetch chapter markers: %s", exc)

        # For standalone audio format (.m4a + .ass), export companion subtitle files regardless of video mode
        if audio_format == "standalone":
            for sub in sub_tracks:
                if sub.file and os.path.exists(sub.file):
                    sub_ext = os.path.splitext(sub.file)[1] or ".ass"
                    sub_dest = os.path.join(output_dir, f"{path_info.stem}.{sub.locale}{sub_ext}")
                    try:
                        shutil.copy2(sub.file, sub_dest)
                        print(f"Exported standalone subtitle: {sub_dest}")
                        logger.info("Exported standalone subtitle: %s", sub_dest)
                    except Exception as err:
                        logger.warning("Failed to export standalone subtitle %s: %s", sub_dest, err)

        temp_output_filename = output_filename + ".tmp" + ext
        merge_everything(
            video_file=video_file,
            audio_tracks=audio_tracks,
            sub_tracks=sub_tracks,
            output_file=temp_output_filename,
            info=info,
            video_quality=video_quality if not is_audio_only else None,
            duration_seconds=prepared.get("period_duration_seconds"),
            chapters=chapters,
        )

        atomic_finalize(temp_output_filename, output_filename)
        if partial_dir:
            purge_partial(partial_dir)
        print(
            "\nTracks in output: "
            f"audio=[{', '.join(track_title(track.locale) + (' (default)' if track.is_default else '') for track in audio_tracks)}], "
            f"subtitles=[{', '.join(track_title(track.locale) + (' (default)' if track.is_default else '') for track in sub_tracks) or 'none'}]"
        )
        print(f"Download finished! Output file: {output_filename}\n")
        return output_filename

    finally:
        shared_pool.close()
        print("Cleaning up...")
        for content_id, token in active_streams.items():
            if content_id and token:
                delete_stream(client, content_id, token)
        if video_file and os.path.exists(video_file):
            try:
                os.remove(video_file)
            except OSError:
                pass
        for track in audio_tracks:
            if hasattr(track, "file") and track.file and os.path.exists(track.file):
                try:
                    os.remove(track.file)
                except OSError:
                    pass
        for track in sub_tracks:
            if hasattr(track, "file") and track.file and os.path.exists(track.file):
                try:
                    os.remove(track.file)
                except OSError:
                    pass


def download_season(
    client: CrunchyrollHttpClient,
    video_quality: str,
    audio_quality: str,
    audio_langs: List[str],
    subs_langs: List[str],
    episodes: List[SeasonEpisode],
    debug: bool = False,
    progress_cb: Optional[Callable] = None,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    force_download: bool = False,
    server_index: int = 0,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    download_dir: Optional[str] = None,
    resume: bool = True,
    bitrate_mode: Optional[str] = None,
) -> None:
    """download an entire season"""
    print(f"Found {len(episodes)} episodes in this season!\n")
    for i, ep in enumerate(episodes):
        if cancel_event and cancel_event.is_set():
            print("Season download cancelled by user.")
            break
        if pause_event and not pause_event.is_set():
            print("Queue paused. Waiting for resume...")
            while not pause_event.is_set():
                if cancel_event and cancel_event.is_set():
                    break
                pause_event.wait(timeout=0.5)
            if cancel_event and cancel_event.is_set():
                break

        if i > 0:
            time.sleep(random.uniform(1.5, 3.0))
        print(f"=== [{i+1}/{len(episodes)}] {ep.title} ===")
        episode_versions = ep.versions
        needed_locales = {loc.strip().lower() for loc in audio_langs if loc.strip()}
        existing_locales = {v.audio_locale.strip().lower() for v in episode_versions if getattr(v, "audio_locale", None)}
        if ep.id and (_is_all_tracks(audio_langs) or not needed_locales.issubset(existing_locales)):
            try:
                episode_info = get_episode_info(client, ep.id)
                if episode_info.episode_metadata.versions:
                    episode_versions = episode_info.episode_metadata.versions
            except Exception as exc:
                print(f"Warning: Failed to discover all audio versions: {exc}")

        info = EpisodeInfo(
            episode_metadata=EpisodeMetadata(
                series_title=ep.series_title,
                season_number=ep.season_number,
                episode_number=ep.episode_number,
                audio_locale=ep.audio_locale,
                versions=episode_versions,
                availability_starts=ep.availability_starts,
                season_title=getattr(ep, "season_title", ""),
            ),
            title=ep.title,
        )
        try:
            download_episode(
                client,
                ep.id,
                info,
                audio_langs,
                subs_langs,
                video_quality,
                audio_quality,
                debug=debug,
                progress_cb=progress_cb,
                concurrency_config=concurrency_config,
                force_download=force_download,
                server_index=server_index,
                pause_event=pause_event,
                cancel_event=cancel_event,
                download_dir=download_dir,
                resume=resume,
                bitrate_mode=bitrate_mode,
            )
        except AudioUnavailableError as exc:
            print(f"Skipping episode: {exc}")
            continue
        print()


def download_series(
    client: CrunchyrollHttpClient,
    series_id: str,
    audio_langs: List[str],
    subs_langs: List[str],
    video_quality: str,
    audio_quality: str,
    season_filter: Optional[int] = None,
    progress_cb: Optional[Callable] = None,
    debug: bool = False,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    force_download: bool = False,
    server_index: int = 0,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    download_dir: Optional[str] = None,
    resume: bool = True,
    bitrate_mode: Optional[str] = None,
) -> None:
    """grab everything for a series"""
    # Catalog endpoints require concrete locales. Sending ``all`` here makes
    # Crunchyroll return only its preferred/default version, which prevents
    # the later playback requests from discovering every dub.
    primary_audio = (
        audio_langs[0]
        if audio_langs and not _is_all_tracks(audio_langs)
        else "ja-JP"
    )
    primary_subs = (
        subs_langs[0]
        if subs_langs and not _is_all_tracks(subs_langs)
        else "en-US"
    )

    series_data = get_series(client, series_id, primary_audio, primary_subs)
    episodes = series_data.get("episodes", [])

    if season_filter is not None:
        episodes = [ep for ep in episodes if ep.season_number == season_filter]
        if not episodes:
            print(f"No episodes found for season {season_filter}.")
            return

    print(
        f"Downloading series '{series_data.get('title', series_id)}' "
        f"({len(episodes)} episodes across {len(series_data.get('seasons', []))} seasons)\n"
    )

    for i, ep in enumerate(episodes):
        if cancel_event and cancel_event.is_set():
            print("Series download cancelled by user.")
            break
        if pause_event and not pause_event.is_set():
            print("Queue paused. Waiting for resume...")
            while not pause_event.is_set():
                if cancel_event and cancel_event.is_set():
                    break
                pause_event.wait(timeout=0.5)
            if cancel_event and cancel_event.is_set():
                break

        if i > 0:
            time.sleep(random.uniform(1.5, 3.0))
        print(f"=== [{i+1}/{len(episodes)}] {ep.series_title} S{ep.season_number:02d}E{ep.episode_number:02d} - {ep.title} ===")
        episode_versions = ep.versions
        needed_locales = {loc.strip().lower() for loc in audio_langs if loc.strip()}
        existing_locales = {v.audio_locale.strip().lower() for v in episode_versions if getattr(v, "audio_locale", None)}
        if ep.id and (_is_all_tracks(audio_langs) or not needed_locales.issubset(existing_locales)):
            # The season endpoint may expose only the preferred audio version.
            # The episode object contains the complete dub-version list.
            try:
                episode_info = get_episode_info(client, ep.id)
                if episode_info.episode_metadata.versions:
                    episode_versions = episode_info.episode_metadata.versions
            except Exception as exc:
                print(f"Warning: Failed to discover all audio versions: {exc}")

        info = EpisodeInfo(
            episode_metadata=EpisodeMetadata(
                series_title=ep.series_title,
                season_number=ep.season_number,
                episode_number=ep.episode_number,
                audio_locale=ep.audio_locale,
                versions=episode_versions,
                availability_starts=ep.availability_starts,
                season_title=getattr(ep, "season_title", ""),
            ),
            title=ep.title,
        )

        download_episode(
            client,
            ep.id,
            info,
            audio_langs,
            subs_langs,
            video_quality,
            audio_quality,
            debug=debug,
            progress_cb=progress_cb,
            concurrency_config=concurrency_config,
            force_download=force_download,
            server_index=server_index,
            pause_event=pause_event,
            cancel_event=cancel_event,
            download_dir=download_dir,
            resume=resume,
            bitrate_mode=bitrate_mode,
        )

def _get_keys_for_stream(
    client: CrunchyrollHttpClient,
    ep: PlaybackStream,
    content_id: str,
    debug: bool,
) -> Dict[bytes, bytes]:
    """Fetch MPD and extract Widevine keys for a playback stream."""
    manifest = parse_manifest(client, ep.manifest_url, debug=debug)
    pssh = get_pssh(manifest)
    if not pssh:
        raise RuntimeError("PSSH not found in MPD manifest")
    return get_license(client, pssh, content_id, ep.token)


def _cleanup_temp_dir(d: str) -> None:
    """Remove a temporary directory, ignoring errors."""
    try:
        shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Public API: episode / season / series
# ---------------------------------------------------------------------------


def _download_episode_n_m3u8dl_re(
    client: CrunchyrollHttpClient,
    base_content_id: str,
    info: EpisodeInfo,
    audio_langs: List[str],
    subs_langs: List[str],
    video_quality: str,
    audio_quality: str,
    debug: bool = False,
    progress_cb: Optional[Callable] = None,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    force_download: bool = False,
    server_index: int = 0,
    pause_event: Optional[threading.Event] = None,
    cancel_event: Optional[threading.Event] = None,
    download_dir: Optional[str] = None,
    audio_fallback: bool = True,
) -> str:
    """Download an episode using N_m3u8DL-RE and mux to MKV with FFmpeg.

    Flow:
      1. Resolve audio dub versions and output path (unchanged logic)
      2. Fetch playback stream tokens + MPD URLs via existing API
      3. Obtain Widevine keys from the license endpoint
      4. Call N_m3u8DL-RE once for the primary (video + all audio) stream
      5. For additional dub-only streams: call N_m3u8DL-RE audio-only
      6. Download subtitles via HTTP
      7. FFmpeg-mux into .mkv
    """
    # ------------------------------------------------------------------
    # 1. Resolve audio language list
    # ------------------------------------------------------------------
    audio_all = _is_all_tracks(audio_langs)
    subs_all = _is_all_tracks(subs_langs)

    if audio_all:
        audio_langs = _unique_locales(
            [v.audio_locale for v in info.episode_metadata.versions if v.audio_locale]
        )
        if not audio_langs:
            audio_langs = [info.episode_metadata.audio_locale or "ja-JP"]
        print(f"Available audio tracks: {', '.join(audio_langs)}")
    else:
        audio_langs = _unique_locales(audio_langs)

    versions_by_locale = {
        v.audio_locale.strip().lower(): v
        for v in info.episode_metadata.versions
        if v.audio_locale.strip()
    }
    versions: List[DubVersion] = []
    for loc in audio_langs:
        version = versions_by_locale.get(loc.lower())
        if version:
            versions.append(version)

    missing_audio = [
        locale for locale in audio_langs
        if locale.lower() not in {v.audio_locale.lower() for v in versions}
    ]

    if not versions:
        if not audio_fallback and missing_audio and not audio_all:
            missing_list = ", ".join(missing_audio)
            msg = f"Requested audio [{missing_list}] is unavailable for '{info.title}' and audio fallback is disabled."
            print(f"Skipping episode: {msg}")
            logger.info("Skipping episode: %s", msg)
            raise AudioUnavailableError(msg)
        if info.episode_metadata.versions:
            versions.append(info.episode_metadata.versions[0])
        else:
            versions.append(
                DubVersion(
                    guid="",
                    media_guid="",
                    season_guid="",
                    audio_locale=info.episode_metadata.audio_locale or "ja-JP",
                    locale="",
                )
            )

    # ------------------------------------------------------------------
    # 2. Compute output file path (Plex & Jellyfin compliant)
    # ------------------------------------------------------------------
    series_title = sanitize_filename(info.episode_metadata.series_title or "Unknown")
    ep_title = sanitize_filename(info.title or "Unknown")
    season_num = info.episode_metadata.season_number
    ep_num = info.episode_metadata.episode_number

    if not download_dir:
        from .auth import load_config
        download_dir = load_config().get("download_dir", DEFAULT_DOWNLOAD_DIR)
    if not download_dir or not download_dir.strip():
        download_dir = DEFAULT_DOWNLOAD_DIR
    base_dir = os.path.abspath(os.path.expanduser(download_dir.strip()))

    season_folder = resolve_season_folder(
        series_title=info.episode_metadata.series_title,
        season_number=season_num,
        season_title=getattr(info.episode_metadata, "season_title", ""),
    )
    path_info = build_output_path(
        base_dir=base_dir,
        series_title=series_title,
        season_folder=season_folder,
        season_num=season_num,
        ep_num=ep_num,
        ep_title=ep_title,
        quality_tag=f" [{video_quality}]",
        ext=".mkv",
    )
    output_dir = path_info.output_dir
    os.makedirs(output_dir, exist_ok=True)
    filename = path_info.filename
    output_filename = path_info.output_filename

    # Legacy file detection and seamless migration into Season subfolder
    legacy_candidates = [
        os.path.join(base_dir, series_title, f"Season {season_num:02d}", filename),
        os.path.join(base_dir, series_title, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title} [{video_quality}].mkv"),
        os.path.join(base_dir, series_title, f"{series_title} - S{season_num:02d}E{ep_num:02d} - {ep_title} [{video_quality}].mkv"),
        os.path.join(output_dir, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title} [{video_quality}].mkv"),
        os.path.join(".", series_title, f"Season {season_num:02d}", filename),
        os.path.join(".", series_title, season_folder, filename),
        os.path.join(".", series_title, f"{series_title} S{season_num:02d}E{ep_num:02d} - {ep_title} [{video_quality}].mkv"),
        os.path.join(".", series_title, f"{series_title} - S{season_num:02d}E{ep_num:02d} - {ep_title} [{video_quality}].mkv"),
    ]
    if path_info.original_filename != filename:
        legacy_candidates.extend([
            os.path.join(output_dir, path_info.original_filename),
            os.path.join(base_dir, series_title, season_folder, path_info.original_filename),
        ])
    for leg in legacy_candidates:
        if os.path.exists(leg) and not os.path.exists(output_filename):
            try:
                shutil.move(leg, output_filename)
                break
            except Exception:
                output_filename = leg
                break

    if not force_download and os.path.exists(output_filename):
        print(f"Skipping (already downloaded): {output_filename}")
        return output_filename

    # ------------------------------------------------------------------
    # 3. Fetch playback streams and Widevine keys
    # ------------------------------------------------------------------
    active_streams: Dict[str, str] = {}
    playback_cache: Dict[str, PlaybackStream] = {}
    shared_pool = SessionPool(
        config=concurrency_config or ConcurrencyConfig(
            min_workers=4,
            max_workers=10,
            initial_workers=8,
        )
    )

    temp_dirs: List[str] = []
    sub_tracks: List[MediaTrack] = []

    try:
        first_playback_id = versions[0].guid or base_content_id

        # Primary stream fetch
        first_episode = get_episode(
            client,
            first_playback_id,
            debug=debug,
            playback_id=first_playback_id,
            queue=0,
        )
        first_episode = get_episode_download(
            client,
            first_playback_id,
            play_stream=first_episode,
            debug=debug,
            client_type="android/phone",
        )
        playback_cache[first_playback_id] = first_episode
        active_streams[first_playback_id] = first_episode.token

        # ------------------------------------------------------------------
        # 4. Subtitle discovery
        # ------------------------------------------------------------------
        # Identify the master audio version (providing full dialogue subtitle catalog)
        master_version = _find_master_version(
            getattr(info.episode_metadata, "versions", []) or [],
            getattr(info.episode_metadata, "audio_locale", ""),
        )
        master_guid = getattr(master_version, "guid", "") if master_version else ""
        master_locale = (getattr(master_version, "audio_locale", "") or "ja-jp").lower() if master_version else "ja-jp"

        # Pre-process first_episode.subtitles:
        # If the primary stream is a Dub version (not the master version),
        # any native subtitle matching the dub audio locale is a Signs & Songs (forced narrative) track!
        primary_locale = (getattr(versions[0], "audio_locale", "") or "").lower()
        is_primary_dub = (first_playback_id != master_guid and primary_locale != master_locale)
        if is_primary_dub and first_episode.subtitles:
            primary_base = locale_base(primary_locale)
            for k in list(first_episode.subtitles.keys()):
                sub = first_episode.subtitles[k]
                k_clean = str(k or "").strip().lower()
                if not k_clean.endswith("-cc") and not k_clean.endswith("-signs"):
                    if locale_base(k_clean) == primary_base or k_clean.split("-")[0] == primary_base.split("-")[0]:
                        signs_key = f"{primary_base}-signs"
                        sub.is_signs = True
                        sub.language = signs_key
                        first_episode.subtitles[signs_key] = sub
                        del first_episode.subtitles[k]

        # Pre-fetch candidate streams for other requested audio versions (e.g. ja-JP + en-US)
        # so that CC tracks and dub-specific subtitles are merged before subtitle selection.
        if len(versions) > 1:
            for v in versions[1:]:
                if v.guid and v.guid not in playback_cache:
                    try:
                        v_ep = get_episode(
                            client,
                            v.guid,
                            debug=debug,
                            playback_id=v.guid,
                            queue=1,
                        )
                        playback_cache[v.guid] = v_ep
                        active_streams[v.guid] = v_ep.token
                        v_loc = (getattr(v, "audio_locale", "") or "").lower()
                        is_v_dub = (v.guid != master_guid and v_loc != master_locale)
                        v_base = locale_base(v_loc)
                        for loc_k, s_obj in v_ep.subtitles.items():
                            loc_k_clean = str(loc_k or "").strip().lower()
                            if is_v_dub and not loc_k_clean.endswith("-cc") and not loc_k_clean.endswith("-signs"):
                                if locale_base(loc_k_clean) == v_base or loc_k_clean.split("-")[0] == v_base.split("-")[0]:
                                    signs_key = f"{v_base}-signs"
                                    s_obj.is_signs = True
                                    s_obj.language = signs_key
                                    first_episode.subtitles.setdefault(signs_key, s_obj)
                                    continue
                            first_episode.subtitles.setdefault(loc_k, s_obj)
                    except Exception as exc:
                        logger.debug("Notice: Could not pre-fetch stream for %s: %s", getattr(v, "audio_locale", ""), exc)

        subtitle_map = _locale_map(first_episode.subtitles)
        primary_locale = (getattr(versions[0], "audio_locale", "") or "").lower()
        has_primary_subs = primary_locale == "ja-jp" and len(first_episode.subtitles) > 0

        # Check for any missing CC tracks from matching dub versions
        missing_cc_bases = set()
        if not subs_all:
            for loc in subs_langs:
                base = locale_base(loc).lower()
                cc_key = f"{base}-cc"
                if cc_key not in subtitle_map:
                    if any(locale_base(getattr(v, "audio_locale", "") or "").lower() == base for v in info.episode_metadata.versions if v.guid != first_playback_id):
                        missing_cc_bases.add(base)

        if subs_all:
            has_master = (first_playback_id == master_guid or primary_locale == master_locale)
            needs_more_subs = (not has_master) or (len(first_episode.subtitles) <= 1)
        else:
            needs_more_subs = (
                any(not _find_matching_subtitle(subtitle_map, loc) for loc in subs_langs)
                or bool(missing_cc_bases)
            )

        if needs_more_subs:
            print("Fetching subtitles from versions...")
            logger.info("Fetching subtitles from versions...")
            candidate_versions = [
                v for v in info.episode_metadata.versions
                if v.guid and v.guid != first_playback_id and v.guid not in playback_cache
            ]
            requested_bases = {locale_base(loc).lower() for loc in subs_langs} if not subs_all else set()
            def _version_priority(v):
                v_guid = getattr(v, "guid", "")
                v_loc = (getattr(v, "audio_locale", "") or "").lower()
                if v_guid == master_guid or v_loc == master_locale:
                    return 0
                v_base = locale_base(v_loc)
                if v_base in missing_cc_bases:
                    return 1
                if v_base in requested_bases:
                    return 2
                return 3

            candidate_versions.sort(key=_version_priority)
            selected_audio_guids = {v.guid for v in versions if v.guid}

            for v_idx, version in enumerate(candidate_versions):
                print(f"Checking subtitle source: {track_title(version.audio_locale)}...")
                logger.info("Checking subtitle source: %s...", track_title(version.audio_locale))
                if v_idx > 0:
                    time.sleep(0.5)
                v_ep = get_episode(
                    client,
                    version.guid,
                    debug=debug,
                    playback_id=version.guid,
                    queue=1,
                )
                if version.guid in selected_audio_guids:
                    playback_cache[version.guid] = v_ep
                    active_streams[version.guid] = v_ep.token
                else:
                    if v_ep.token:
                        delete_stream(client, version.guid, v_ep.token)

                v_loc = (getattr(version, "audio_locale", "") or "").lower()
                is_v_master = (version.guid == master_guid or v_loc == master_locale)
                v_base = locale_base(v_loc)

                for locale, subtitle in v_ep.subtitles.items():
                    loc_clean = str(locale or "").strip().lower()
                    if is_v_master:
                        subtitle.is_signs = False
                        first_episode.subtitles[locale] = subtitle
                    else:
                        if not loc_clean.endswith("-cc") and not loc_clean.endswith("-signs"):
                            if locale_base(loc_clean) == v_base or loc_clean.split("-")[0] == v_base.split("-")[0]:
                                signs_key = f"{v_base}-signs"
                                subtitle.is_signs = True
                                subtitle.language = signs_key
                                first_episode.subtitles.setdefault(signs_key, subtitle)
                                continue
                        first_episode.subtitles.setdefault(locale, subtitle)

                subtitle_map = _locale_map(first_episode.subtitles)
                if not subs_all:
                    all_found = all(_find_matching_subtitle(subtitle_map, loc) for loc in subs_langs)
                    all_cc_found = all(f"{b}-cc" in subtitle_map for b in missing_cc_bases)
                    if all_found and all_cc_found:
                        break
                if is_v_master and v_ep.subtitles and not missing_cc_bases:
                    break
                if not subs_all:
                    if v_idx >= 3 and v_base not in requested_bases and first_episode.subtitles:
                        break
                elif v_idx >= 2 and first_episode.subtitles:
                    break

            if not first_episode.subtitles:
                print("Warning: Failed to fetch subtitles!")
                logger.warning("Failed to fetch subtitles from candidate versions!")

        subtitle_map = _locale_map(first_episode.subtitles)
        if subs_all:
            subs_langs = _unique_locales(list(first_episode.subtitles.keys()))
        else:
            subs_langs = _unique_locales(subs_langs)
            extra_signs = [
                f"{locale_base(loc)}-signs"
                for loc in subs_langs
                if not loc.endswith("-cc") and not loc.endswith("-signs") and f"{locale_base(loc)}-signs".lower() in subtitle_map
            ]
            extra_cc = [
                f"{loc}-cc"
                for loc in subs_langs
                if not loc.endswith("-cc") and not loc.endswith("-signs") and f"{loc}-cc".lower() in subtitle_map
            ]
            if extra_signs or extra_cc:
                subs_langs = _unique_locales(subs_langs + extra_signs + extra_cc)

        available_subtitles = list(subtitle_map)
        missing_subtitles = [
            locale for locale in subs_langs
            if not _find_matching_subtitle(subtitle_map, locale)
        ]
        print(
            "Tracks selected: "
            f"audio=[{', '.join(track_title(v.audio_locale) for v in versions) or 'none'}], "
            f"subtitles=[{', '.join(track_title(loc) for loc in subs_langs) or 'none'}]"
        )
        logger.info(
            "Tracks selected: audio=[%s], subtitles=[%s]",
            ", ".join(track_title(v.audio_locale) for v in versions) or "none",
            ", ".join(track_title(loc) for loc in subs_langs) or "none",
        )
        if missing_audio:
            print(f"Warning: Audio tracks unavailable: {', '.join(missing_audio)}")
            logger.warning("Audio tracks unavailable: %s", ", ".join(missing_audio))
        if missing_subtitles:
            print(f"Warning: Subtitle tracks unavailable: {', '.join(missing_subtitles)}")
            logger.warning("Subtitle tracks unavailable: %s", ", ".join(missing_subtitles))

        # ------------------------------------------------------------------
        # 5. Download subtitles
        # ------------------------------------------------------------------
        sub_tracks: List[MediaTrack] = []
        for loc in subs_langs:
            subtitle = _find_matching_subtitle(subtitle_map, loc)
            is_cc = getattr(subtitle, "is_cc", False) or loc.lower().endswith("-cc")
            is_signs = getattr(subtitle, "is_signs", False) or loc.lower().endswith("-signs")
            raw_lang = getattr(subtitle, "language", None) or loc
            if is_cc:
                actual_locale = f"{locale_base(raw_lang)}-cc"
            elif is_signs:
                actual_locale = f"{locale_base(raw_lang)}-signs"
            else:
                actual_locale = raw_lang
            sub_file = None
            if subtitle and subtitle.url:
                print(f"Downloading subtitles for {track_title(actual_locale)}...")
                logger.info("Downloading subtitles for %s...", track_title(actual_locale))
                try:
                    sub_file = download_subs(subtitle.url, pool=shared_pool, client=client, target_dir=output_dir)
                except Exception as exc:
                    print(
                        f"Warning: Primary subtitle download failed for {track_title(actual_locale)} ({exc}). "
                        "Checking fallback sources..."
                    )
                    logger.warning(
                        "Primary subtitle download failed for %s (%s). Checking fallback sources...",
                        track_title(actual_locale),
                        exc,
                    )
                    sub_file = _try_fallback_subtitles(
                        client, info, actual_locale, pool=shared_pool, exclude_id=first_playback_id, target_dir=output_dir
                    )
            elif not subtitle or not subtitle.url:
                sub_file = _try_fallback_subtitles(
                    client, info, actual_locale, pool=shared_pool, exclude_id=first_playback_id, target_dir=output_dir
                )

            if sub_file:
                sub_tracks.append(
                    MediaTrack(
                        file=sub_file,
                        locale=actual_locale,
                        is_default=False,
                        is_cc=is_cc,
                        is_signs=is_signs,
                    )
                )
            else:
                print(f"Warning: Subtitle track unavailable for {track_title(actual_locale)}. Continuing download without it.")
                logger.warning("Subtitle track unavailable for %s. Continuing download without it.", track_title(actual_locale))

        # Ensure default subtitle disposition: dialogue track takes precedence over signs/CC
        has_dialogue_sub = any(
            not t.is_cc and not getattr(t, "is_signs", False) and not t.locale.endswith("-signs")
            for t in sub_tracks
        )
        first_assigned = False
        for t in sub_tracks:
            t_is_signs = getattr(t, "is_signs", False) or t.locale.endswith("-signs")
            if has_dialogue_sub:
                if not t.is_cc and not t_is_signs and not first_assigned:
                    t.is_default = True
                    first_assigned = True
                else:
                    t.is_default = False
            else:
                if not first_assigned:
                    t.is_default = True
                    first_assigned = True
                else:
                    t.is_default = False

        if sub_tracks:
            sub_summary = ", ".join(
                f"{track_title(t.locale)}" + (" (default)" if t.is_default else "")
                for t in sub_tracks
            )
            print(f"Downloaded subtitles: {sub_summary}")
            logger.info("Downloaded subtitles: %s", sub_summary)
        elif subs_langs:
            print("Downloaded subtitles: none")
            logger.warning("Downloaded subtitles: none (requested: %s)", ", ".join(subs_langs))

        # ------------------------------------------------------------------
        # 6. Download video + audio with N_m3u8DL-RE
        # ------------------------------------------------------------------
        _invoke_progress_cb(progress_cb, info.title, 0, 1, "", 0.0, "downloading")

        video_file: Optional[str] = None
        audio_tracks: List[MediaTrack] = []

        # Sanitized base name for file outputs
        base_name = sanitize_filename(
            f"{series_title}_S{season_num:02d}E{ep_num:02d}"
        )

        # Primary stream: video + first audio dub
        primary_content_id = versions[0].guid or base_content_id
        primary_ep = playback_cache[primary_content_id]

        # Get Widevine keys for the primary stream
        print("Fetching Widevine license keys...")
        primary_keys = _get_keys_for_stream(client, primary_ep, primary_content_id, debug)
        if not primary_keys:
            raise RuntimeError("No Widevine keys returned from license server")

        # Temp dir for N_m3u8DL-RE output
        primary_tmp = tempfile.mkdtemp(prefix="cr_primary_")
        temp_dirs.append(primary_tmp)
        try:
            print("Downloading video + primary audio with N_m3u8DL-RE...")
            result = run_n_m3u8dl_re(
                mpd_url=primary_ep.manifest_url,
                keys=primary_keys,
                output_dir=primary_tmp,
                base_name=base_name,
                bearer_token=client.token or "",
                video_quality=video_quality,
                audio_quality=audio_quality,
                mp4decrypt_path=None,  # auto-detect from bin/
            )

            video_file = result["video"]
            primary_audio_files: List[str] = result.get("audio_files", [])

        except Exception as exc:
            _cleanup_temp_dir(primary_tmp)
            raise RuntimeError(f"Primary stream download failed: {exc}") from exc

        # Map each audio file to a locale using N_m3u8DL-RE naming convention.
        # N_m3u8DL-RE names audio tracks like: <base>_audio_<lang>.mp4 or <base>_1.mp4 etc.
        # We match them to our requested locales as best we can.
        primary_audio_locale = versions[0].audio_locale if versions else "ja-JP"
        if primary_audio_files:
            # First audio file = primary dub
            audio_tracks.append(MediaTrack(
                file=primary_audio_files[0],
                locale=primary_audio_locale,
                is_default=True,
            ))
            # Additional audio tracks from the same stream (if any) — match by index to remaining versions
            for extra_idx, extra_file in enumerate(primary_audio_files[1:], start=1):
                extra_locale = versions[extra_idx].audio_locale if extra_idx < len(versions) else primary_audio_locale
                audio_tracks.append(MediaTrack(
                    file=extra_file,
                    locale=extra_locale,
                    is_default=False,
                ))
        elif video_file:
            # N_m3u8DL-RE may embed audio in the video file; FFmpeg will pick it up
            print("Note: no separate audio file found; audio may be muxed in the video track.")

        # Additional dub streams (separate GUID/MPD per extra language version)
        already_covered = {a.locale.lower() for a in audio_tracks}
        for i, version in enumerate(versions[1:], start=1):
            if version.audio_locale.lower() in already_covered:
                print(f"Skipping {track_title(version.audio_locale)}: already covered by primary stream")
                continue

            dub_content_id = version.guid or base_content_id
            dub_ep = playback_cache.get(dub_content_id)
            if dub_ep is None:
                dub_ep = get_episode(client, dub_content_id, debug=debug, playback_id=dub_content_id, queue=1)
                dub_ep = get_episode_download(client, dub_content_id, play_stream=dub_ep, debug=debug, client_type="android/phone")
                playback_cache[dub_content_id] = dub_ep
                active_streams[dub_content_id] = dub_ep.token

            print(f"Fetching Widevine keys for {track_title(version.audio_locale)}...")
            dub_keys = _get_keys_for_stream(client, dub_ep, dub_content_id, debug)
            if not dub_keys:
                print(f"Warning: No keys for {track_title(version.audio_locale)}, skipping.")
                continue

            dub_tmp = tempfile.mkdtemp(prefix=f"cr_dub{i}_")
            temp_dirs.append(dub_tmp)
            dub_base = f"{base_name}_dub{i}"
            try:
                print(f"Downloading {track_title(version.audio_locale)} audio with N_m3u8DL-RE...")
                dub_result = run_n_m3u8dl_re(
                    mpd_url=dub_ep.manifest_url,
                    keys=dub_keys,
                    output_dir=dub_tmp,
                    base_name=dub_base,
                    bearer_token=client.token or "",
                    audio_only=True,  # dub streams: video track not needed
                    audio_quality=audio_quality,
                    mp4decrypt_path=None,
                )
                dub_audio_files = dub_result.get("audio_files", [])
                if not dub_audio_files and dub_result.get("video"):
                    # If no dedicated audio file, the video file contains the audio
                    dub_audio_files = [dub_result["video"]]

                if dub_audio_files:
                    audio_tracks.append(MediaTrack(
                        file=dub_audio_files[0],
                        locale=version.audio_locale,
                        is_default=False,
                    ))
                    already_covered.add(version.audio_locale.lower())
                    print(f"Downloaded audio: {track_title(version.audio_locale)}")
                else:
                    print(f"Warning: No audio file produced for {track_title(version.audio_locale)}")
                    _cleanup_temp_dir(dub_tmp)
            except Exception as exc:
                print(f"Warning: Failed to download {track_title(version.audio_locale)} audio: {exc}")
                _cleanup_temp_dir(dub_tmp)

            # Release secondary stream session to avoid hitting concurrent playback limit
            token_to_del = active_streams.pop(dub_content_id, None)
            if token_to_del:
                delete_stream(client, dub_content_id, token_to_del)

        if not video_file:
            raise RuntimeError("No video file was produced by N_m3u8DL-RE!")

        # ------------------------------------------------------------------
        # 7. Mux everything into .mkv
        # ------------------------------------------------------------------
        _invoke_progress_cb(progress_cb, info.title, 1, 1, "", 0.0, "muxing")

        chapters = []
        try:
            chapters = get_episode_chapters(base_content_id, client=client)
            if chapters:
                print(f"[chapters] Embedded {len(chapters)} chapter markers ({', '.join(c['name'] for c in chapters)})")
        except Exception as exc:
            logger.debug("Could not fetch chapter markers: %s", exc)

        print("Muxing tracks into MKV...")
        temp_output_filename = output_filename + ".tmp.mkv"
        merge_everything(
            video_file=video_file,
            audio_tracks=audio_tracks,
            sub_tracks=sub_tracks,
            output_file=temp_output_filename,
            info=info,
            video_quality=video_quality,
            chapters=chapters,
        )

        atomic_finalize(temp_output_filename, output_filename)
        print(
            "\nTracks in output: "
            f"audio=[{', '.join(track_title(t.locale) + (' (default)' if t.is_default else '') for t in audio_tracks)}], "
            f"subtitles=[{', '.join(track_title(t.locale) + (' (default)' if t.is_default else '') for t in sub_tracks) or 'none'}]"
        )
        print(f"Download finished! Output file: {output_filename}\n")
        return output_filename

    finally:
        shared_pool.close()
        print("Cleaning up streams...")
        for content_id, token in active_streams.items():
            if content_id and token:
                delete_stream(client, content_id, token)
        # Clean up temp dirs from N_m3u8DL-RE runs
        for td in temp_dirs:
            _cleanup_temp_dir(td)
        for st in sub_tracks:
            if hasattr(st, "file") and st.file and os.path.exists(st.file):
                try:
                    os.remove(st.file)
                except OSError:
                    pass


