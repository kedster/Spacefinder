"""Entirely generated in-memory metadata and audio/video headers."""
import io
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from av_enrichment import extract, measure_mp3


def read(raw, deep=True, size=None):
    return extract(SimpleNamespace(size=len(raw) if size is None else size), raw, deep)


def number(n):
    return n.to_bytes(4, "big")


def synchsafe(n):
    return bytes((n >> shift) & 127 for shift in (21, 14, 7, 0))


def id3(version, *frames):
    length = synchsafe if version == 4 else number
    body = b"".join(name + length(len(value)) + bytes(2) + value for name, value in frames)
    return b"ID3" + bytes((version, 0, 0)) + synchsafe(len(body)) + body


def box(kind, data):
    return number(len(data) + 8) + kind + data


def tag(name, data, fmt=1):
    return box(name, box(b"data", number(fmt) + bytes(4) + data))


def flac(kind, payload):
    info = bytes(10) + ((48000 << 44) | (1 << 41) | (15 << 36) | 96000).to_bytes(8, "big") + bytes(16)
    return b"fLaC" + number(34) + info + number(((128 + kind) << 24) | len(payload)) + payload


class AVTests(unittest.TestCase):
    def test_id3_versions_and_embedded_duration(self):
        for version in (3, 4):
            with self.subTest(version=version):
                raw = id3(version, (b"TIT2", b"\1" + "Étude".encode("utf-16")),
                          (b"TPE1", b"\0Quartet"), (b"TPE2", b"\0Ensemble"), (b"TALB", b"\0Sessions"),
                          (b"TRCK", b"\0004/12"), (b"TPOS", b"\0001/2"), (b"TCON", b"\0Jazz"),
                          (b"COMM", b"\0eng\0" + b"x" * 160), (b"TLEN", b"\00030500"))
                self.assertEqual(read(raw, False), dict(title="Étude", artist="Quartet", album_artist="Ensemble",
                                 album="Sessions", track="4/12", disc="1/2", tags=["Jazz"], genre="Jazz",
                                 description="x" * 160, duration=30.5))

    def test_mp3_complete_frames_and_xing_without_guessing_from_size(self):
        frame = b"\xff\xfb\x90\0" + bytes(413)
        self.assertAlmostEqual(read(frame * 3)["duration"], 3 * 1152 / 44100)
        self.assertNotIn("duration", read(frame * 3, size=10_000_000))
        xing = frame[:36] + b"Xing" + number(1) + number(400) + frame[48:]
        result = read(xing, size=500000)
        self.assertAlmostEqual(result["duration"], 400 * 1152 / 44100)
        self.assertEqual((result["sample_rate"], result["channels"], result["codec"]), (44100, 2, "MP3"))

    def test_stream_across_varying_frame_sizes_id3_and_read_boundaries(self):
        class NoLargeReads(io.BytesIO):
            def read(self, count=-1):
                if not 0 < count <= 128*1024:
                    raise AssertionError("Unexpected unbounded read")
                return super().read(count)
        frame = b"\xff\xfb\x90\0" + bytes(413)
        padded = b"\xff\xfb\xa2\0" + bytes(519)
        tag = id3(3, (b"TIT2", b"\0Music"))
        raw = tag + (frame + padded) * 26_000 + b"TAG" + bytes(125)
        for boundary in (len(tag)+5, 512*1024+3, 8*1024*1024):
            seconds = measure_mp3(NoLargeReads(raw), raw[:boundary], len(raw))
            self.assertAlmostEqual(seconds, 52_000 * 1152 / 44100)
        cancelled = unittest.mock.Mock()
        cancelled.is_set.return_value = True
        self.assertIsNone(measure_mp3(NoLargeReads(raw), raw[:500], len(raw), cancelled))

    def test_incomplete_or_corrupt_mp3_never_gets_a_guessed_duration(self):
        frame = b"\xff\xfb\x90\0" + bytes(413)
        raw = frame * 1024
        for invalid in (raw[:-1], raw+b"x", raw[:417]+b"bad"+raw[420:], raw+b"TAG"):
            self.assertIsNone(measure_mp3(io.BytesIO(invalid), invalid[:32], len(invalid)))
        self.assertIsNone(measure_mp3(io.BytesIO(raw[:-1]), raw[:32], len(raw)))

    def test_wave_chunks_and_declared_size(self):
        def chunk(key, data):
            return key + struct.pack("<I", len(data)) + data + bytes(len(data) % 2)

        fmt = chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16))
        info = chunk(b"LIST", b"INFO" + chunk(b"INAM", b"Demo\0") + chunk(b"IART", b"Group\0")
                     + chunk(b"ITRK", b"3/10\0") + chunk(b"IGNR", b"Rock\0"))
        embedded = chunk(b"id3 ", id3(4, (b"TPOS", b"\0002/3")))
        body = b"WAVE" + fmt + info + embedded + chunk(b"data", bytes(8000))
        raw = chunk(b"RIFF", body)
        self.assertEqual(read(raw[:-7000], size=len(raw)), dict(codec="PCM", channels=1, sample_rate=8000,
                         title="Demo", artist="Group", duration=0.5, disc="2/3", track="3/10", genre="Rock",
                         tags=["Rock"]))
        self.assertNotIn("duration", read(raw[:-7000]))
        shortened = read(raw[:-7000])
        self.assertEqual(shortened["artist"], "Group")
        self.assertEqual(shortened["codec"], "PCM")
        self.assertIn("more bytes", shortened["note"])
        self.assertNotIn("duration", read(raw[:14]))

        body = b"WAVE" + fmt + chunk(b"data", bytes(8000)) + info
        wrong = b"RIFF" + struct.pack("<I", len(body) + 8) + body
        self.assertEqual(read(wrong)["title"], "Demo")
        self.assertEqual(read(wrong)["duration"], .5)
        self.assertNotIn("duration", read(wrong[:-8]))
        damaged = wrong.replace(b"data" + struct.pack("<I", 8000), b"data" + struct.pack("<I", 9000))
        self.assertNotIn("duration", read(damaged))

    def test_flac_comments_and_sample_count(self):
        fields = ["TITLE=Sunrise", "ARTIST=Band", "ALBUMARTIST=Collective", "GENRE=Folk", "DATE=2005",
                  "TRACKNUMBER=8", "DISCNUMBER=1", "KEYWORDS=quiet,folk;Acoustic"]
        comments = bytes(4) + struct.pack("<I", len(fields))
        for field in fields:
            comments += struct.pack("<I", len(field)) + field.encode()
        result = read(flac(4, comments))
        self.assertEqual(result, dict(title="Sunrise", artist="Band", album_artist="Collective",
                         date="2005", genre="Folk", track="8", disc="1", tags=["Folk", "quiet", "Acoustic"],
                         codec="FLAC", channels=2, duration=2, sample_rate=48000))

    def test_ogg_header_packets_cross_pages(self):
        def page(seq, flag, packet, granule=0):
            return b"OggS\0" + bytes([flag]) + struct.pack("<QIII", granule, 1, seq, 0) + bytes([1, len(packet)]) + packet

        for codec, head, prefix, end in (
                ("Vorbis", b"\1vorbis" + bytes(4) + b"\2" + struct.pack("<I", 44100) + bytes(14), b"\3vorbis", 44100),
                ("Opus", b"OpusHead\1\2" + struct.pack("<H", 312) + bytes(7), b"OpusTags", 48312)):
            fields = [b"TITLE=Music", b"GENRE=Funk", b"TRACKNUMBER=9", b"DISCNUMBER=3"]
            comments = prefix + struct.pack("<I", 240) + bytes(240) + struct.pack("<I", len(fields))
            comments += b"".join(struct.pack("<I", len(field)) + field for field in fields)
            raw = page(0, 2, head) + page(1, 0, comments[:255]) + page(2, 1, comments[255:])
            self.assertNotIn("duration", read(raw, size=100000))
            result = read(raw + page(3, 4, bytes(10), end))
            self.assertEqual(result["codec"], codec)
            self.assertEqual(result["title"], "Music")
            self.assertEqual(result["genre"], "Funk")
            self.assertEqual(result["track"], "9")
            self.assertEqual(result["disc"], "3")
            self.assertEqual(result["duration"], 1)

    def test_m4a_and_mp4(self):
        ilst = tag(b"\xa9nam", b"Song") + tag(b"aART", b"Group") + tag(b"\xa9alb", b"Album")
        ilst += tag(b"trkn", struct.pack(">HHHH", 0, 8, 10, 0), 0) + tag(b"disk", struct.pack(">HHH", 0, 1, 2), 0)
        meta = box(b"udta", box(b"meta", bytes(4) + box(b"ilst", ilst)))
        mvhd = box(b"mvhd", bytes(12) + number(1000) + number(71500))
        stsd = box(b"stsd", bytes(4) + number(1) + box(b"mp4a", bytes(28)))
        audio = box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", stsd))))
        ftyp = box(b"ftyp", b"M4A " + bytes(4))
        self.assertEqual(read(ftyp + box(b"moov", mvhd + meta + audio)), dict(
            title="Song", album_artist="Group", track="8/10", disc="1/2", album="Album", duration=71.5, codec="mp4a"))
        track = box(b"tkhd", bytes(76) + number(1920 << 16) + number(1080 << 16))
        movie = box(b"trak", track) + audio.replace(b"mp4a", b"avc1")
        self.assertEqual(read(ftyp + box(b"moov", movie)), dict(width=1920, height=1080, codec="avc1"))

    def test_art_is_optional_and_deep_only(self):
        raw = id3(4, (b"TIT2", b"\3Track"), (b"APIC", b"\0image/png\0\3\0invalid"))
        self.assertEqual(read(raw, False), {"title": "Track"})
        with patch.dict("sys.modules", {"PIL": None}):
            self.assertIn("Pillow", read(raw)["note"])
        self.assertNotIn("cover", read(raw))
        self.assertNotIn("cover", read(id3(3, (b"APIC", b"\0-->\0\3\0https://example.invalid"))))

    def test_each_embedded_cover_becomes_a_small_jpeg(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow unavailable")
        buf = io.BytesIO()
        Image.new("RGB", (500, 350), "red").save(buf, "PNG")
        image = buf.getvalue()
        picture = number(3) + number(9) + b"image/png" + bytes(20) + number(len(image)) + image
        for raw in (id3(4, (b"APIC", b"\0image/png\0\3\0" + image)), flac(6, picture),
                    box(b"ftyp", b"M4A ") + box(b"moov", box(b"meta", bytes(4) + box(b"ilst", tag(b"covr", image, 14))))):
            self.assertNotIn("cover", read(raw, False))
            result = read(raw)
            self.assertTrue(result["cover_source"])
            self.assertLessEqual(len(result["cover"]), 96 * 1024)
            with Image.open(io.BytesIO(result["cover"])) as thumb:
                self.assertEqual(thumb.format, "JPEG")
                self.assertLessEqual(max(thumb.size), 256)

    def test_prefix_limits_and_malformed_headers(self):
        for raw in (b"", b"ID3", b"fLaC", b"ID3\4\0\0\xff\xff\xff\xff",
                    box(b"ftyp", b"isom") + b"\0\0\0\1moov", b"RIFF\0\0\0\0WAVE"):
            self.assertIn("note", read(raw))
        raw = box(b"ftyp", b"isom") + box(b"free", bytes(550000))
        raw += box(b"moov", box(b"meta", bytes(4) + box(b"ilst", tag(b"\xa9nam", b"Later"))))
        self.assertIn("note", read(raw, False))
        self.assertEqual(read(raw, True)["title"], "Later")


if __name__ == "__main__":
    unittest.main()
