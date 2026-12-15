"""Playback preparation must not block the player that is already streaming.

Regression for the review finding on library.py: one process-wide lock was held
across every FFmpeg call, so requesting a segment while another episode was
being prepared waited for the whole encode.
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from crunchyroll import library


def _fake_probe(path):
    return {
        "duration": 1440.0,
        "size": os.path.getsize(path),
        "tags": {},
        "video": {"index": 0, "codec_name": "h264", "pix_fmt": "yuv420p"},
        "audio": [],
        "subtitles": [],
    }


class PlaybackLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cr-lock-")
        self.root = os.path.join(self.tmp, "library")
        os.makedirs(self.root)
        self.items = {}
        for name in ("Ep1.mp4", "Ep2.mp4", "Ep3.mp4"):
            path = os.path.join(self.root, name)
            with open(path, "wb") as f:
                f.write(b"\0" * 1024)
            self.items[name] = name
        self.manager = library.PlaybackManager()
        self.manager.cache_dir = os.path.join(self.tmp, "cache")
        os.makedirs(self.manager.cache_dir)
        self.active = 0
        self.peak = 0
        self.calls = 0
        self._guard = threading.Lock()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _slow_ffmpeg(self, delay=0.30):
        def run(command, timeout=7200):
            with self._guard:
                self.active += 1
                self.calls += 1
                self.peak = max(self.peak, self.active)
            time.sleep(delay)
            with self._guard:
                self.active -= 1
        return run

    def _prepare(self, name, delay, results, index):
        def target():
            results[index] = self.manager.prepare(self.root, self.items[name])
        return threading.Thread(target=target)

    def test_two_episodes_prepare_concurrently(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.30)):
            results = [None, None]
            started = time.monotonic()
            threads = [
                self._prepare("Ep1.mp4", 0.30, results, 0),
                self._prepare("Ep2.mp4", 0.30, results, 1),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
            elapsed = time.monotonic() - started

        self.assertEqual(self.peak, 2, "preparations of different episodes must overlap")
        self.assertLess(elapsed, 0.55, f"preparations serialized: {elapsed:.2f}s")
        self.assertNotEqual(results[0]["session_id"], results[1]["session_id"])

    def test_same_episode_prepares_once(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.30)):
            results = [None, None]
            threads = [
                self._prepare("Ep1.mp4", 0.30, results, 0),
                self._prepare("Ep1.mp4", 0.30, results, 1),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(self.peak, 1, "the same episode must not be prepared twice at once")
        self.assertEqual(self.calls, 1, "the second request should reuse the first preparation")
        self.assertEqual(results[0]["session_id"], results[1]["session_id"])

    def test_segment_serving_does_not_wait_for_another_episode(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.01)):
            playing = self.manager.prepare(self.root, self.items["Ep1.mp4"])

        session_dir = self.manager._sessions[playing["session_id"]]
        with open(os.path.join(session_dir, "video_00001.ts"), "wb") as f:
            f.write(b"\0" * 188)

        latencies = []
        stop = threading.Event()

        def player():
            while not stop.is_set():
                started = time.monotonic()
                asset = self.manager.get_asset(playing["session_id"], "video_00001.ts")
                latencies.append(time.monotonic() - started)
                self.assertIsNotNone(asset)
                time.sleep(0.005)

        thread = threading.Thread(target=player, daemon=True)
        thread.start()
        try:
            with patch.object(library, "_probe_media", _fake_probe), \
                    patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.80)):
                started = time.monotonic()
                self.manager.prepare(self.root, self.items["Ep2.mp4"])
                prepare_seconds = time.monotonic() - started
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertGreater(prepare_seconds, 0.7)
        self.assertTrue(latencies, "the player never fetched a segment")
        self.assertLess(
            max(latencies), 0.1,
            f"segment fetch blocked for {max(latencies) * 1000:.0f}ms during another episode's prepare",
        )

    def _age_session_dir(self, result, days=8):
        session_dir = self.manager._sessions[result["session_id"]]
        old = time.time() - days * 24 * 60 * 60
        os.utime(session_dir, (old, old))
        return session_dir

    def test_cleanup_keeps_a_session_that_is_being_served(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.01)):
            playing = self.manager.prepare(self.root, self.items["Ep1.mp4"])

        session_dir = self._age_session_dir(playing)
        self.manager._cleanup()

        self.assertTrue(
            os.path.isfile(os.path.join(session_dir, "master.m3u8")),
            "cleanup deleted the cache directory of the episode being served",
        )
        self.assertIsNotNone(self.manager.get_asset(playing["session_id"], "master.m3u8"))

    def test_cleanup_reclaims_an_episode_nobody_has_served_for_a_while(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.01)):
            played = self.manager.prepare(self.root, self.items["Ep1.mp4"])

        session_dir = self._age_session_dir(played)
        # Nothing has fetched a segment for it in a long time.
        self.manager._served_at[played["session_id"]] = time.time() - 7 * 24 * 60 * 60
        self.manager._cleanup()

        self.assertFalse(os.path.isdir(session_dir),
                         "a cache directory nobody uses must still be reclaimed")
        self.assertNotIn(played["session_id"], self.manager._sessions)
        self.assertNotIn(played["session_id"], self.manager._served_at)

    def test_cleanup_does_not_delete_a_directory_rebuilt_at_the_same_path(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.01)):
            first = self.manager.prepare(self.root, self.items["Ep1.mp4"])

        session_dir = self._age_session_dir(first)
        # Nothing is serving it, so cleanup is allowed to reclaim it.
        self.manager._sessions.clear()
        self.manager._served_at[first["session_id"]] = time.time() - 7 * 24 * 60 * 60

        real_rmtree = shutil.rmtree
        rebuilt = {"done": False}

        def racing_rmtree(path, *args, **kwargs):
            # Another request rebuilds the same episode while cleanup deletes it.
            if not rebuilt["done"] and str(path).startswith(session_dir):
                rebuilt["done"] = True
                os.makedirs(session_dir, exist_ok=True)
                with open(os.path.join(session_dir, "master.m3u8"), "w", encoding="utf-8") as f:
                    f.write("#EXTM3U\n")
            return real_rmtree(path, *args, **kwargs)

        with patch.object(library.shutil, "rmtree", racing_rmtree):
            self.manager._cleanup()

        self.assertTrue(rebuilt["done"], "the race was not exercised")
        self.assertTrue(
            os.path.isfile(os.path.join(session_dir, "master.m3u8")),
            "cleanup deleted the playlist another request had just rebuilt",
        )

    def test_playlist_serving_does_not_wait_for_another_episode(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.01)):
            playing = self.manager.prepare(self.root, self.items["Ep1.mp4"])

        latencies = []
        stop = threading.Event()

        def player():
            while not stop.is_set():
                started = time.monotonic()
                self.assertIsNotNone(self.manager.get_asset(playing["session_id"], "master.m3u8"))
                latencies.append(time.monotonic() - started)
                time.sleep(0.005)

        thread = threading.Thread(target=player, daemon=True)
        thread.start()
        try:
            with patch.object(library, "_probe_media", _fake_probe), \
                    patch.object(library, "_run_ffmpeg", self._slow_ffmpeg(0.80)):
                self.manager.prepare(self.root, self.items["Ep3.mp4"])
        finally:
            stop.set()
            thread.join(timeout=5)

        self.assertTrue(latencies)
        self.assertLess(max(latencies), 0.1)


if __name__ == "__main__":
    unittest.main()
