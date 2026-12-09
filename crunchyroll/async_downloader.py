"""Async download engine for high-performance segment downloads."""

import asyncio
import logging
import os
import sys
import time
import traceback
from typing import Optional, Callable, Dict

from .async_session_pool import AsyncSessionPool
from .session_pool import ConcurrencyConfig
from .stream_assembler import StreamAssembler

logger = logging.getLogger("crunchyroll.async_downloader")
logger.setLevel(logging.DEBUG)  # Force debug level

# Add console handler for immediate output
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(logging.DEBUG)
    formatter = logging.Formatter('[%(levelname)s] %(name)s: %(message)s')
    handler.setFormatter(formatter)
    logger.addHandler(handler)


def build_url(
    base_url: str, representation_id: str, pattern: str, number: Optional[int] = None
) -> str:
    """Build the segment URL like the sync version does."""
    res = pattern
    if number is not None:
        formatted_num = f"{number:05d}"
        res = res.replace("$Number%05d$", formatted_num)
        res = res.replace("$Number$", formatted_num)
    res = res.replace("$RepresentationID$", representation_id)
    return base_url + res


async def async_download_parts(
    base_url: str,
    representation_id: str,
    adaptation_set,
    keys: Dict[bytes, bytes],
    ep_title: str = "",
    progress_cb: Optional[Callable] = None,
    pool: Optional[AsyncSessionPool] = None,
    concurrency_config: Optional[ConcurrencyConfig] = None,
    track_type: str = "video",
    period_duration_seconds: Optional[float] = None,
    pause_event: Optional[asyncio.Event] = None,
    cancel_event: Optional[asyncio.Event] = None,
    partial_dir: Optional[str] = None,
    track_id: Optional[str] = None,
    resume: bool = True,
) -> str:
    """Async version of download_parts using aiohttp for non-blocking downloads."""

    # Import here to avoid circular imports
    from .mpd import expand_timeline
    # build_url is defined at module level

    # Parse segment template
    seg_template = next(
        (elem for elem in adaptation_set.iter() if elem.tag.endswith("SegmentTemplate")),
        None,
    )

    init_file = seg_template.attrib.get("initialization", "") if seg_template is not None else ""
    media_file = seg_template.attrib.get("media", "") if seg_template is not None else ""

    timeline = expand_timeline(
        adaptation_set,
        period_duration_seconds=period_duration_seconds,
    )
    total = len(timeline)
    logger.info("Async: timeline has %d segments, first 5: %s", total, timeline[:5] if timeline else [])
    logger.info("Async: init_file=%s, media_file=%s", init_file[:50] if init_file else "NONE", media_file[:50] if media_file else "NONE")

    # Setup pool with original config (proven faster)
    own_pool = False
    if pool is None:
        cfg = concurrency_config or ConcurrencyConfig(
            min_workers=8,
            max_workers=16,
            initial_workers=16,
            aimd_enabled=True,
            pool_size=64,
        )
        pool = AsyncSessionPool(config=cfg)
        own_pool = True
        await pool._ensure_session()

    track_key = track_id or f"{track_type}_{representation_id}"

    try:
        # Create output path
        if partial_dir and resume:
            os.makedirs(partial_dir, exist_ok=True)
            raw_path = os.path.join(partial_dir, f"{track_key}.raw.mp4")
        else:
            import tempfile
            raw_tmp = tempfile.NamedTemporaryFile(suffix=".raw.mp4", delete=False)
            raw_path = raw_tmp.name
            raw_tmp.close()

        # Initialize StreamAssembler for proper MP4 assembly
        assembler = StreamAssembler(
            output_path=raw_path,
            total_segments=total,
            max_in_flight_mb=32,
            start_index=1,
        )

        # Download init segment
        if init_file:
            init_url = build_url(base_url, representation_id, init_file)
            logger.info("Async: downloading init from %s", init_url[:100])
            try:
                init_data = await pool.download_segment(init_url)
                logger.info("Async: init segment downloaded, %d bytes", len(init_data))
                assembler.write_init(init_data)
                logger.info("Async: init segment written to assembler")
            except Exception as e:
                logger.error("Async: FAILED to download init segment: %s", e)
                logger.error(traceback.format_exc())
                raise

        # Download media segments in parallel
        completed_count = 0
        downloaded_bytes = 0
        start_time = time.time()
        last_speed_time = start_time
        last_speed_bytes = 0
        current_speed_mb = 0.0

        # Create segment URLs
        segment_urls = []
        for i, seg_time in enumerate(timeline, start=1):
            url = build_url(base_url, representation_id, media_file, seg_time)
            segment_urls.append((i, url))
        logger.info("Async: created %d segment URLs, first 3: %s", len(segment_urls), [u[1][:80] for u in segment_urls[:3]])

        # Download segments with controlled concurrency
        max_workers = pool.get_recommended_workers()
        semaphore = asyncio.Semaphore(max_workers)

        async def download_segment(idx_url):
            idx, url = idx_url
            async with semaphore:
                try:
                    data = await pool.download_segment(url)
                    logger.debug("Async: segment %d downloaded, %d bytes", idx, len(data))
                    # Feed to assembler (thread-safe)
                    assembler.add_segment(idx, data)
                    logger.debug("Async: segment %d added to assembler", idx)
                    return idx, len(data)
                except Exception as e:
                    logger.error("Async: FAILED segment %d: %s", idx, e)
                    logger.error(traceback.format_exc())
                    raise

        # Download all segments
        tasks = [download_segment(s) for s in segment_urls]

        # Process results as they complete for progress updates
        completed_tasks = set()
        for coro in asyncio.as_completed(tasks):
            try:
                idx, size = await coro
                completed_tasks.add(idx)
                completed_count += 1
                downloaded_bytes += size

                # Progress callback
                if progress_cb:
                    now = time.time()
                    dt = now - last_speed_time
                    if dt >= 0.5:
                        d_bytes = downloaded_bytes - last_speed_bytes
                        instant_speed = (d_bytes / dt) / (1024 * 1024)
                        current_speed_mb = 0.6 * instant_speed + 0.4 * current_speed_mb
                        last_speed_time = now
                        last_speed_bytes = downloaded_bytes
                    elif current_speed_mb <= 0.0:
                        elapsed = max(0.001, now - start_time)
                        current_speed_mb = (downloaded_bytes / elapsed / (1024 * 1024))

                    speed_mb = current_speed_mb
                    speed_str = f"{speed_mb:.2f} MB/s"
                    percent = (100 * completed_count) // total if total > 0 else 100

                    try:
                        progress_cb(
                            ep_title,
                            completed_count,
                            total,
                            speed_str,
                            speed_mb,
                            f"{track_type}-async",
                        )
                    except Exception:
                        pass

            except Exception as e:
                logger.error("Segment download failed: %s", e)
                assembler.abort(e)
                raise

        # Finish assembly
        logger.info("Async: finishing assembler, written %d/%d segments", assembler.written_segments, total)
        try:
            assembler.finish()
            logger.info("Async: assembler finished successfully")
        except Exception as e:
            logger.error("Async: FAILED to finish assembler: %s", e)
            logger.error(traceback.format_exc())
            raise
        return raw_path

    finally:
        if own_pool:
            try:
                await pool.close()
            except Exception as e:
                logger.error("Async: error closing pool: %s", e)
