"""Read-only observations from spreadsheets, slides and plain-text documents.

No Microsoft Office process, macro, formula, linked object or network fetch is used.
The Python standard library handles OOXML and text; legacy XLS needs optional xlrd
(2.x), which returns cell values but not the original BIFF formula expressions.
"""
from __future__ import annotations

import csv
import datetime
import html.parser
import io
import pathlib
import posixpath
import re
import zipfile
from xml.etree import ElementTree as ET

EXCEL = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm", ".xls"})
SLIDES = frozenset({".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"})
TEXT = frozenset({".txt", ".md", ".markdown", ".csv", ".tsv", ".html", ".htm", ".log"})
EXTENSIONS = EXCEL | SLIDES | TEXT
MAX_FILE = 128 * (1 << 20)
MAX_TEXT = 16 * (1 << 20)
MAX_XML = 24 * (1 << 20)
MAX_PROPERTIES = 2 * (1 << 20)
MAX_MEMBERS = 12000
MAX_RECORDS = 100000
MAX_RECORD_LENGTH = 1 << 20
MAX_TOTAL_CHARS = 24 * (1 << 20)
MAX_SHEETS = 512
MAX_SLIDES = 2048
MAX_SHARED_STRINGS = 100000
REL_NS = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
SHEET_NS = (
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "http://purl.oclc.org/ooxml/spreadsheetml/main",
)
SLIDE_NS = (
    "http://schemas.openxmlformats.org/presentationml/2006/main",
    "http://purl.oclc.org/ooxml/presentationml/main",
)
DRAW_NS = (
    "http://schemas.openxmlformats.org/drawingml/2006/main",
    "http://purl.oclc.org/ooxml/drawingml/main",
)
BINARY_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
COORD = re.compile(r"[A-Z]{1,4}[1-9][0-9]{0,7}")


class _Sink:
    def __init__(self):
        self.rows: list[dict[str, str]] = []
        self.total = 0

    def add(self, field, value, source, kind="text"):
        if value is None or value == "":
            return
        self.total += sum(map(len, (field, value, source, kind)))
        if (len(self.rows) >= MAX_RECORDS or len(value) > MAX_RECORD_LENGTH
                or self.total > MAX_TOTAL_CHARS):
            raise ValueError("document observation budget exceeded; increase bounds or review this file")
        self.rows.append(dict(field=field, value=value, source=source, kind=kind))


def _name(tag):
    return tag.rsplit("}", 1)[-1]


def _in_namespace(tag, names, local):
    return any(tag == f"{{{ns}}}{local}" for ns in names)


def _attr_rel(node):
    return next((node.attrib[f"{{{ns}}}id"] for ns in REL_NS
                 if f"{{{ns}}}id" in node.attrib), None)


class _OOXML:
    def __init__(self, archive):
        self.archive = archive
        infos = archive.infolist()
        if len(infos) > MAX_MEMBERS:
            raise ValueError("Office package member count exceeds limit")
        self.members = {x.filename: x for x in infos}
        if len(self.members) != len(infos):
            raise ValueError("Office package contains duplicate member names")

    def xml(self, name, *, limit=MAX_XML, optional=False):
        if name not in self.members:
            if optional:
                return None
            raise ValueError(f"required Office package part is missing: {name}")
        info = self.members[name]
        if info.file_size > limit or info.flag_bits & 1:
            raise ValueError(f"encrypted or oversized Office package part: {name}")
        with self.archive.open(info) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"oversized Office package part: {name}")
        # Dropping NULs also checks UTF-16 XML before giving it to ElementTree.
        check = data.replace(b"\x00", b"").upper()
        if b"<!DOCTYPE" in check or b"<!ENTITY" in check:
            raise ValueError(f"XML entity declarations are not permitted: {name}")
        try:
            return ET.fromstring(data)
        except ET.ParseError as exc:
            raise ValueError(f"malformed XML in {name}") from exc

    def relations(self, part, expected, *, optional=False):
        parent, name = posixpath.split(part)
        doc = self.xml(f"{parent}/_rels/{name}.rels", limit=MAX_PROPERTIES, optional=optional)
        result = {}
        if doc is None:
            return result
        for node in doc:
            uri = node.get("Type", "")
            if _name(node.tag) != "Relationship" or not any(
                    uri == f"{ns}/{expected}" for ns in REL_NS):
                continue
            # Explicitly external relations are never loaded, even if typed as a
            # worksheet or notes part. Reject schemes, queries and traversal too.
            if node.get("TargetMode", "").casefold() == "external":
                continue
            target = node.get("Target", "")
            left = posixpath.normpath(target[1:] if target.startswith("/") else
                                      posixpath.join(parent, target))
            key = node.get("Id", "")
            if (not target or not key or key in result or
                    any(s in target for s in (":", "\\", "?", "#", "\x00")) or
                    left.startswith(("../", "/")) or left == ".."):
                raise ValueError("unsafe or ambiguous Office relationship")
            # URI percent spelling is not blindly decoded: only a literal
            # declared archive member is eligible for the read.
            result[key] = left
        return result

    def props(self, sink):
        for name in ("docProps/core.xml", "docProps/app.xml", "docProps/custom.xml"):
            doc = self.xml(name, optional=True, limit=MAX_PROPERTIES)
            if doc is None:
                continue
            for pos, item in enumerate(doc, 1):
                field = item.get("name") or _name(item.tag)
                for leaf_no, leaf in enumerate(item.iter(), 1):
                    if not len(leaf) and leaf.text is not None:
                        source = f"{name}:property:{pos}:{leaf_no}"
                        sink.add(field, leaf.text, source, "metadata")


def _text_runs(root, namespaces):
    return "".join(node.text or "" for node in root.iter()
                   if _in_namespace(node.tag, namespaces, "t"))


def _shared_text(item):
    # Ignore phonetic/ruby annotation, not part of the actual cell contents.
    return "".join(_text_runs(ch, SHEET_NS) for ch in item
                   if _in_namespace(ch.tag, SHEET_NS, "t")
                   or _in_namespace(ch.tag, SHEET_NS, "r"))


def _spreadsheet(package, sink):
    part = "xl/workbook.xml"
    workbook = package.xml(part)
    if not _in_namespace(workbook.tag, SHEET_NS, "workbook"):
        raise ValueError("package does not contain a recognized Excel workbook")
    sheets = [e for e in workbook.iter() if _in_namespace(e.tag, SHEET_NS, "sheet")]
    if len(sheets) > MAX_SHEETS:
        raise ValueError("workbook exceeds worksheet count limit")
    local = package.relations(part, "worksheet", optional=not sheets)
    shared = package.xml("xl/sharedStrings.xml", optional=True)
    strings = [] if shared is None else [_shared_text(e) for e in shared
                                        if _in_namespace(e.tag, SHEET_NS, "si")]
    if len(strings) > MAX_SHARED_STRINGS:
        raise ValueError("workbook shared string count exceeds limit")
    package.props(sink)
    for order, sheet in enumerate(sheets, 1):
        sheet_name = sheet.get("name", "")
        sid = _attr_rel(sheet)
        loc = f"{part}:sheet:{order}"
        sink.add("sheet_name", sheet_name, loc, "metadata")
        sink.add("sheet_state", sheet.get("state", "visible"), loc, "metadata")
        if sid not in local:
            sink.add("coverage_note", "Sheet is not a local worksheet (e.g. chart or macro sheet)", loc, "warning")
            continue
        filename = local[sid]
        if not filename.startswith("xl/worksheets/"):
            raise ValueError("worksheet relationship does not resolve to a worksheet member")
        doc = package.xml(filename)
        if not _in_namespace(doc.tag, SHEET_NS, "worksheet"):
            raise ValueError("invalid Excel worksheet part")
        for seq, cell in enumerate((e for e in doc.iter() if _in_namespace(e.tag, SHEET_NS, "c")), 1):
            ref = cell.get("r", "")
            if not COORD.fullmatch(ref):
                ref = f"cell-order-{seq}"
            source = f"{filename}:sheet:{order}:{ref}"
            f = next((e for e in cell if _in_namespace(e.tag, SHEET_NS, "f")), None)
            v = next((e for e in cell if _in_namespace(e.tag, SHEET_NS, "v")), None)
            it = next((e for e in cell if _in_namespace(e.tag, SHEET_NS, "is")), None)
            if f is not None:
                sink.add("cell_formula", f.text, source, "formula")
                for k, value in sorted(f.attrib.items()):
                    sink.add("cell_formula_" + _name(k), value, source, "formula_metadata")
            raw = v.text if v is not None else None
            kind = cell.get("t", "n")
            if kind == "s" and raw is not None:
                if len(raw) > 12 or not raw.isascii() or not raw.isdecimal() or int(raw) >= len(strings):
                    raise ValueError("invalid Excel shared-string index")
                raw = strings[int(raw)]
                kind = "string"
            elif kind == "inlineStr" and it is not None:
                raw, kind = _shared_text(it), "string"
            elif kind in ("str", "n", "b", "e", "d"):
                kind = {"str":"string", "n":"number_literal", "b":"boolean_literal",
                        "e":"error_literal", "d":"date_literal"}[kind]
            sink.add("cell_cached_value" if f is not None else "cell_value", raw, source, kind)


def _column_name(col):
    col += 1
    name = ""
    while col:
        col, n = divmod(col - 1, 26)
        name = chr(65+n) + name
    return name


_SPREADSHEETML = "urn:schemas-microsoft-com:office:spreadsheet"
_SPREADSHEETML_TAG = "{" + _SPREADSHEETML + "}"


def _xls_flavor(path):
    with path.open("rb") as f:
        head = f.read(16384).replace(b"\x00", b"")
    return "spreadsheetml" if _SPREADSHEETML.encode("ascii") in head else "biff"


def _excel_xml(path, sink):
    with path.open("rb") as f:
        payload = f.read(MAX_TEXT + 1)
    if len(payload) > MAX_TEXT:
        raise ValueError("SpreadsheetML exceeds safe reader size limit")
    xml = payload.replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise ValueError("XML entity declarations are not permitted: SpreadsheetML")
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ValueError("malformed SpreadsheetML") from exc
    sf = _SPREADSHEETML_TAG
    if root.tag != sf+"Workbook":
        raise ValueError("not an Excel XML Spreadsheet 2003 workbook")
    for block in root:
        if _name(block.tag) in {"DocumentProperties","CustomDocumentProperties"}:
            label = _name(block.tag)
            for i,node in enumerate(block,1):
                sink.add(_name(node.tag), "".join(node.itertext()),
                         f"spreadsheetml:{label}:{i}", "metadata")
    sheets = root.findall(sf+"Worksheet")
    if len(sheets)>MAX_SHEETS:
        raise ValueError("SpreadsheetML exceeds worksheet count limit")

    def attr(node, key, default=None):
        return node.get(sf+key, default)

    def index(node, key, fallback, limit, *, floor=1):
        raw = attr(node,key)
        if raw is None:
            val = fallback
        elif len(raw)>8 or not raw.isascii() or not raw.isdecimal():
            raise ValueError("invalid SpreadsheetML coordinate "+key)
        else:
            val = int(raw)
        if val < floor or val > limit:
            raise ValueError("SpreadsheetML coordinate outside accepted range: "+key)
        return val

    for i,sheet in enumerate(sheets,1):
        loc = f"spreadsheetml:sheet:{i}"
        sink.add("sheet_name", attr(sheet,"Name"), loc, "metadata")
        for listing,table in enumerate(sheet.findall(sf+"Table"),1):
            row_num = 1
            for row in table.findall(sf+"Row"):
                row_num = index(row,"Index",row_num,1048576,floor=row_num)
                col_num = 1
                for cell in row.findall(sf+"Cell"):
                    col_num = index(cell,"Index",col_num,16384,floor=col_num)
                    coordinate = _column_name(col_num-1)+str(row_num)
                    source = f"{loc}:table:{listing}:{coordinate}"
                    formula = attr(cell,"Formula")
                    sink.add("cell_formula",formula,source,"formula")
                    data=cell.find(sf+"Data")
                    if data is not None:
                        kind=attr(data,"Type","String")
                        kind={"String":"string","Number":"number_literal","Boolean":"boolean_literal",
                              "DateTime":"date_literal","Error":"error_literal"}.get(kind,kind)
                        sink.add("cell_cached_value" if formula is not None else "cell_value",
                                 "".join(data.itertext()),source,kind)
                    merge = index(cell,"MergeAcross",0,16384-col_num,floor=0)
                    if merge:
                        sink.add("cell_merge_across",str(merge),source,"metadata")
                    col_num += 1 + merge
                row_num += 1

def _legacy_xls(path, sink):
    try:
        import xlrd
    except ImportError as exc:
        raise ValueError("legacy .xls needs the optional local xlrd 2.x package; no fallback installed") from exc
    if path.stat().st_size > MAX_TEXT:
        raise ValueError("legacy XLS exceeds safe reader size limit")
    book = xlrd.open_workbook(filename=str(path), on_demand=True, formatting_info=False)
    try:
        if book.nsheets > MAX_SHEETS:
            raise ValueError("legacy XLS exceeds sheet count limit")
        sink.add("coverage_note", "Legacy BIFF parser reads displayed/cached values, not formula expressions",
                 "xls:workbook", "warning")
        for order in range(book.nsheets):
            sheet = book.sheet_by_index(order)
            loc = f"xls:sheet:{order+1}"
            sink.add("sheet_name", sheet.name, loc, "metadata")
            if sheet.nrows * sheet.ncols > MAX_RECORDS * 4:
                raise ValueError("legacy XLS worksheet grid exceeds safe reader limit")
            for i in range(sheet.nrows):
                for j, cell in enumerate(sheet.row(i)):
                    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    coord = _column_name(j) + str(i+1)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        val = xlrd.xldate_as_datetime(cell.value, book.datemode).isoformat()
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        val = "true" if cell.value else "false"
                    else:
                        val = str(cell.value)
                    sink.add("cell_value", val, f"{loc}:{coord}",
                             "legacy_effective_value")
            book.unload_sheet(order)
    finally:
        book.release_resources()


def _paragraphs(element):
    for p in element.iter():
        if _in_namespace(p.tag, DRAW_NS, "p"):
            yield _text_runs(p, DRAW_NS)


def _powerpoint(package, sink):
    part = "ppt/presentation.xml"
    doc = package.xml(part)
    if not _in_namespace(doc.tag, SLIDE_NS, "presentation"):
        raise ValueError("package does not contain a recognized PowerPoint presentation")
    order = [e for e in doc.iter() if _in_namespace(e.tag, SLIDE_NS, "sldId")]
    if len(order) > MAX_SLIDES:
        raise ValueError("presentation exceeds slide count limit")
    links = package.relations(part, "slide", optional=not order)
    package.props(sink)
    for number, slot in enumerate(order, 1):
        fname = links.get(_attr_rel(slot), "")
        if not fname.startswith("ppt/slides/"):
            raise ValueError("slide relationship is missing or invalid")
        slide = package.xml(fname)
        if not _in_namespace(slide.tag, SLIDE_NS, "sld"):
            raise ValueError("invalid PowerPoint slide part")
        for i, text in enumerate(_paragraphs(slide), 1):
            sink.add("slide_text", text, f"{fname}:slide:{number}:paragraph:{i}")
        notes = package.relations(fname, "notesSlide", optional=True)
        if len(notes) > 1:
            raise ValueError("slide has ambiguous speaker notes relationship")
        for nfile in notes.values():
            if not nfile.startswith("ppt/notesSlides/"):
                raise ValueError("speaker notes relationship is invalid")
            ndoc = package.xml(nfile)
            if not _in_namespace(ndoc.tag, SLIDE_NS, "notes"):
                raise ValueError("invalid PowerPoint notes part")
            seq = 0
            for shape in ndoc.iter():
                if not _in_namespace(shape.tag, SLIDE_NS, "sp"):
                    continue
                if any(_in_namespace(e.tag, SLIDE_NS, "ph")
                       and e.get("type", "") in {"sldImg", "sldNum", "hdr", "ftr", "dt"}
                       for e in shape.iter()):
                    continue
                for value in _paragraphs(shape):
                    seq += 1
                    sink.add("speaker_note", value, f"{nfile}:slide:{number}:paragraph:{seq}")


class _HTML(html.parser.HTMLParser):
    hidden = frozenset({"script", "style", "iframe", "template", "object", "svg"})
    breaks = frozenset({"h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "li", "tr",
                        "td", "th", "div", "section", "blockquote", "title", "body"})
    void = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input",
                      "link", "meta", "param", "source", "track", "wbr"})

    def __init__(self, sink):
        super().__init__(convert_charrefs=True)
        self.sink = sink
        self.block = []
        self.block_chars = 0
        self.skipped = []
        self.line = 1
        self.in_title = False

    def _flush(self):
        value = " ".join("".join(self.block).split())
        self.sink.add("html_title" if self.in_title else "visible_text",
                      value, f"html:line:{self.line}",
                      "metadata" if self.in_title else "text")
        self.block.clear()
        self.block_chars = 0

    def handle_starttag(self, tag, attrs):
        if self.skipped:
            if tag in self.hidden and tag not in self.void:
                self.skipped.append(tag)
            return
        if tag in self.hidden:
            self._flush()
            self.skipped.append(tag)
            return
        if tag in self.breaks:
            self._flush()
        if tag == "title":
            self.in_title = True
        values = dict(attrs)
        if tag == "meta" and (key := values.get("name") or values.get("property")):
            self.sink.add(key, values.get("content"), f"html:line:{self.getpos()[0]}:meta", "metadata")
        if tag == "img" and (alt := values.get("alt")):
            self.sink.add("image_alt", alt, f"html:line:{self.getpos()[0]}:img-alt", "text")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skipped:
            if self.skipped[-1] == tag:
                self.skipped.pop()
            return
        if tag in self.breaks:
            self._flush()
        if tag == "title":
            self.in_title = False

    def handle_data(self, text):
        if self.skipped:
            return
        if not self.block:
            self.line = self.getpos()[0]
        self.block_chars += len(text)
        if self.block_chars > MAX_RECORD_LENGTH:
            self._flush()
        self.block.append(text)


def _text(path, suffix, sink):
    with path.open("rb") as fp:
        raw = fp.read(MAX_TEXT + 1)
    if len(raw) > MAX_TEXT:
        raise ValueError("text file exceeds local extraction size limit")
    codec = "utf-8-sig"
    if raw.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        codec = "utf-32"
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16"
    try:
        text = raw.decode(codec)
    except UnicodeError as exc:
        if codec != "utf-8-sig" or raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError(f"invalid {codec} bytes after a byte-order mark") from exc
        try:
            text = raw.decode("cp1252")
        except UnicodeError as nested:
            raise ValueError("unrecognized text encoding") from nested
    if BINARY_CONTROL.search(text):
        raise ValueError("binary control characters found in a text file")
    if suffix in {".csv", ".tsv"}:
        reader = csv.reader(io.StringIO(text, newline=""),
                            delimiter="\t" if suffix == ".tsv" else ",", strict=True)
        try:
            for row, items in enumerate(reader, 1):
                for col, item in enumerate(items, 1):
                    sink.add("table_cell", item, f"table:row:{row}:column:{col}")
        except csv.Error as exc:
            raise ValueError(f"malformed or oversized table field on physical line {reader.line_num}") from exc
    elif suffix in {".html", ".htm"}:
        parser = _HTML(sink)
        parser.feed(text)
        parser.close()
        parser._flush()
    else:
        for i, line in enumerate(text.splitlines(), 1):
            sink.add("text_line", line, f"text:line:{i}")


def extract(path: pathlib.Path) -> list[dict[str, str]]:
    """Return bounded observations, or raise an explicit extraction error."""
    path = pathlib.Path(path)
    suffix = path.suffix.lower()
    if suffix not in EXTENSIONS:
        raise ValueError(f"unsupported local Office/text extension: {suffix or '(none)'}")
    if not path.is_file() or path.stat().st_size > MAX_FILE:
        raise ValueError("source is not a file or exceeds Office input size limit")
    sink = _Sink()
    if suffix in TEXT:
        _text(path, suffix, sink)
    elif suffix == ".xls":
        (_excel_xml if _xls_flavor(path) == "spreadsheetml" else _legacy_xls)(path, sink)
    else:
        try:
            with zipfile.ZipFile(path) as archive:
                package = _OOXML(archive)
                (_spreadsheet if suffix in EXCEL else _powerpoint)(package, sink)
        except (zipfile.BadZipFile, NotImplementedError) as exc:
            raise ValueError("invalid or unreadable Office package") from exc
    return sink.rows
