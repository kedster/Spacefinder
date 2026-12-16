"""Local, read-only SpaceFinder media metadata; no recognition or model calls."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import subprocess
import threading
from typing import Any

IMAGE_FORMATS = {
    ".jpg": "JPEG", ".jpeg": "JPEG", ".jfif": "JPEG", ".png": "PNG",
    ".gif": "GIF", ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF",
    ".webp": "WEBP",
}
VIDEO_FORMATS = {
    ".mp4": "mov", ".mov": "mov", ".m4v": "mov", ".avi": "avi",
    ".mkv": "matroska", ".webm": "matroska", ".wmv": "asf",
}
EXTENSIONS = set(IMAGE_FORMATS) | set(VIDEO_FORMATS)

MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_IMAGE_PIXELS = 64 * 1024 * 1024
MAX_VIDEO_BYTES = 16 * 1024 * 1024 * 1024
MAX_PROBE_OUTPUT = 1024 * 1024
PROBE_TIMEOUT = 12
MAX_FIELDS = 1024
MAX_VALUE_CHARS = 16384
_ASF_MAGIC = bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c")


def _observation(rows: list[dict[str, str]], field: str, value: Any, source: str,
                 kind: str | None = None) -> None:
    """Keep non-finite numbers and large/binary tags out of the RDF path."""
    if value is None:
        return
    if isinstance(value, bool):
        value, kind = ("true" if value else "false"), kind or "boolean"
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return
        kind, value = kind or ("integer" if isinstance(value, int) else "decimal"), str(value)
    elif isinstance(value, bytes):
        if len(value) > 1024:
            value, kind = str(len(value)), "binaryByteLength"
            field += ".byteLength"
        else:
            value, kind = value.hex(), "hex"
    elif isinstance(value, (tuple, list)):
        if len(value) > 128:
            raise ValueError("media metadata array limit exceeded")
        value, kind = json.dumps([str(v) for v in value], ensure_ascii=True), kind or "array"
    elif not isinstance(value, str):
        # Pillow's rational type is kept exactly, not coerced to an approximate float.
        if hasattr(value, "numerator") and hasattr(value, "denominator"):
            value, kind = f"{value.numerator}/{value.denominator}", kind or "rational"
        else:
            raise ValueError("unsupported media metadata value")
    if len(rows) >= MAX_FIELDS or len(field) > 512 or len(value) > MAX_VALUE_CHARS:
        raise ValueError("media metadata field limit exceeded")
    rows.append(dict(field=field, value=value, source=source, kind=kind or "text"))


def _pillow():
    try:
        from PIL import ExifTags, Image
    except ImportError as exc:
        raise ValueError("Image metadata needs Pillow. Install the SpaceFinder readers and retry.") from exc
    return Image, ExifTags


def _image(path: Path, extension: str) -> list[dict[str, str]]:
    Image, ExifTags = _pillow()
    expected_format = IMAGE_FORMATS[extension]
    rows: list[dict[str, str]] = []
    with Image.open(path, formats=list(set(IMAGE_FORMATS.values()))) as image:
        if image.format != expected_format:
            raise ValueError("Image signature does not match the extension")
        if image.width < 1 or image.height < 1 or image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("Image dimensions exceed the metadata scan limit")
        for name, value in (
            ("format", image.format), ("width", image.width), ("height", image.height),
            ("mode", image.mode), ("frames", getattr(image, "n_frames", 1)),
        ):
            _observation(rows, f"image.{name}", value, "image:container")
        for name in ("duration", "loop", "dpi", "transparency", "icc_profile"):
            if name in image.info:
                _observation(rows, f"image.container.{name}", image.info[name], "image:container")
        for name, value in getattr(image, "text", {}).items():
            _observation(rows, f"image.tag.{name}", value, "image:text")
        exif = image.getexif()
        for tag_id, value in exif.items():
            if tag_id not in (34665, 34853, 40965):
                _observation(rows, f"image.exif.{ExifTags.TAGS.get(tag_id, tag_id)}", value, "image:EXIF:IFD0")
        # The nested tables contain original dates/exposure and GPS coordinate components.
        # Keep original names, sources, and rational precision; do not infer a location.
        nested_exif = exif.get_ifd(34665) if 34665 in exif else {}
        for table_id, title, labels in (
            (34665, "Exif", ExifTags.TAGS),
            (34853, "GPS", ExifTags.GPSTAGS),
            (40965, "Interoperability", ExifTags.TAGS),
        ):
            if table_id == 40965 and table_id not in nested_exif:
                continue
            if table_id != 40965 and table_id not in exif:
                continue
            table = nested_exif if table_id == 34665 else exif.get_ifd(table_id)
            for tag_id, value in table.items():
                if isinstance(value, dict) or tag_id in (34665, 34853, 40965):
                    continue
                name = labels.get(tag_id, tag_id)
                _observation(rows, f"image.exif.{title}.{name}", value, f"image:EXIF:{title}")
    return rows


def _find_ffprobe() -> Path | None:
    """Trust an explicit installed tool or a PATH directory, never the scan folder."""
    name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    configured = os.environ.get("SPACEFINDER_FFPROBE")
    if configured:
        candidate = Path(configured)
        if not candidate.is_absolute():
            raise RuntimeError("SPACEFINDER_FFPROBE must be an absolute local executable path")
        if candidate.name.casefold() != name or str(candidate).startswith(("\\\\", "//")):
            raise RuntimeError(f"SPACEFINDER_FFPROBE must point to a local {name}")
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise RuntimeError("ffprobe configured by SPACEFINDER_FFPROBE was not found or cannot run")
        return candidate.resolve()
    current = Path.cwd().resolve()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        path = Path(directory.strip('"'))
        if not path.is_absolute() or str(path).startswith(("\\\\", "//")) or path.resolve() == current:
            continue
        candidate = path / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    return None


def _video_signature(path: Path, demuxer: str) -> bool:
    with path.open("rb") as file:
        head = file.read(64)
    if demuxer == "mov":
        return len(head) >= 8 and head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip")
    if demuxer == "avi":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI "
    if demuxer == "matroska":
        return head.startswith(bytes.fromhex("1a45dfa3"))
    if demuxer == "asf":
        return head.startswith(_ASF_MAGIC)
    return False


def _probe_json(args: list[str]) -> bytes:
    output = bytearray()
    exceeded = threading.Event()
    with subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        shell=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as proc:
        def consume() -> None:
            assert proc.stdout is not None
            while chunk := proc.stdout.read(8192):
                if len(output) + len(chunk) > MAX_PROBE_OUTPUT:
                    exceeded.set()
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    return
                output.extend(chunk)
        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        try:
            status = proc.wait(PROBE_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            reader.join(1)
            raise RuntimeError("ffprobe timed out during local metadata read") from exc
        reader.join(1)
        if reader.is_alive():
            raise RuntimeError("ffprobe output did not close")
        if exceeded.is_set():
            raise ValueError("ffprobe metadata output limit exceeded")
        if status:
            raise ValueError("ffprobe could not read the video metadata; file may be damaged or unsupported")
    return bytes(output)


def _video(path: Path, extension: str) -> list[dict[str, str]]:
    demuxer = VIDEO_FORMATS[extension]
    if not _video_signature(path, demuxer):
        raise ValueError("Video signature does not match the extension")
    ffprobe = _find_ffprobe()
    if ffprobe is None:
        raise RuntimeError("Video metadata requires local ffprobe; set SPACEFINDER_FFPROBE if bundled")
    # Require a directly recognized container; no playlist/concat/network protocols.
    args = [
        str(ffprobe), "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", demuxer,
        "-f", demuxer, "-probesize", "4194304", "-analyzeduration", "3000000",
    ]
    if demuxer == "mov":
        args += ["-enable_drefs", "0", "-use_absolute_path", "0"]
    args += [
        "-show_entries",
        "format=format_name,duration,start_time,bit_rate,size,nb_streams:format_tags:"
        "stream=index,codec_name,codec_type,profile,width,height,duration,bit_rate,nb_frames,"
        "r_frame_rate,avg_frame_rate,sample_rate,channels,channel_layout,pix_fmt,color_space,color_range:stream_tags",
        "-of", "json", "-i", str(path),
    ]
    try:
        doc = json.loads(_probe_json(args))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("ffprobe returned unreadable metadata") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("format"), dict):
        raise ValueError("ffprobe returned no video container metadata")
    streams = doc.get("streams") or []
    if not isinstance(streams, list) or len(streams) > 128:
        raise ValueError("ffprobe media stream limit exceeded")
    rows: list[dict[str, str]] = []

    def add(items: dict, prefix: str, source: str, allowed: set[str]) -> None:
        if not isinstance(items, dict):
            raise ValueError("ffprobe returned unexpected stream metadata")
        for name, value in items.items():
            if name == "tags":
                if not isinstance(value, dict):
                    raise ValueError("ffprobe returned unexpected tags")
                for tag, text in value.items():
                    _observation(rows, f"{prefix}.tag.{tag}", text, source)
            elif name in allowed:
                _observation(rows, f"{prefix}.{name}", value, source)

    add(doc["format"], "video.format", "ffprobe:container",
        {"format_name", "duration", "start_time", "bit_rate", "size", "nb_streams"})
    for i, stream in enumerate(streams):
        add(stream, f"video.stream.{i}", f"ffprobe:stream:{i}",
            {"index", "codec_name", "codec_type", "profile", "width", "height", "duration",
             "bit_rate", "nb_frames", "r_frame_rate", "avg_frame_rate", "sample_rate",
             "channels", "channel_layout", "pix_fmt", "color_space", "color_range"})
    return rows


def extract(path: Path) -> list[dict[str, str]]:
    """Read media metadata without storing full content or executing media payloads."""
    path = Path(path)
    extension = path.suffix.lower()
    if extension not in EXTENSIONS:
        raise ValueError(f"Unsupported media extension {extension or '(none)'}")
    if path.is_symlink():
        raise ValueError("Media link must be resolved within the authorized scan root first")
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("Media metadata requires a regular file")
    size = path.stat().st_size
    limit = MAX_IMAGE_BYTES if extension in IMAGE_FORMATS else MAX_VIDEO_BYTES
    if not 0 < size <= limit:
        raise ValueError("Media file is empty or exceeds the metadata scan size limit")
    return _image(path, extension) if extension in IMAGE_FORMATS else _video(path, extension)
