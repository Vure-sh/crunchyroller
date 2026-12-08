"""Async HTTP session pool using aiohttp for high-performance segment downloads."""

import asyncio
import logging
import time
from typing import Optional, Dict
from urllib.parse import urlsplit

import aiohttp

from .session_pool import (
    AIMDConcurrencyScaler,
    ConcurrencyConfig,
    RateLimitGate,
    sleep_interruptible,
)

logger = logging.getLogger("crunchyroll.async_session_pool")


class AsyncSessionPool:
    """Async HTTP session pool with aiohttp for non-blocking downloads."""

    DEFAULT_HEADERS = {
        "Origin": "https://static.crunchyroll.com",
        "Referer": "https://static.crunchyroll.com/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }

    def __init__(
        self,
        config: Optional[ConcurrencyConfig] = None,
    ):
        self.config = config or ConcurrencyConfig(
            pool_size=64,  # Reverted - 128 was too aggressive
            max_retries=5,
            backoff_factor=0.5,
            timeout=30,
            min_workers=8,
            max_workers=16,
            initial_workers=16,
        )

        self.scaler = AIMDConcurrencyScaler(
            min_workers=self.config.min_workers,
            max_workers=self.config.max_workers,
            initial_workers=self.config.initial_workers,
        )

        self._session: Optional[aiohttp.ClientSession] = None
        self._connector: Optional[aiohttp.TCPConnector] = None
        self._closed = False
        self._host_semaphores: Dict[str, asyncio.Semaphore] = {}

        # Rate limiting
        self.RATE_LIMIT_INITIAL_WAIT = 30.0
        self.MAX_RATE_LIMIT_WAIT = 300.0

    async def __aenter__(self):
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def _ensure_session(self):
        """Create aiohttp session if not exists."""
        if self._session is None or self._session.closed:
            # Configure connector with high limits for parallel downloads
            self._connector = aiohttp.TCPConnector(
                limit=self.config.pool_size,
                limit_per_host=self.config.pool_size,
                ttl_dns_cache=600,  # Increased DNS cache
                use_dns_cache=True,
                keepalive_timeout=60,  # Increased keepalive
                enable_cleanup_closed=True,
                force_close=False,  # Allow connection reuse
                socket_factory=None,  # Use default
            )

            timeout = aiohttp.ClientTimeout(
                total=self.config.timeout,
                connect=15,  # Increased connect timeout
                sock_read=self.config.timeout,
            )

            self._session = aiohttp.ClientSession(
                connector=self._connector,
                timeout=timeout,
                headers=self.DEFAULT_HEADERS,
            )

    async def close(self):
        """Close the session."""
        if self._session and not self._session.closed:
            await self._session.close()
        if self._connector:
            await self._connector.close()
        self._closed = True

    def get_recommended_workers(self) -> int:
        """Get current optimal worker count from AIMD scaler."""
        if self.config.aimd_enabled:
            return self.scaler.get_current_workers()
        return self.config.initial_workers

    @staticmethod
    def _safe_url(url: str) -> str:
        """Return diagnostic URL without query tokens."""
        parsed = urlsplit(url)
        return parsed.path or parsed.netloc or "<segment>"

    def _rate_limit_wait(self, status_code: int, retry_number: int, retry_after: Optional[str] = None) -> float:
        """Calculate rate limit wait time."""
        server_wait = 0.0
        if retry_after:
            try:
                server_wait = float(retry_after)
            except (TypeError, ValueError):
                pass

        scheduled_wait = self.RATE_LIMIT_INITIAL_WAIT * (2 ** max(retry_number - 1, 0))
        return min(max(scheduled_wait, server_wait), self.MAX_RATE_LIMIT_WAIT)

    async def download_segment(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        pause_event: Optional[asyncio.Event] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> bytes:
        """Download a single segment asynchronously with retries."""
        await self._ensure_session()

        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Download cancelled by user")

        # Get host for per-host rate limiting
        host = urlsplit(url).hostname or "unknown"
        if host not in self._host_semaphores:
            # Limit to 8 concurrent connections per host
            self._host_semaphores[host] = asyncio.Semaphore(8)

        # Acquire host semaphore
        async with self._host_semaphores[host]:
            return await self._download_segment_impl(url, headers, pause_event, cancel_event)

    async def _download_segment_impl(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        pause_event: Optional[asyncio.Event] = None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> bytes:
        """Internal download implementation."""
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Download cancelled by user")

        # Wait for rate limit gate
        while RateLimitGate.is_blocked():
            await asyncio.sleep(0.5)
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Download cancelled by user")

        # Handle pause
        if pause_event and not pause_event.is_set():
            while not pause_event.is_set():
                await asyncio.sleep(0.2)
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Download cancelled by user")

        req_headers = dict(self.DEFAULT_HEADERS)
        if headers:
            req_headers.update(headers)

        attempt = 0
        last_exception: Optional[Exception] = None

        while attempt < self.config.max_retries:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Download cancelled by user")

            start_t = time.time()
            attempt_number = attempt + 1

            try:
                async with self._session.get(url, headers=req_headers) as resp:
                    duration = time.time() - start_t

                    if resp.status == 200:
                        # Use streaming for large files to reduce memory
                        data = await resp.read()
                        self.scaler.record_success(duration, len(data))
                        return data

                    elif resp.status in (420, 429):
                        self.scaler.record_failure(resp.status)
                        last_exception = RuntimeError(
                            f"HTTP {resp.status} rate limit for {self._safe_url(url)}"
                        )

                        retry_after = resp.headers.get("Retry-After")
                        wait_time = self._rate_limit_wait(resp.status, attempt_number, retry_after)
                        RateLimitGate.trip(wait_time)

                        logger.warning(
                            "Rate limited downloading %s (HTTP %s, attempt %s/%s); "
                            "waiting %.1fs",
                            self._safe_url(url),
                            resp.status,
                            attempt_number,
                            self.config.max_retries,
                            wait_time,
                        )

                        if attempt < self.config.max_retries - 1:
                            # Async sleep with cancellation check
                            for _ in range(int(wait_time * 2)):
                                await asyncio.sleep(0.5)
                                if cancel_event and cancel_event.is_set():
                                    raise InterruptedError("Download cancelled by user")

                    elif 400 <= resp.status < 500:
                        self.scaler.record_failure(resp.status)
                        raise RuntimeError(
                            f"HTTP {resp.status} client error for {self._safe_url(url)}"
                        )

                    else:
                        self.scaler.record_failure(resp.status)
                        logger.warning(
                            "Transient HTTP %s downloading %s (attempt %s/%s)",
                            resp.status,
                            self._safe_url(url),
                            attempt_number,
                            self.config.max_retries,
                        )

                        if attempt < self.config.max_retries - 1:
                            await asyncio.sleep(
                                min(1.0, self.config.backoff_factor * max(1, attempt_number))
                            )

            except RuntimeError:
                raise
            except InterruptedError:
                raise
            except Exception as e:
                last_exception = e
                duration = time.time() - start_t
                self.scaler.record_failure(0)
                logger.warning(
                    "Segment request failed for %s (attempt %s/%s, %.1fs): %s: %s",
                    self._safe_url(url),
                    attempt_number,
                    self.config.max_retries,
                    duration,
                    type(e).__name__,
                    e,
                )

                if attempt < self.config.max_retries - 1:
                    await asyncio.sleep(
                        min(1.0, self.config.backoff_factor * max(1, attempt_number))
                    )

            attempt += 1

        err_msg = (
            f"Failed to download segment after {self.config.max_retries} attempts: "
            f"{self._safe_url(url)}"
        )
        if last_exception:
            err_msg += f" (Last error: {last_exception})"
        raise RuntimeError(err_msg)
