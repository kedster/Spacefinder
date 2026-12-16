"""Bounded, in-memory book evidence. Never resolve a reference outside the supplied bytes."""
import base64
import html
import io
import math
import posixpath
import re
import struct
import zipfile
import zlib
from urllib.parse import unquote
from xml.etree import ElementTree as ET


_MIB = 1024 * 1024
_COVER_LIMIT = 96 * 1024


class _Unavailable(ValueError):
    pass


def _clean(value, limit=400):
    return " ".join("".join(c if c.isprintable() else " " for c in (value or "")[:8192]).split())[:limit]


def _fields(**values):
    result = {}
    for key, value in values.items():
        if key == "tags":
            unique = {}
            for part in re.split(r"[,;|\n]", (value or "")[:8192]):
                tag = _clean(part, 80)
                if tag:
                    unique.setdefault(tag.casefold(), tag)
            if unique:
                result[key] = list(unique.values())[:32]
        else:
            if key == "description":
                value = html.unescape(re.sub(r"<[^<>]{1,512}>", " ", (value or "")[:8192]))
            text = _clean(value, 1600 if key == "description" else 400)
            if text:
                result[key] = text
    return result


def _note(result, message):
    result["note"] = (result.get("note", "") + " " + message).strip()


def _cover(result, load):
    try:
        from PIL import Image
        raw = load()
        if len(raw) > 4 * _MIB:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=("JPEG", "PNG", "GIF", "WEBP")) as im:
            if im.width * im.height > 16_000_000:
                raise ValueError
            im.thumbnail((256, 320))
            thumb = im.convert("RGB")
            thumb.info.clear()
            for size in (320, 160):
                thumb.thumbnail((size, size))
                png = io.BytesIO()
                thumb.save(png, "PNG")
                if png.tell() <= _COVER_LIMIT:
                    result.update(cover=png.getvalue(), cover_source="Embedded cover")
                    return
    except Exception:
        pass
    _note(result, "Cover unavailable or exceeds the image limits.")


def _xml(data, *, strip_namespaces=True):
    probe = data.replace(b"\0", b"").upper()
    if b"<!DOCTYPE" in probe or b"<!ENTITY" in probe:
        raise _Unavailable("Unsafe XML declaration.")
    root = ET.fromstring(data)
    for i, elem in enumerate(root.iter()):
        if i >= 20000:
            raise _Unavailable("XML structure exceeds the reader limit.")
        if strip_namespaces:
            elem.tag = elem.tag.rsplit("}", 1)[-1]
    return root


def _member(archive, name, limit=_MIB):
    info = archive.getinfo(name)
    if (info.file_size > limit or info.file_size > 200 * max(info.compress_size, 1)
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        raise _Unavailable("Compressed member exceeds the reader limits.")
    with archive.open(info) as stream:
        data = stream.read(limit + 1)
    if len(data) != info.file_size:
        raise ValueError
    return data


def _href(base, link):
    path = unquote(link.partition("#")[0])
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(base), path))
    if (not path or ":" in path or "\\" in path or "\0" in path
            or joined in (".", "..") or joined.startswith(("/", "../"))):
        raise _Unavailable("External or unsafe book reference.")
    return joined


def _text(element):
    return " ".join(element.itertext())[:8192] if element is not None else ""


def _epub(archive, deep):
    container = _xml(_member(archive, "META-INF/container.xml", 65536))
    ref = container.find("./rootfiles/rootfile")
    opf = _href("", ref.attrib["full-path"])
    package = _xml(_member(archive, opf))
    meta = package.find("metadata")
    if package.tag != "package" or meta is None:
        raise ValueError
    identifiers = meta.findall("identifier")
    primary = next((i for i in identifiers if i.get("id") == package.get("unique-identifier")),
                   meta.find("identifier"))
    roles = {m.get("refines", ""): _text(m).strip() for m in meta.findall("meta")
             if m.get("property") == "role"}
    authors = [a for a in meta.findall("creator")
               if roles.get("#" + a.get("id", ""), a.get("{http://www.idpf.org/2007/opf}role"))
               in (None, "aut", "author")]
    result = _fields(kind="E-book", title=meta.findtext("title"),
                     author="; ".join(_text(a) for a in authors),
                     description=_text(meta.find("description")), language=meta.findtext("language"),
                     publisher=meta.findtext("publisher"), date=meta.findtext("date"),
                     identifier=_text(primary), tags=";".join(_text(s) for s in meta.findall("subject")))
    items = {item.get("id"): item for item in package.findall("./manifest/item") if item.get("id")}
    cover_id = next((m.get("content") for m in meta.findall("meta") if m.get("name") == "cover"), None)
    cover = next((item for item in items.values() if "cover-image" in item.get("properties", "").split()),
                 items.get(cover_id))
    if cover is not None:
        _cover(result, lambda: _member(archive, _href(opf, cover.attrib["href"]), 4 * _MIB))
    if deep:
        samples = []
        for chapter in package.findall("./spine/itemref")[:3]:
            item = items.get(chapter.get("idref"))
            if item is None or item.get("media-type") != "application/xhtml+xml":
                continue
            try:
                root = _xml(_member(archive, _href(opf, item.attrib["href"])))
                for node in root.iter():
                    if node.tag in ("script", "style"):
                        node.clear()
                samples.append(_text(root.find("body")))
            except Exception:
                _note(result, "Chapter sample unavailable.")
        if any(samples):
            result["excerpt"] = _clean(" ".join(samples), 2000)
    return result


def _comic(archive):
    if "ComicInfo.xml" not in archive.namelist():
        raise _Unavailable("No ComicInfo metadata.")
    info = _xml(_member(archive, "ComicInfo.xml"))
    if info.tag != "ComicInfo":
        raise ValueError
    result = _fields(kind="E-book", title=info.findtext("Title"), author=info.findtext("Writer"),
                     description=info.findtext("Summary"), language=info.findtext("LanguageISO"),
                     publisher=info.findtext("Publisher"), date=info.findtext("Year"),
                     tags=";".join(info.findtext(k) or "" for k in ("Genre", "Tags")))
    page = info.find("./Pages/Page[@Type='FrontCover']")
    if page is not None:
        images = sorted(p for p in archive.namelist() if p.lower().endswith((".jpg", ".jpeg", ".png", ".webp")))
        if page.get("Image", "").isdigit() and len(page.get("Image")) <= 4:
            _cover(result, lambda: _member(archive, images[int(page.get("Image"))], 4 * _MIB))
    return result


def _zipped(raw, extension, deep):
    if raw.count(b"PK\x01\x02") > 4096:
        raise _Unavailable("Too many archive entries.")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) > 4096 or len(set(archive.namelist())) != len(entries):
            raise _Unavailable("Ambiguous or oversized archive.")
        if any(i.flag_bits & 1 for i in entries) or "META-INF/encryption.xml" in archive.namelist():
            raise _Unavailable("Encrypted archive resources.")
        return _comic(archive) if extension == "cbz" else _epub(archive, deep)


def _fb2(raw, deep):
    if len(raw) > 4 * _MIB:
        raise _Unavailable("FictionBook XML exceeds 4 MiB.")
    root = _xml(raw)
    info = root.find("description/title-info")
    publisher = root.find("description/publish-info")
    if root.tag != "FictionBook" or info is None:
        raise ValueError
    result = _fields(kind="E-book", title=info.findtext("book-title"),
                     author="; ".join(_text(a) for a in info.findall("author")),
                     description=_text(info.find("annotation")), language=info.findtext("lang"),
                     publisher=publisher.findtext("publisher") if publisher is not None else None,
                     identifier=publisher.findtext("isbn") if publisher is not None else None,
                     date=info.findtext("date"), tags=";".join(_text(s) for s in info.findall("genre")))
    image = info.find("coverpage/image")
    if image is not None:
        link = image.get("{http://www.w3.org/1999/xlink}href", "")
        binary = next((b for b in root.findall("binary") if link == "#" + b.get("id", "")), None)
        if binary is not None:
            _cover(result, lambda: base64.b64decode("".join(binary.text.split()), validate=True))
    if deep and root.find("body") is not None:
        result["excerpt"] = _clean(_text(root.find("body")), 2000)
    return result


def _mobi(raw):
    # Offsets in record zero include the 16-byte PalmDOC header.
    count, = struct.unpack_from(">H", raw, 76)
    if raw[60:68] != b"BOOKMOBI" or not 1 <= count <= 16384:
        raise ValueError
    offsets = [struct.unpack_from(">I", raw, 78 + 8*i)[0] for i in range(count)] + [len(raw)]
    if offsets[0] < 78 + 8*count or any(a > b for a, b in zip(offsets, offsets[1:])):
        raise ValueError
    if offsets[1] - offsets[0] > _MIB:
        raise ValueError
    header = raw[offsets[0]:offsets[1]]
    if header[16:20] != b"MOBI":
        raise ValueError
    if header[12:14] != b"\0\0":
        raise _Unavailable("Encrypted Kindle book.")
    end = 16 + struct.unpack_from(">I", header, 20)[0]
    if not 132 <= end <= len(header):
        raise ValueError
    encoding = {1252: "cp1252", 65001: "utf-8"}[struct.unpack_from(">I", header, 28)[0]]
    start, length = struct.unpack_from(">II", header, 84)
    title = header[start:start + length].decode(encoding) if start >= end and length <= 4096 else ""
    values = {}
    cover = None
    if header[131] & 0x40:
        signature, size, records = struct.unpack_from(">4sII", header, end)
        if signature != b"EXTH" or size < 12 or end + size > len(header) or records > 1024:
            raise ValueError
        pos = end + 12
        for _ in range(records):
            key, n = struct.unpack_from(">II", header, pos)
            if n < 8 or pos + n > end + size:
                raise ValueError
            if key == 201 and n == 12:
                cover = struct.unpack_from(">I", header, 108)[0] + struct.unpack_from(">I", header, pos+8)[0]
            if key in (100, 101, 103, 104, 105, 106, 503, 524) and n <= 8192:
                values.setdefault(key, []).append(header[pos+8:pos+n].decode(encoding))
            pos += n
    fields = {k: "; ".join(v) for k, v in values.items()}
    result = _fields(kind="E-book", title=fields.get(503) or title, author=fields.get(100),
                     publisher=fields.get(101), description=fields.get(103), identifier=fields.get(104),
                     tags=fields.get(105), date=fields.get(106), language=fields.get(524))
    if cover is not None and 0 < cover < count:
        _cover(result, lambda: raw[offsets[cover]:offsets[cover+1]])
    return result


def _pdf_xmp(doc):
    """Read only small, bounded XMP packets. Never expand an arbitrary PDF stream."""
    ref = doc.xref_xml_metadata()
    if not ref:
        return {}
    kind, length = doc.xref_get_key(ref, "Length")
    if kind != "int" or not 0 < int(length) <= _MIB:
        raise ValueError
    codec = doc.xref_get_key(ref, "Filter")[1]
    data = doc.xref_stream_raw(ref)
    if codec in ("/FlateDecode", "[/FlateDecode]"):
        decoder = zlib.decompressobj()
        data = decoder.decompress(data, _MIB + 1)
        if not decoder.eof:
            raise ValueError
    elif codec != "null":
        raise ValueError
    if len(data) > _MIB:
        raise ValueError
    xml = _xml(data, strip_namespaces=False)
    dc = "{http://purl.org/dc/elements/1.1/}"
    rdf = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
    pdf = "{http://ns.adobe.com/pdf/1.3/}"
    fields = {}
    for description in xml.iter(rdf + "Description"):
        for key, field in ((dc+"title", "title"), (dc+"creator", "author"), (dc+"description", "description"),
                           (dc+"language", "language"), (dc+"identifier", "identifier"), (dc+"date", "date"),
                           (dc+"publisher", "publisher"), (dc+"subject", "tags"), (pdf+"Keywords", "tags")):
            value = description.get(key)
            node = description.find(key)
            if node is not None:
                items = node.findall("./*/" + rdf + "li")
                if items:
                    default = next((i for i in items if i.get("{http://www.w3.org/XML/1998/namespace}lang")
                                    == "x-default"), items[0])
                    value = ("; ".join(_text(i) for i in items)
                             if field in ("author", "tags") else _text(default))
                else:
                    value = node.text
            if value:
                fields.setdefault(field, value)
    return _fields(**fields)


def _isbn(text):
    for match in re.finditer(r"(?i)\bISBN(?:-1[03])?[: ]+([\d-]{9,16}[\dX])\b", text):
        code = match[1].replace("-", "").upper()
        if len(code) == 13 and code.startswith(("978", "979")) and code.isdigit():
            if sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(code)) % 10 == 0:
                return True
        if len(code) == 10 and sum((10-i) * (10 if c == "X" else int(c)) for i, c in enumerate(code)) % 11 == 0:
            return True
    return False


def _pdf_sample(doc, result):
    samples = [doc[i].get_text("text")[:2500] for i in range(min(5, len(doc)))]
    text = "\n".join(samples)
    if not text.strip():
        _note(result, "No selectable text on sampled pages.")
        return
    result["excerpt"] = _clean(text, 2000)
    heading = samples[0][:350]
    if (re.search(r"(?im)^\s*(?:tax )?(invoice|receipt)\b", heading)
            and re.search(r"(?i)\b(total|amount due|balance due|subtotal)\b", samples[0])):
        result.update(kind="Document", evidence="Transaction heading and amount label on page 1")
    elif _isbn(text) and re.search(r"(?im)^\s*(?:table of contents|chapter\s+(?:one|1))\b", text):
        result.update(kind="E-book", evidence="ISBN and chapter or contents heading in sampled pages")


def _pdf(raw, deep):
    if b"%PDF-" not in raw[:1024]:
        raise ValueError
    import pymupdf as fitz
    with fitz.open(stream=raw, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass or doc.is_encrypted or doc.metadata.get("encryption"):
            raise _Unavailable("Encrypted or unreadable PDF.")
        meta = doc.metadata
        result = _fields(kind="PDF candidate", title=meta.get("title"), author=meta.get("author"),
                         description=meta.get("subject"), tags=meta.get("keywords"))
        try:
            for key, value in _pdf_xmp(doc).items():
                if key == "tags" and key in result:
                    result.update(_fields(tags=";".join(result[key] + value)))
                else:
                    result.setdefault(key, value)
        except Exception:
            _note(result, "PDF XMP metadata unavailable.")
        if "date" not in result and meta.get("creationDate"):
            result.update(_fields(date=meta["creationDate"], date_source="PDF creation date"))
        result["pages"] = len(doc)
        try:
            page = doc[0]
            largest = max(page.rect.width, page.rect.height)
            if not math.isfinite(largest) or not 1 <= largest <= 100000:
                raise ValueError
            for side in (280, 160):
                scale = side / largest
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, annots=False)
                data = pix.tobytes("png")
                if len(data) <= _COVER_LIMIT:
                    result.update(cover=data, cover_source="PDF first-page preview")
                    break
        except Exception:
            _note(result, "First-page preview unavailable.")
        if deep:
            try:
                _pdf_sample(doc, result)
            except Exception:
                _note(result, "Visible PDF text unavailable.")
        return result


def extract(row, raw: bytes, deep: bool) -> dict:
    """Extract embedded fields without consulting filenames for title, author or tags."""
    if not raw or len(raw) > 32 * _MIB:
        return {"note": "Empty book or file exceeds 32 MiB."}
    extension = (row.extension or "").lower().lstrip(".")
    try:
        if extension in ("epub", "kepub", "cbz"):
            result = _zipped(raw, extension, deep)
        elif extension == "pdf":
            result = _pdf(raw, deep)
        elif extension == "fb2":
            result = _fb2(raw, deep)
        elif extension in ("mobi", "azw", "azw3", "prc"):
            result = _mobi(raw)
        else:
            return {"note": "No embedded metadata reader for this book format."}
        if not any(k in result for k in ("title", "author", "tags", "description", "identifier")):
            _note(result, "No embedded title, author, subjects, description or identifier.")
        return result
    except _Unavailable as exc:
        return {"note": str(exc)}
    except ImportError:
        return {"note": "Optional book reader unavailable."}
    except Exception:
        return {"note": "Invalid, incomplete or unsupported book data."}
