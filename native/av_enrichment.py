"""Offline AV metadata from an already authorized, bounded byte prefix."""
import base64
import io
import re


class _Incomplete(ValueError):
    pass


def _number(data, offset, size=4, order="big"):
    if offset < 0 or offset + size > len(data):
        raise _Incomplete
    return int.from_bytes(data[offset:offset + size], order)


def _text(out, key, raw, encoding="utf-8"):
    try:
        value = raw[:4096].decode(encoding)
    except UnicodeError:
        return
    if key == "genre":
        _text(out, "tags", raw, encoding)
    if key == "tags":
        for tag in re.split(r"[,;\0]", value):
            tag = " ".join(tag.split())
            if tag and tag.isprintable() and len(tag) <= 80:
                tags = out.setdefault(key, [])
                if len(tags) < 32 and tag.casefold() not in {v.casefold() for v in tags}:
                    tags.append(tag)
    else:
        value = " ".join(value.split("\0", 1)[0].split())
        if value and value.isprintable():
            out.setdefault(key, value[:800 if key == "description" else 200])


def _cover(out, raw, source):
    if "cover" in out or "note" in out:
        return
    try:
        from PIL import Image
        if len(raw) > 4 * 1024 * 1024:
            raise _Incomplete
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as image:
            if image.width * image.height > 8_000_000 or max(image.size) > 8192:
                raise _Incomplete
            image.thumbnail((256, 256))
            thumb = image.convert("RGB")
            thumb.info.clear()
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=80)
            if buf.tell() > 96 * 1024:
                raise _Incomplete
            out.update(cover=buf.getvalue(), cover_source=source)
    except ImportError:
        out["note"] = "Embedded artwork requires Pillow."
    except Exception:
        out["note"] = "Embedded artwork is invalid, unsupported or too large."


def _synchsafe(raw):
    if len(raw) != 4 or max(raw) > 127:
        raise _Incomplete
    return sum(b << (21 - 7 * i) for i, b in enumerate(raw))


def _after_description(raw, encoding):
    step = 2 if encoding.startswith("utf-16") else 1
    for i in range(0, min(4096, len(raw)), step):
        if raw[i:i + step] == bytes(step):
            return raw[i + step:]
    raise _Incomplete


_ID3 = {b"TIT2": "title", b"TPE1": "artist", b"TALB": "album", b"TDRC": "date",
        b"TYER": "date", b"TCON": "genre", b"TPE2": "album_artist", b"TCOM": "composer",
        b"TRCK": "track", b"TPOS": "disc"}


def _id3(out, raw, deep):
    if len(raw) < 10 or raw[3] not in (3, 4):
        raise _Incomplete
    v4 = raw[3] == 4
    end = 10 + _synchsafe(raw[6:10])
    body = raw[10:end]
    if not v4 and raw[5] & 0x80:
        body = body.replace(b"\xff\0", b"\xff")
    pos = 0
    if raw[5] & 0x40:
        pos = _synchsafe(body[:4]) if v4 else 4 + _number(body, 0)
    for _ in range(256):
        if pos == len(body) or body[pos:pos + 1] == b"\0":
            break
        if pos + 10 > len(body):
            raise _Incomplete
        name = body[pos:pos + 4]
        size = _synchsafe(body[pos + 4:pos + 8]) if v4 else _number(body, pos + 4)
        flags = body[pos + 9]
        pos += 10 + size
        if pos > len(body):
            raise _Incomplete
        if size < 2 or flags & (0xFD if v4 else 0xFF):
            continue  # no compressed, encrypted or grouped frames
        data = body[pos - size:pos]
        if v4 and (flags & 2 or raw[5] & 0x80):
            data = data.replace(b"\xff\0", b"\xff")
        if data[0] > 3:
            continue
        encoding = ("latin-1", "utf-16", "utf-16-be", "utf-8")[data[0]]
        if name in _ID3:
            _text(out, _ID3[name], data[1:], encoding)
        elif name == b"TLEN":
            length = data[1:65].decode(encoding).strip("\0 ")
            if length.isdecimal():
                out["duration"] = int(length) / 1000
        elif name == b"COMM":
            _text(out, "description", _after_description(data[4:], encoding), encoding)
        elif name == b"APIC" and deep:
            mime, _, picture = data[1:].partition(b"\0")
            if mime != b"-->" and picture and picture[0] in (0, 3):
                _cover(out, _after_description(picture[1:], encoding), "ID3 APIC")
    if end > len(raw):
        raise _Incomplete
    return end + (10 if v4 and raw[5] & 0x10 else 0)


def _frame_duration(prefix, length, stream=None, cancel=None):
    """Measure contiguous Layer III frames. The stream starts just after prefix."""
    if len(prefix) < 4 or prefix[0] != 255 or prefix[1] & 0xe6 != 0xe2:
        return None
    version, rate = prefix[1] >> 3 & 3, prefix[2] >> 2 & 3
    if version == 1 or rate == 3:
        return None
    frequency = (44100, 48000, 32000)[rate] // (1 if version == 3 else 2 if version == 2 else 4)
    rates = ((0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
             if version == 3 else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
    factor = 144000 if version == 3 else 72000
    data = prefix
    pos = frames = 0
    while length:
        if cancel is not None and frames % 256 == 0 and cancel.is_set():
            return None
        # Keep the current frame in memory across read boundaries. Even the
        # largest standard Layer III frame is smaller than this lookahead.
        if len(data) - pos < min(length, 2048):
            if stream is None:
                return None
            leftover = bytes(data[pos:])
            count = min(128 * 1024, length - len(leftover))
            chunk = stream.read(count)
            if len(chunk) != count:
                return None
            data, pos = leftover + chunk, 0
        if length == 128 and data[pos:pos+3] == b"TAG":
            break
        if length < 4 or data[pos] != 255 or data[pos+1] & 0xfe != prefix[1] & 0xfe:
            return None
        b = data[pos+2]
        if b >> 2 & 3 != rate or b >> 4 in (0, 15):
            return None
        size = factor * rates[b >> 4] // frequency + ((b >> 1) & 1)
        if size > length:
            return None
        frames += 1
        pos += size
        length -= size
    return frames * (1152 if version == 3 else 576) / frequency if frames else None


def measure_mp3(stream, prefix, file_size, cancel=None):
    """Continue a bounded metadata read using only the caller's verified handle."""
    offset = 0
    if prefix.startswith(b"ID3"):
        if len(prefix) < 10 or prefix[3] not in (3, 4):
            return None
        offset = 10 + _synchsafe(prefix[6:10])
        if prefix[3] == 4 and prefix[5] & 0x10:
            offset += 10
    if offset + 4 > len(prefix) or len(prefix) > file_size:
        return None
    stream.seek(len(prefix))
    return _frame_duration(memoryview(prefix)[offset:], file_size-offset, stream, cancel)


def _mpeg(out, data, complete):
    if len(data) < 4 or data[0] != 0xff or data[1] & 0xe6 != 0xe2:
        return
    version, rate = data[1] >> 3 & 3, data[2] >> 2 & 3
    if version == 1 or rate == 3 or data[2] >> 4 in (0, 15):
        return
    frequency = (44100, 48000, 32000)[rate] // (1 if version == 3 else 2 if version == 2 else 4)
    mono = data[3] >> 6 == 3
    offset = (4 if data[1] & 1 else 6) + ((17 if mono else 32) if version == 3 else (9 if mono else 17))
    if data[offset:offset + 4] in (b"Xing", b"Info") and _number(data, offset + 4) & 1:
        frames = _number(data, offset + 8)
        out["duration"] = frames * (1152 if version == 3 else 576) / frequency
    elif data[36:40] == b"VBRI":
        out["duration"] = _number(data, 50) * (1152 if version == 3 else 576) / frequency
    elif complete and "duration" not in out:
        measured = _frame_duration(data, len(data))
        if measured:
            out["duration"] = measured
    out.update(codec="MP3", sample_rate=frequency, channels=1 if mono else 2)


_RIFF = {b"INAM": "title", b"IART": "artist", b"IPRD": "album", b"ICMT": "description",
         b"ICRD": "date", b"IGNR": "genre", b"IKEY": "tags", b"ITRK": "track", b"IPRT": "track"}


def _chunks(data):
    pos = 0
    for _ in range(256):
        if pos == len(data):
            return
        name = data[pos:pos + 4]
        size = _number(data, pos + 4, order="little")
        pos += 8
        if pos + size > len(data) and name != b"data":
            raise _Incomplete
        yield name, data[pos:pos + size], size
        pos += size + (size & 1)
        if pos >= len(data):
            return


def _wave(out, raw, file_size, deep):
    end = _number(raw, 4, order="little") + 8
    # Some encoders include the eight-byte RIFF header in the payload size.
    # Only accept this when the complete file is present and every padded
    # chunk fits exactly. Never infer missing samples from a truncated stream.
    if end == file_size + 8 and len(raw) == file_size:
        try:
            lengths = [8 + n + (n & 1) for _, _, n in _chunks(raw[12:])]
            if sum(lengths) == file_size - 12:
                end = file_size
        except _Incomplete:
            pass
    inconsistent = end > file_size
    if inconsistent:
        out["note"] = "WAV header declares more bytes than the file contains. Duration unverified."
        end = file_size
    rate = alignment = None
    at = 12
    for name, data, size in _chunks(raw[12:end]):
        at += 8 + size + (size & 1)
        if name == b"data" and inconsistent:
            # The sample count cannot be trusted. Keep independently parsed headers.
            return
        if at > end:
            raise _Incomplete
        if name == b"fmt ":
            kind = _number(data, 0, 2, "little")
            if kind not in (1, 3, 6, 7):
                out["note"] = f"WAV encoding {kind} is unsupported. Checking for embedded tags."
                continue
            rate = _number(data, 4, 4, "little")
            alignment = _number(data, 12, 2, "little")
            channels = _number(data, 2, 2, "little")
            if not rate or not alignment or not channels or len(data) < 16:
                raise _Incomplete
            out.update(codec={1: "PCM", 3: "IEEE float", 6: "A-law", 7: "μ-law"}[kind],
                       sample_rate=rate, channels=channels)
        elif name == b"data" and rate:
            if size % alignment:
                raise _Incomplete
            out["duration"] = size / (alignment * rate)
            if _number(raw, 4, order="little") == file_size:
                out["duration_source"] = "WAV sample frames · verified chunk boundaries"
        elif name == b"LIST" and data.startswith(b"INFO"):
            for key, text, _ in _chunks(data[4:]):
                if key in _RIFF:
                    _text(out, _RIFF[key], text, "cp1252")
        elif name.lower() == b"id3 " and data.startswith(b"ID3"):
            embedded = {}
            _id3(embedded, data, deep)
            for key, value in embedded.items():
                out.setdefault(key, value)


_VORBIS = {"TITLE": "title", "ARTIST": "artist", "ALBUM": "album", "DATE": "date",
           "COMMENT": "description", "DESCRIPTION": "description", "GENRE": "genre",
           "KEYWORDS": "tags", "ALBUMARTIST": "album_artist", "COMPOSER": "composer",
           "TRACKNUMBER": "track", "DISCNUMBER": "disc", "ALBUM ARTIST": "album_artist"}


def _picture(out, data, source):
    if _number(data, 0) not in (0, 3):
        return
    at = 8 + _number(data, 4)
    at += 20 + _number(data, at)
    length = _number(data, at)
    if at + 4 + length != len(data):
        raise _Incomplete
    _cover(out, data[at + 4:], source)


def _comments(out, data, deep):
    at = 4 + _number(data, 0, order="little")
    count = _number(data, at, order="little")
    at += 4
    for _ in range(min(count, 256)):
        length = _number(data, at, order="little")
        at += length + 4
        if at > len(data):
            raise _Incomplete
        name, _, value = data[at - length:at].partition(b"=")
        name = name[:64].decode("ascii").upper()
        if name in _VORBIS:
            _text(out, _VORBIS[name], value)
        elif name == "METADATA_BLOCK_PICTURE" and deep and "cover" not in out:
            _picture(out, base64.b64decode(value, validate=True), "Vorbis picture")


def _flac(out, raw, deep):
    pos = 4
    for i in range(256):
        size = _number(raw, pos + 1, 3)
        kind = raw[pos] & 127
        last = raw[pos] & 128
        pos += 4 + size
        if pos > len(raw) or (not i and (kind != 0 or size != 34)):
            raise _Incomplete
        data = raw[pos - size:pos]
        if kind == 0:
            info = _number(data, 10, 8)
            rate, samples = info >> 44, info & ((1 << 36) - 1)
            if not rate:
                raise _Incomplete
            out.update(codec="FLAC", sample_rate=rate, channels=1 + (info >> 41 & 7))
            if samples:
                out["duration"] = samples / rate
        elif kind == 4:
            _comments(out, data, deep)
        elif kind == 6 and deep:
            _picture(out, data, "FLAC picture")
        if last:
            return
    raise _Incomplete


def _ogg(out, raw, deep, complete):
    """Reassemble two header packets, including comments spanning pages."""
    pos = skip = packets = 0
    pending = bytearray()
    serial = raw[14:18]
    for seq in range(512):
        if pos + 27 > len(raw):
            if packets < 2:
                raise _Incomplete
            return
        page = raw[pos:pos + 27]
        if (page[:5] != b"OggS\0" or page[14:18] != serial
                or _number(page, 18, order="little") != seq
                or (packets < 2 and bool(page[5] & 1) != bool(pending))):
            raise _Incomplete
        pos += 27
        sizes = raw[pos:pos + page[26]]
        pos += page[26]
        if pos + sum(sizes) > len(raw):
            if packets < 2:
                raise _Incomplete
            return
        for size in sizes:
            if packets < 2:
                pending.extend(raw[pos:pos + size])
                if size < 255:
                    packet = bytes(pending)
                    pending.clear()
                    if packets == 0:
                        if packet.startswith(b"OpusHead") and len(packet) >= 19 and packet[9]:
                            skip = _number(packet, 10, 2, "little")
                            out.update(codec="Opus", channels=packet[9], sample_rate=48000)
                        elif packet.startswith(b"\1vorbis") and len(packet) >= 30 and packet[11]:
                            rate = _number(packet, 12, order="little")
                            if not rate:
                                raise _Incomplete
                            out.update(codec="Vorbis", channels=packet[11], sample_rate=rate)
                        else:
                            raise _Incomplete
                    else:
                        prefix = b"OpusTags" if out["codec"] == "Opus" else b"\3vorbis"
                        if not packet.startswith(prefix):
                            raise _Incomplete
                        _comments(out, packet[len(prefix):], deep)
                    packets += 1
            pos += size
        if packets == 2 and not complete:
            return
        if page[5] & 4:
            end = _number(page, 6, 8, "little")
            if packets == 2 and complete and pos == len(raw) and skip < end < 1 << 63:
                out["duration"] = (end - skip) / out["sample_rate"]
            return


_ITUNES = {b"\xa9nam": "title", b"\xa9ART": "artist", b"\xa9alb": "album",
           b"aART": "album_artist", b"\xa9day": "date", b"\xa9gen": "genre", b"\xa9wrt": "composer",
           b"\xa9cmt": "description", b"desc": "description", b"keyw": "tags"}


def _boxes(data):
    at = 0
    for _ in range(512):
        if at == len(data):
            return
        size, kind = _number(data, at), data[at + 4:at + 8]
        header = 16 if size == 1 else 8
        if size == 1:
            size = _number(data, at + 8, 8)
        elif not size:
            size = len(data) - at
        if size < header or at + size > len(data):
            raise _Incomplete
        if kind not in (b"mdat", b"free", b"skip"):
            yield kind, data[at + header:at + size]
        at += size


def _movie(out, data, deep, parent=b"moov"):
    children = {b"moov": (b"trak", b"udta", b"meta"), b"trak": (b"mdia",),
                b"mdia": (b"minf",), b"minf": (b"stbl",), b"udta": (b"meta",)}
    for kind, body in _boxes(data[4:] if parent == b"meta" else data):
        if kind in children.get(parent, ()):
            _movie(out, body, deep, kind)
        elif kind == b"mvhd" and parent == b"moov":
            version = _number(body, 0, 1)
            if version > 1:
                raise _Incomplete
            offset, size = (20, 8) if version else (12, 4)
            units = _number(body, offset)
            ticks = _number(body, offset + 4, size)
            if units and ticks != (1 << (size * 8)) - 1:
                out["duration"] = ticks / units
        elif kind == b"tkhd" and parent == b"trak":
            if len(body) in (84, 96):
                w, h = _number(body, len(body) - 8) >> 16, _number(body, len(body) - 4) >> 16
                if w and h and w * h > out.get("width", 0) * out.get("height", 0):
                    out.update(width=w, height=h)
        elif kind == b"stsd" and parent == b"stbl" and _number(body, 4):
            for code, _ in _boxes(body[8:]):
                if code in (b"avc1", b"hvc1", b"hev1", b"vp09", b"av01", b"mp4v"):
                    out["codec"] = code.decode("ascii")
                elif code in (b"mp4a", b"alac", b"ac-3", b"Opus"):
                    out.setdefault("codec", code.decode("ascii"))
                break
        elif kind == b"ilst" and parent == b"meta":
            for tag, item in _boxes(body):
                if tag not in _ITUNES and tag not in (b"covr", b"trkn", b"disk"):
                    continue
                for name, value in _boxes(item):
                    if name != b"data":
                        continue
                    fmt = _number(value, 0)
                    if tag in (b"trkn", b"disk"):
                        number, total = _number(value, 10, 2), _number(value, 12, 2)
                        if number:
                            out["track" if tag == b"trkn" else "disc"] = str(number) + (f"/{total}" if total else "")
                    elif tag == b"covr":
                        if deep and fmt in (13, 14):
                            _cover(out, value[8:], "MP4 covr")
                    elif fmt in (1, 2):
                        _text(out, _ITUNES[tag], value[8:], "utf-8" if fmt == 1 else "utf-16-be")


def extract(row, raw: bytes, deep: bool) -> dict:
    """Read available embedded metadata. Only the deep pass decodes artwork."""
    raw = raw[:8 * 1024 * 1024 if deep else 512 * 1024]
    out = {}
    try:
        if raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
            _wave(out, raw, getattr(row, "size", len(raw)), deep)
        elif raw.startswith(b"fLaC"):
            _flac(out, raw, deep)
        elif raw.startswith(b"OggS"):
            _ogg(out, raw, deep, getattr(row, "size", None) == len(raw))
        elif raw[4:8] == b"ftyp":
            for kind, body in _boxes(raw):
                if kind == b"moov":
                    _movie(out, body, deep)
                    break
        else:
            offset = _id3(out, raw, deep) if raw.startswith(b"ID3") else 0
            _mpeg(out, raw[offset:], getattr(row, "size", None) == len(raw))
    except (ValueError, OverflowError):
        out.setdefault("note", "Metadata is incomplete, unsupported or outside the read limit.")
    return out or {"note": "No supported embedded audio or video metadata in this sample."}
