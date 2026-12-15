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


class _FakeResponse:
    def __init__(self, status_code, text="", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data if json_data is not None else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._json


class _FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)

    def do_request(self, method, url, headers=None, **kwargs):
        if self._responses:
            return self._responses.pop(0)
        return _FakeResponse(500, "")


def _stream_limit_responses(count):
    return [_FakeResponse(403, '{"error": "KAT-3002"}') for _ in range(count)]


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

    def _stream(self, manifest_url="https://example.test/manifest.mpd", token=""):
        return PlaybackStream(manifest_url=manifest_url, token=token)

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

    def test_playback_session_is_released_after_the_lookup(self):
        released = []

        def fake_delete(client, content_id, token):
            released.append((content_id, token))
            return True

        with patch.object(api, "get_episode", return_value=self._stream(token="tok-123")), \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)), \
                patch.object(api, "delete_stream", side_effect=fake_delete):
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")

        self.assertEqual(released, [("G6VQ0P0PM", "tok-123")],
                         "the metadata lookup must give its playback slot back")

    def test_playback_session_is_released_even_when_the_manifest_fails(self):
        released = []

        def fake_delete(client, content_id, token):
            released.append((content_id, token))
            return True

        with patch.object(api, "get_episode", return_value=self._stream(token="tok-456")), \
                patch.object(mpd, "parse_manifest", side_effect=RuntimeError("manifest exploded")), \
                patch.object(api, "delete_stream", side_effect=fake_delete):
            qualities = api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")

        self.assertEqual(qualities, api.QUALITY_FALLBACK)
        self.assertEqual(released, [("G6VQ0P0PM", "tok-456")])

    def test_lookup_does_not_purge_other_streams(self):
        with patch.object(api, "get_episode", return_value=self._stream()) as fetch, \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)):
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")

        _, kwargs = fetch.call_args
        self.assertIs(kwargs.get("purge_on_stream_limit"), False,
                      "a metadata lookup must not purge active streams")

    def test_discarded_web_session_is_released_when_falling_back_to_android(self):
        # Web answers with a token but no manifest URL, so it is discarded and the
        # Android TV service is used instead. The web session must not be left open.
        client = _FakeClient([
            _FakeResponse(200, json_data={
                "token": "web-token",
                "subtitles": {"en-US": {"url": "https://cdn.test/en.ass", "language": "en-US"}},
            }),
            _FakeResponse(200, json_data={"url": "https://cdn.test/manifest.mpd", "token": "android-token"}),
        ])
        with patch.object(api, "delete_stream") as release, \
                patch.object(api, "purge_orphan_streams"):
            stream = api.get_episode(client, "G6VQ0P0PM", purge_on_stream_limit=False)

        # What the downloader gets must not change: the Android stream, with the
        # web subtitles merged in exactly as before.
        self.assertEqual(stream.token, "android-token", "the returned stream must stay the Android one")
        self.assertEqual(stream.manifest_url, "https://cdn.test/manifest.mpd")
        self.assertIn("en-US", stream.subtitles, "web subtitles must still be merged onto the returned stream")
        release.assert_called_once_with(client, "G6VQ0P0PM", "web-token")

    def test_a_usable_web_stream_is_not_released_by_get_episode(self):
        client = _FakeClient([
            _FakeResponse(200, json_data={"url": "https://cdn.test/web.mpd", "token": "web-token"}),
        ])
        with patch.object(api, "delete_stream") as release, \
                patch.object(api, "purge_orphan_streams"):
            stream = api.get_episode(client, "G6VQ0P0PM", purge_on_stream_limit=False)

        self.assertEqual(stream.token, "web-token")
        release.assert_not_called()

    def test_stream_limit_purge_is_opt_out_for_playback_fetches(self):
        client = _FakeClient(_stream_limit_responses(2))
        with patch.object(api, "purge_orphan_streams") as purge, \
                patch.object(api.time, "sleep"):
            with self.assertRaises(Exception) as raised:
                api.get_episode(client, "G6VQ0P0PM", purge_on_stream_limit=False)
        self.assertNotIsInstance(raised.exception, TypeError,
                                 "get_episode must accept purge_on_stream_limit")
        purge.assert_not_called()

    def test_stream_limit_purge_still_runs_by_default(self):
        client = _FakeClient(_stream_limit_responses(2))
        with patch.object(api, "purge_orphan_streams") as purge, \
                patch.object(api.time, "sleep"):
            with self.assertRaises(Exception):
                api.get_episode(client, "G6VQ0P0PM")
        purge.assert_called()

    def test_different_episodes_are_not_shared(self):
        with patch.object(api, "get_episode", return_value=self._stream()) as fetch, \
                patch.object(mpd, "parse_manifest", return_value=ET.fromstring(VIDEO_MANIFEST)):
            api.get_available_qualities(object(), "G6VQ0P0PM", "ja-JP")
            api.get_available_qualities(object(), "G6VQ0P0PN", "ja-JP")

        self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
