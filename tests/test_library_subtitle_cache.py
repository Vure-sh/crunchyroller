"""Editing or adding a sidecar subtitle must be picked up on the next play.

Regression for the review finding on library.py: the playback cache key only
covered the video, so a changed .srt kept serving the old WebVTT until the
video itself changed.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from crunchyroll import library


def _fake_probe(path):
    return {
        "duration": 120.0,
        "size": os.path.getsize(path),
        "tags": {},
        "video": {"index": 0, "codec_name": "h264", "pix_fmt": "yuv420p"},
        "audio": [],
        "subtitles": [],
    }


class SubtitleCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cr-subs-")
        self.root = os.path.join(self.tmp, "library")
        os.makedirs(self.root)
        self.video = os.path.join(self.root, "Ep1.mp4")
        with open(self.video, "wb") as f:
            f.write(b"\0" * 1024)
        self.manager = library.PlaybackManager()
        self.manager.cache_dir = os.path.join(self.tmp, "cache")
        os.makedirs(self.manager.cache_dir)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_ffmpeg(self, command, timeout=7200):
        """Stand in for FFmpeg: write the output file the command asked for."""
        output = command[-1]
        source = command[command.index("-i") + 1]
        if output.endswith(".vtt"):
            with open(output, "w", encoding="utf-8") as f:
                f.write(f"WEBVTT\n\n{os.path.basename(source)}\n")
        else:
            with open(output, "w", encoding="utf-8") as f:
                f.write("#EXTM3U\n")

    def _prepare(self):
        with patch.object(library, "_probe_media", _fake_probe), \
                patch.object(library, "_run_ffmpeg", self._fake_ffmpeg):
            return self.manager.prepare(self.root, "Ep1.mp4")

    def _vtt_text(self, result):
        session_dir = self.manager._sessions[result["session_id"]]
        texts = []
        for track in result["subtitle_tracks"]:
            with open(os.path.join(session_dir, track["asset"]), encoding="utf-8") as f:
                texts.append(f.read())
        return texts

    def _write_sidecar(self, name, text):
        with open(os.path.join(self.root, name), "w", encoding="utf-8") as f:
            f.write(text)

    def test_edited_sidecar_is_reconverted(self):
        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nORIGINAL\n")
        first = self._prepare()
        self.assertEqual([t["label"] for t in first["subtitle_tracks"]], ["Ep1.srt"])
        self.assertIn("Ep1.srt", self._vtt_text(first)[0])

        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nEDITED SUBTITLE TEXT\n")
        second = self._prepare()

        self.assertEqual(first["session_id"], second["session_id"], "the video cache entry should be reused")
        self.assertEqual(len(second["subtitle_tracks"]), 1)
        self.assertIn("Ep1.srt", self._vtt_text(second)[0])

    def test_added_sidecar_appears(self):
        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nORIGINAL\n")
        first = self._prepare()
        self.assertEqual(len(first["subtitle_tracks"]), 1)

        self._write_sidecar("Ep1.en.srt", "1\n00:00:00,000 --> 00:00:02,000\nNEW TRACK\n")
        second = self._prepare()

        self.assertEqual(first["session_id"], second["session_id"])
        self.assertEqual(
            sorted(t["label"] for t in second["subtitle_tracks"]),
            ["Ep1.en.srt", "Ep1.srt"],
        )

    def test_removed_sidecar_disappears(self):
        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nORIGINAL\n")
        self._write_sidecar("Ep1.en.srt", "1\n00:00:00,000 --> 00:00:02,000\nNEW TRACK\n")
        first = self._prepare()
        self.assertEqual(len(first["subtitle_tracks"]), 2)

        os.remove(os.path.join(self.root, "Ep1.en.srt"))
        second = self._prepare()

        self.assertEqual([t["label"] for t in second["subtitle_tracks"]], ["Ep1.srt"])
        session_dir = self.manager._sessions[second["session_id"]]
        remaining = sorted(name for name in os.listdir(session_dir) if name.endswith(".vtt"))
        self.assertEqual(remaining, ["subtitle_0.vtt"])

    def test_video_assets_are_not_rebuilt_for_a_subtitle_edit(self):
        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nORIGINAL\n")
        first = self._prepare()
        session_dir = self.manager._sessions[first["session_id"]]
        video_playlist = os.path.join(session_dir, "video.m3u8")
        before = os.stat(video_playlist).st_mtime_ns

        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nEDITED SUBTITLE TEXT\n")
        self._prepare()

        self.assertEqual(os.stat(video_playlist).st_mtime_ns, before, "the video playlist should be reused")

    def test_cache_metadata_records_the_sidecar_fingerprint(self):
        self._write_sidecar("Ep1.srt", "1\n00:00:00,000 --> 00:00:02,000\nORIGINAL\n")
        result = self._prepare()
        session_dir = self.manager._sessions[result["session_id"]]
        with open(os.path.join(session_dir, "playback.json"), encoding="utf-8") as f:
            payload = json.load(f)
        self.assertIn("sidecar_fingerprint", payload)
        self.assertEqual(len(payload["sidecar_fingerprint"]), 16)


if __name__ == "__main__":
    unittest.main()
