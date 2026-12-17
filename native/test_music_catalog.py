"""No network or real music. Exercise the approval boundary, signal match and enrichment."""
import json
import random
import threading
import unittest
from unittest.mock import patch

import music_catalog as mc


class Catalog(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.pulse = random.Random(17).choices(range(100, 10000), k=12000)
        self.track = dict(id=123, title="Blue", artist={"name": "Test Band"},
                          album=dict(id=5, title="Sea"), track_position=3,
                          preview="https://cdnt-preview.dzcdn.net/preview")
        self.album = dict(id=5, title="Sea", artist={"name": "Test Band"}, record_type="album",
                          release_date="2025-12-31", genres={"data": [{"name": "Rock"}]})
        self.query = ("Test Band", "Blue", "")

    def response(self, url, limit, stop):
        if url.startswith("https://api.deezer.com/search?"):
            value = dict(data=[self.track])
        elif url == "https://api.deezer.com/track/123":
            value = self.track
        elif url == "https://api.deezer.com/album/5":
            value = self.album
        elif url == "https://cdnt-preview.dzcdn.net/preview":
            return b"sample"
        else:
            raise AssertionError(url)
        return json.dumps(value).encode()

    def run_match(self, query, clip, **existing):
        fields = {"duration": 120, "genre": "Original", "cover": b"local"}
        fields.update(existing)
        with patch.object(mc, "fetch", side_effect=self.response), \
                patch.object(mc, "local_audio", return_value=self.pulse), \
                patch.object(mc, "envelope", return_value=clip):
            mc.match(None, fields, query, (), self.stop)
        return fields

    def test_offset_and_gain_invariant_match_preserves_existing_fields(self):
        fields = self.run_match(self.query, [2*x for x in self.pulse[153:6153]])
        self.assertEqual(fields["artist"], "Test Band")
        self.assertEqual(fields["track"], "3")
        self.assertEqual(fields["genre"], "Original")
        self.assertEqual(fields["cover"], b"local")
        self.assertEqual(fields["date"], "2025-12-31")
        self.assertTrue(fields["catalog_source"].endswith("/123"))

    def test_wrong_audio_silence_and_wrong_version(self):
        other = random.Random(56).choices(range(100, 10000), k=6000)
        for clip in [other, [0]*6000, self.pulse[:100]]:
            self.assertNotIn("album", self.run_match(self.query, clip))
        fields = self.run_match(("Test Band", "Blue (Live)", ""), self.pulse[:6000])
        self.assertNotIn("album", fields)
        self.assertIn("No matching", fields["catalog_note"])

    def test_reversed_credit_requires_audio_proof_and_keeps_raw_tags(self):
        query = ("Blue", "Test Band", "")
        for clip in [self.pulse[800:6800], [0]*6000]:
            fields = self.run_match(query, clip, artist="Blue", title="Test Band")
            if any(clip):
                self.assertEqual(fields["artist"], "Test Band")
                self.assertEqual(fields["embedded_artist"], "Blue")
                self.assertEqual(fields["embedded_title"], "Test Band")
            else:
                self.assertEqual(fields["artist"], "Blue")
                self.assertNotIn("embedded_artist", fields)

    def test_block_paths_links_redirects_and_bad_preview_hosts(self):
        with patch.object(mc, "fetch") as request:
            for query in [(r"C:\User", "Blue", ""), ("Band", "me@example.com", ""),
                          ("Band", "Blue", "https://example.org")]:
                mc.match(None, {}, query, (), self.stop)
            request.assert_not_called()
        self.assertIsNone(mc.NoRedirect().redirect_request(None))
        self.track["preview"] = "https://cdnt-preview.dzcdn.net.example.org/file"
        self.assertNotIn("album", self.run_match(self.query, self.pulse[:3000]))

    def test_video_matches_version_and_duration_without_fake_album(self):
        details = dict(title="Test Band - Blue (Live)", author="Test Band",
                       lengthSeconds="305", videoId="01234567890")
        data = json.dumps(dict(videoDetails=details, playerMicroformatRenderer={"publishDate": "2021-01-01"}))
        for seconds in [305, 202]:
            fields = dict(duration=seconds, cover=b"local")
            with patch.object(mc, "fetch", return_value=data.encode()):
                mc.video(fields, "Test Band", "Blue (Live)", "01234567890", self.stop)
            self.assertEqual("date" in fields, seconds == 305)
            self.assertNotIn("album", fields)
            self.assertNotIn("track", fields)

    def test_stale_source_aborts_before_network(self):
        with patch.object(mc, "fetch") as request, patch.object(mc.media_models, "_source", side_effect=OSError):
            fields = {"artist": "Test Band"}
            mc.lookup(None, fields, self.query, (), self.stop)
            request.assert_not_called()
            self.assertNotIn("album", fields)
            self.assertIn("catalog_note", fields)
