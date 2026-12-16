"""In-memory media fields for Scan and tag. No source paths or external readers."""
from collections import Counter
import codecs
from io import BytesIO
import re
import struct
import zipfile

import office_metadata as office


_IMAGES = {"jpg":"JPEG", "jpeg":"JPEG", "jpe":"JPEG", "png":"PNG", "webp":"WEBP",
           "gif":"GIF", "bmp":"BMP", "tif":"TIFF", "tiff":"TIFF"}
IMAGE_EXTENSIONS = frozenset(_IMAGES)
OFFICE_EXTENSIONS = frozenset(ext[1:] for ext in (*office.OOXML, *office.OD))
TEXT_EXTENSIONS = frozenset({"txt", "md", "markdown", "mdown", "rst"})
ARCHIVE_EXTENSIONS = frozenset({"zip"})
EXTENSIONS = IMAGE_EXTENSIONS | OFFICE_EXTENSIONS | TEXT_EXTENSIONS | ARCHIVE_EXTENSIONS
_MAX_BYTES = 32 * 1024 * 1024
_MAX_PIXELS = 24_000_000


def _clean(value, limit=512):
    if isinstance(value, bytes):
        value = value[:4096].decode("utf-8", "replace")
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in value[:4096]).split())[:limit].strip()


def _add(result, key, value):
    if isinstance(value, (list, tuple)):
        for item in value[:32]:
            _add(result, key, item)
        return
    value = _clean(value, 4096 if key == "tags" else 512)
    if not value:
        return
    if key != "tags":
        result.setdefault(key, value)
        return
    tags = result.get("tags", [])
    seen = {tag.casefold() for tag in tags}
    for tag in re.split("[,;|]", value.strip("[]")):
        if len(tags) == 32:
            break
        tag = tag.strip().strip("'\"").strip()
        if 0 < len(tag) <= 80 and tag.casefold() not in seen:
            tags.append(tag)
            seen.add(tag.casefold())
    if tags:
        result["tags"] = tags


def _text(raw, ext):
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    text = codecs.getincrementaldecoder(encoding)().decode(raw[:65536], final=len(raw)<65536)
    if "\0" in text:
        raise ValueError("binary")
    result = {"format":ext.upper()}
    lines = text.lstrip().splitlines()[:256]
    keys = {"title":"title", "author":"author", "creator":"author", "description":"description",
            "summary":"description", "date":"date", "tags":"tags", "keywords":"tags"}
    marker = lines[0].strip() if lines and lines[0].strip() in ("---", "+++") else None
    start, end = 0, len(lines)
    if marker:
        start = 1
        end = next((i for i in range(1,len(lines)) if lines[i].strip() == marker), None)
        if end is None:
            return dict(result, note="Incomplete or oversized front matter.")
    previous = None
    for line in lines[start:end]:
        if marker and previous == "tags" and line.lstrip().startswith("- "):
            _add(result, "tags", line.lstrip()[2:])
            continue
        match = re.fullmatch(r"([A-Za-z]{1,24})\s*[:=](.*)", line)
        if not match:
            previous = None
            if marker:
                continue
            break
        previous = keys.get(match[1].lower())
        if previous:
            _add(result, previous, match[2].strip().strip("'\""))
    if ext in ("md", "mdown", "markdown"):
        for line in lines[end+1 if marker else 0:]:
            if line.startswith("# "):
                _add(result, "title", line[2:])
                break
    return result


def _photo_fields(image, result):
    from PIL import IptcImagePlugin
    exif = image.getexif()
    # Allowlist individual fields. Never enumerate GPS, MakerNote or XMP.
    for tag, name in ((40091,"title"), (40093,"author"), (40094,"tags")):
        raw = exif.get(tag)
        if isinstance(raw, bytes):
            _add(result, name, raw[:4096].decode("utf-16le", "replace"))
    for tag, name in ((269,"title"), (315,"author"), (270,"description")):
        _add(result, name, exif.get(tag))
    details = exif.get_ifd(34665) if 34665 in exif else {}
    _add(result, "date", details.get(36867) or exif.get(36867) or exif.get(306))
    make, model = (_clean(exif.get(t), 120) for t in (271,272))
    _add(result, "camera", model if model.casefold().startswith(make.casefold()) else f"{make} {model}")
    # Pillow expands repeated IPTC datasets into a list. Skip oversized blocks
    # before that allocation. JPEG resource lengths already fit in one APP13.
    if image.format == "TIFF":
        data = getattr(image.tag_v2, "_tagdata", {}).get(33723, b"")
        if len(data) > 131072:
            result["note"] = "IPTC block exceeds the metadata limit."
            return
    iptc = IptcImagePlugin.getiptcinfo(image) or {}
    for tag, name in ((5,"title"), (105,"title"), (80,"author"), (120,"description"),
                      (25,"tags"), (55,"date")):
        _add(result, name, iptc.get((2,tag)))
    for tag, name in (("Title","title"), ("Author","author"), ("Description","description"),
                      ("Keywords","tags"), ("Creation Time","date")):
        _add(result, name, image.info.get(tag))


def _check_size(width, height):
    if not 0 < width * height <= _MAX_PIXELS or max(width, height) > 32768:
        raise ValueError("image dimensions")


def _webp_bounds(raw):
    # Pillow constructs libwebp's animation decoder before exposing image.size.
    # Reject excessive canvas dimensions before allocating that decoder.
    chunk = raw[12:16]
    if chunk == b"VP8X":
        _check_size(1+int.from_bytes(raw[24:27], "little"), 1+int.from_bytes(raw[27:30], "little"))
    elif chunk == b"VP8L":
        bits, = struct.unpack_from("<I", raw, 21)
        _check_size(1+(bits & 0x3fff), 1+((bits >> 14) & 0x3fff))
    elif chunk == b"VP8 ":
        width, height = struct.unpack_from("<HH", raw, 26)
        _check_size(width & 0x3fff, height & 0x3fff)
    else:
        raise ValueError("unsupported WebP")


def _image(raw, fmt, deep, *, embedded=False):
    from PIL import Image, ImageOps
    if fmt == "WEBP":
        _webp_bounds(raw)
    with Image.open(BytesIO(raw), formats=[fmt]) as image:
        _check_size(*image.size)
        result = {}
        if not embedded:
            result.update(format=image.format, width=image.width, height=image.height)
            _photo_fields(image, result)
        if deep:
            try:
                image.thumbnail((256,256))
                # Rebuild just the pixels so no source metadata travels in the JPEG.
                with ImageOps.exif_transpose(image) as oriented, oriented.convert("RGB") as pixels:
                    pixels.info.clear()
                    buf = BytesIO()
                    pixels.save(buf, "JPEG", quality=78)
                if buf.tell() > 96 * 1024:
                    raise ValueError("oversized thumbnail")
                result.update(cover=buf.getvalue(), cover_source="Embedded thumbnail" if embedded else "Image")
            except Exception:
                result["note"] = "Thumbnail unavailable."
        return result


def _directory(raw):
    # Bound ZipInfo allocation before ZipFile parses a potentially forged directory.
    end = raw.rfind(b"PK\x05\x06", max(0, len(raw)-65557))
    if end < 0:
        raise ValueError("invalid directory")
    disk, start, here, total, size, offset, comment = struct.unpack_from("<4H2IH", raw, end+4)
    if (disk or start or here != total or total > 4096 or size > 2*1024*1024
            or raw[max(0,end-20):end-16] == b"PK\x06\x07"
            or offset+size != end or end+22+comment != len(raw)
            or raw.count(b"PK\x01\x02", offset, end) != total):
        raise ValueError("invalid directory")
    return total


def _office(z, ext, deep):
    result = {"format":ext.upper()}
    suffix = "." + ext
    if suffix in office.OOXML:
        _, main, kind, macro = office.OOXML[suffix]
        types = office.xml(office.small_member(z, "[Content_Types].xml"))
        declarations = [el.get("ContentType", "") for el in types.findall(f"{{{office.CT}}}Override")
                        if el.get("PartName") == "/"+main]
        if main not in z.NameToInfo or len(declarations) != 1 or not any(
                token in declarations[0] for token in (kind,macro)):
            raise ValueError("wrong package")
        data = office.small_member(z, "docProps/core.xml", False)
        metadata = office.xml(data) if data is not None else None
        if metadata is not None and metadata.tag != f"{{{office.CORE}}}coreProperties":
            raise ValueError("invalid core properties")
        covers = ("docProps/thumbnail.jpeg", "docProps/thumbnail.jpg", "docProps/thumbnail.png")
    else:
        if office.small_member(z, "mimetype") != (
                "application/vnd.oasis.opendocument."+office.OD[suffix][1]).encode():
            raise ValueError("wrong package")
        data = office.small_member(z, "meta.xml", False)
        metadata = office.xml(data).find(f"{{{office.ODDOC}}}meta") if data is not None else None
        covers = ("Thumbnails/thumbnail.png",)
    names = {"creator":"author", "title":"title", "description":"description",
             "keywords":"tags", "subject":"subject", "document_created":"date"}
    if metadata is not None:
        for child in metadata:
            term = office.KNOWN.get(office.child_name(child.tag))
            if term in names:
                _add(result, names[term], child.text)
    if deep:
        for name in covers:
            if name in z.NameToInfo:
                try:
                    result.update(_image(office.small_member(z, name),
                                        "PNG" if name.endswith(".png") else "JPEG", True, embedded=True))
                except Exception:
                    result["note"] = "Embedded thumbnail unavailable."
                break
    return result


def _package(raw, ext, deep):
    count = _directory(raw)
    with zipfile.ZipFile(BytesIO(raw)) as z:
        members = z.infolist()
        if len(members) != count or len(z.NameToInfo) != count:
            raise ValueError("ambiguous directory")
        if ext in ARCHIVE_EXTENSIONS:
            files = [m for m in members if not m.is_dir()]
            types = Counter()
            for m in files:
                suffix = m.filename.rpartition(".")[2].lower()
                if "." in m.filename and re.fullmatch("[a-z0-9]{1,12}", suffix):
                    types[suffix] += 1
            summary = ", ".join(f"{n} {k.upper()}" for k,n in types.most_common(8))
            return dict(format=ext.upper(), file_count=len(files),
                        description=f"{len(files)} files" + (" · "+summary if summary else ""))
        if any(m.flag_bits & 1 or m.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
               for m in members):
            raise ValueError("unsupported compression")
        return _office(z, ext, deep)


def extract(row, raw: bytes, deep=False):
    """Extract observed fields only. The caller owns all file and identity checks."""
    ext = row.extension.lower().lstrip(".")
    if ext not in EXTENSIONS:
        return {"note":"Unsupported metadata format."}
    if not raw or len(raw) > _MAX_BYTES:
        return {"note":"Empty file or reader size limit exceeded."}
    try:
        if ext in IMAGE_EXTENSIONS:
            result = _image(raw, _IMAGES[ext], deep)
        elif ext in TEXT_EXTENSIONS:
            result = _text(raw, ext)
        else:
            result = _package(raw, ext, deep)
    except ImportError:
        return {"note":"Image metadata requires Pillow."}
    except Exception:
        # Untrusted decoder diagnostics can include source bytes or paths.
        return {"note":"Unreadable, unsupported or oversized metadata."}
    if not any(k in result for k in ("title","author","date","camera","description","subject","tags")):
        result.setdefault("note", "No supported embedded fields found.")
    return result
