"""The quality picker must list what the episode's manifest actually offers.

Regression for the review finding on api.py: the picker imported a function that
never existed in mpd.py, so every episode showed the same four guessed
resolutions regardless of what it offered.
"""

import threading
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from crunchyroll import api, mpd
from crunchyroll.types import PlaybackStream

VIDEO_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT24M">
  <Period>
    <AdaptationSet mimeType="video/mp4" contentType="video" segmentAlignment="true">
      <Representation id="v-1080" bandwidth="8000000" height="1080" width="1920"/>
      <Representation id="v-720" bandwidth="4000000" height="720" width="1280"/>
      <Representation id="v-480" bandwidth="2000000" height="480" width="854"/>
    </AdaptationSet>
    <AdaptationSet mimeType="audio/mp4" contentType="audio" lang="ja-JP">
      <Representation id="a-192" bandwidth="192000"/>
      <Representation id="a-128" bandwidth="128000"/>
    </AdaptationSet>
  </Period>
</MPD>
"""

AUDIO_ONLY_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet mimeType="audio/mp4" contentType="audio">
      <Representation id="a-192" bandwidth="192000"/>
    </AdaptationSet>
  </Period>
</MPD>
"""

ID_ONLY_MANIFEST = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet mimeType="video/mp4">
      <Representation id="video-1080" bandwidth="8000000"/>
      <Representation id="video-720" bandwidth="4000000"/>
    </AdaptationSet>
  </Period>
</MPD>
"""


class ManifestHeightTests(unittest.TestCase):
    def test_reads_heights_from_the_video_adaptation_set(self):
        heights = mpd.get_video_representation_heights(ET.fromstring(VIDEO_MANIFEST))
        self.assertEqual(heights, [1080, 720, 480])

    def test_ignores_audio_only_manifests(self):
        self.assertEqual(mpd.get_video_representation_heights(ET.fromstring(AUDIO_ONLY_MANIFEST)), [])

    def test_falls_back_to_representation_ids_without_a_height(self):
        heights = mpd.get_video_representation_heights(ET.fromstring(ID_ONLY_MANIFEST))
        self.assertEqual(heights, [1080, 720])


class AvailableQualityTests(unittest.TestCase):
    def setUp(self):
        api._QUALITY_CACHE.clear()
        self._lock = threading.Lock()

    def tearDown(self):
        api._QUALITY_CACHE.clear()

    def _stream(self, manifest_url="https://example.test/manifest.mpd"):
        return PlaybackStream(manifest_url=manifest_url)

    def test_lists_the_real_resolutions(self):
        with patch.object(api, "get_episode", return_value=self._stream()) as fetch, \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)):
            qualities = api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")

        self.assertEqual(qualities, ["1080p", "720p", "480p"])
        fetch.assert_called_once()

    def test_falls_back_when_the_manifest_has_no_video(self):
        with patch.object(api, "get_episode", return_value=self._stream()), \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(AUDIO_ONLY_MANIFEST)):
            qualities = api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
        self.assertEqual(qualities, api.QUALITY_FALLBACK)

    def test_falls_back_when_playback_fails(self):
        with patch.object(api, "get_episode", side_effect=RuntimeError("stream limit")):
            qualities = api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
        self.assertEqual(qualities, api.QUALITY_FALLBACK)

    def test_falls_back_when_there_is_no_manifest_url(self):
        with patch.object(api, "get_episode", return_value=self._stream(manifest_url="")):
            qualities = api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
        self.assertEqual(qualities, api.QUALITY_FALLBACK)

    def test_result_is_cached_per_episode(self):
        with patch.object(api, "get_episode", return_value=self._stream()) as fetch, \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)):
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")

        self.assertEqual(fetch.call_count, 1, "a repeated lookup should not open another playback session")

    def test_different_episodes_are_not_shared(self):
        with patch.object(api, "get_episode", return_value=self._stream()) as fetch, \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)):
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
            api.get_available_qualities(object(), "G6VQ0P0PN", "ja-JP")

        self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
