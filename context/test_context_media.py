import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock

import context_media as media


class MediaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_image(self, name, fmt, **save_options):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable for synthetic image generation")
        path = self.root / name
        Image.new("RGB", (12, 7), (30, 70, 90)).save(path, fmt, **save_options)
        return path

    def assert_row(self, rows, field, value):
        self.assertTrue(any(r["field"] == field and r["value"] == value for r in rows), rows)
        for observation in rows:
            self.assertTrue(all(isinstance(observation[k], str) for k in ("field", "value", "source")))

    def test_jpeg_dimensions_and_exif(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        exif = Image.Exif()
        exif[270] = "Synthetic caption"
        path = self.make_image("sample.jpg", "JPEG", exif=exif)
        rows = media.extract(path)
        self.assert_row(rows, "image.width", "12")
        self.assert_row(rows, "image.height", "7")
        self.assert_row(rows, "image.frames", "1")
        self.assert_row(rows, "image.exif.ImageDescription", "Synthetic caption")

    def test_gif_counts_frames(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        path = self.make_image("sample.gif", "GIF", save_all=True,
                               append_images=[Image.new("RGB", (12, 7), "red")])
        self.assert_row(media.extract(path), "image.frames", "2")

    def test_mismatched_type_and_missing_pillow(self):
        path = self.make_image("bad.jpg", "PNG")
        with self.assertRaisesRegex(ValueError, "does not match"):
            media.extract(path)
        with mock.patch.object(media, "_pillow", side_effect=RuntimeError("Pillow is not available")):
            with self.assertRaisesRegex(RuntimeError, "Pillow"):
                media.extract(path)

    def test_video_missing_tool_and_bad_signature(self):
        path = self.root / "sample.mp4"
        path.write_bytes(struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0))
        with mock.patch.object(media, "_find_ffprobe", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "ffprobe"):
                media.extract(path)
        path.write_bytes(b"#EXTM3U\nhttps://example.com/file\n")
        with mock.patch.object(media, "_find_ffprobe") as tool:
            with self.assertRaisesRegex(ValueError, "does not match"):
                media.extract(path)
            tool.assert_not_called()

    def test_mp4_scope_and_metadata(self):
        path = self.root / "movie.mp4"
        path.write_bytes(struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0))
        payload = b'{"format":{"format_name":"mov,mp4,m4a,3gp,3g2,mj2","duration":"12.5","tags":{"title":"Synthetic"}},"streams":[{"index":0,"codec_type":"video","width":640,"height":360}]}'
        tool = self.root / "ffprobe.exe"
        with mock.patch.object(media, "_find_ffprobe", return_value=tool), mock.patch.object(media, "_probe_json", return_value=payload) as probe:
            rows = media.extract(path)
        args = probe.call_args.args[0]
        self.assertEqual(args[args.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(args[args.index("-format_whitelist") + 1], "mov")
        self.assertEqual(args[args.index("-enable_drefs") + 1], "0")
        self.assertEqual(args[args.index("-use_absolute_path") + 1], "0")
        self.assertEqual(args[0], str(tool))
        self.assertEqual(args[-1], str(path.resolve()))
        self.assert_row(rows, "video.format.duration", "12.5")
        self.assert_row(rows, "video.format.tag.title", "Synthetic")
        self.assert_row(rows, "video.stream.0.width", "640")

    def test_probe_timeout_and_output_bound(self):
        with mock.patch.object(media, "PROBE_TIMEOUT", 0.05):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                media._probe_json([sys.executable, "-c", "import time; time.sleep(2)"])
        with mock.patch.object(media, "MAX_PROBE_OUTPUT", 100):
            with self.assertRaisesRegex(ValueError, "output limit"):
                media._probe_json([sys.executable, "-c", "print('x'*1000)"])

    def test_configured_ffprobe_rejects_relative_path(self):
        with mock.patch.dict(os.environ, {"SPACEFINDER_FFPROBE": "ffprobe.exe"}):
            with self.assertRaisesRegex(RuntimeError, "absolute"):
                media._find_ffprobe()


if __name__ == "__main__":
    unittest.main()
