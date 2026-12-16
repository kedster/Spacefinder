import io
import struct
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import book_enrichment as books

try:
    from PIL import Image
except ImportError:
    Image = None
try:
    import pymupdf
except ImportError:
    pymupdf = None


def extract(ext, raw, deep=False):
    row = SimpleNamespace(extension=ext, name="Not an embedded title." + ext)
    return books.extract(row, raw, deep)


def archive(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as package:
        for name, body in files.items():
            package.writestr(name, body)
    return data.getvalue()


def image():
    stream = io.BytesIO()
    Image.new("RGB", (480, 640), "purple").save(stream, "PNG")
    return stream.getvalue()


def epub(cover="covers/first%20image.png", picture=b"not an image", declaration="", version=3):
    properties = 'properties="cover-image"' if version == 3 else ""
    reference = '<meta name="cover" content="c"/>' if version == 2 else ""
    return archive({
        "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                                  '<rootfiles><rootfile full-path="OPS/book.opf"/></rootfiles></container>',
        "OPS/book.opf": f'''{declaration}<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uid">
        <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
        <dc:title>Fixture book</dc:title><dc:creator>One</dc:creator><dc:creator>Two</dc:creator>
        <dc:identifier>other</dc:identifier><dc:identifier id="uid">urn:isbn:123</dc:identifier>
        <dc:language>fr</dc:language><dc:publisher>Studio</dc:publisher><dc:date>2025</dc:date>
        <dc:description>&lt;p&gt;A description&lt;/p&gt;</dc:description>
        <dc:subject>Nature</dc:subject><dc:subject>nature</dc:subject><dc:subject>Science</dc:subject>
        {reference}</metadata><manifest><item id="c" href="{cover}" media-type="image/png" {properties}/>
        <item id="t" href="chapter.xhtml" media-type="application/xhtml+xml"/></manifest>
        <spine><itemref idref="t"/></spine></package>''',
        "OPS/chapter.xhtml": "<html><body><script>unsafe()</script><p>First paragraph</p></body></html>",
        "OPS/covers/first image.png": picture,
    })


def mobi():
    header = bytearray(248)
    struct.pack_into(">4sI", header, 16, b"MOBI", len(header)-16)
    struct.pack_into(">I", header, 28, 65001)
    struct.pack_into(">I", header, 128, 0x40)
    fields = [(503, "Kindle fixture"), (100, "A Writer"), (101, "Press"), (103, "Description"),
              (104, "123"), (105, "Arts"), (105, "Music"), (106, "2000"), (524, "en")]
    body = b"".join(struct.pack(">II", key, len(val)+8) + val.encode() for key, val in fields)
    palm = bytearray(88)
    palm[60:68] = b"BOOKMOBI"
    struct.pack_into(">HI", palm, 76, 1, len(palm))
    return bytes(palm + header + struct.pack(">4sII", b"EXTH", len(body)+12, len(fields)) + body)


class BookEnrichmentTests(unittest.TestCase):
    def assert_png(self, result):
        self.assertTrue(result["cover"].startswith(b"\x89PNG"))
        self.assertLessEqual(len(result["cover"]), 96 * 1024)

    def test_epub_metadata_and_spine_excerpt(self):
        data = epub()
        result = extract("epub", data)
        self.assertEqual(result["title"], "Fixture book")
        self.assertEqual(result["author"], "One; Two")
        self.assertEqual(result["description"], "A description")
        self.assertEqual(result["tags"], ["Nature", "Science"])
        self.assertEqual(result["publisher"], "Studio")
        self.assertEqual(result["identifier"], "urn:isbn:123")
        self.assertEqual(result["date"], "2025")
        self.assertEqual(result["language"], "fr")
        self.assertNotIn("excerpt", result)
        self.assertIn("note", result)
        deep = extract("kepub", data, True)
        self.assertEqual(deep.pop("excerpt"), "First paragraph")
        self.assertEqual(deep, result)

    @unittest.skipUnless(Image, "Optional Pillow unavailable")
    def test_epub2_and_epub3_cover_references(self):
        for version in (2, 3):
            result = extract("epub", epub(picture=image(), version=version))
            self.assert_png(result)
            self.assertEqual(result["cover_source"], "Embedded cover")
            with Image.open(io.BytesIO(result["cover"])) as thumb:
                self.assertLessEqual(max(thumb.size), 320)

    def test_archive_limits_entities_and_external_references(self):
        for link in ("../../outside", "https://example.invalid/image", "/outside", "file:///outside"):
            with patch("builtins.open", side_effect=AssertionError("unexpected file access")), \
                    patch("socket.socket", side_effect=AssertionError("unexpected network")):
                result = extract("epub", epub(cover=link))
            self.assertNotIn("cover", result)
            self.assertEqual(result["title"], "Fixture book")
            self.assertNotIn(link, result["note"])
        for raw in (epub(declaration='<!DOCTYPE x [<!ENTITY x "boom">]>'),
                    archive({"META-INF/container.xml": b"z"*70000}),
                    archive({"META-INF/encryption.xml": "encrypted"}),
                    b"PK\x01\x02"*4097):
            self.assertEqual(list(extract("epub", raw)), ["note"])

    def test_kindle_metadata_encrypted_and_malformed_records(self):
        data = mobi()
        for ext in ("azw", "azw3", "mobi", "prc"):
            result = extract(ext, data)
            self.assertEqual(result["title"], "Kindle fixture")
            self.assertEqual(result["author"], "A Writer")
            self.assertEqual(result["tags"], ["Arts", "Music"])
            self.assertEqual(result["identifier"], "123")
        locked = bytearray(data)
        locked[101] = 2
        self.assertIn("Encrypted", extract("azw3", bytes(locked))["note"])
        self.assertEqual(list(extract("mobi", data[:-10])), ["note"])

    def test_fb2_and_comic_fields(self):
        data = b"""<FictionBook><description><title-info><genre>fiction</genre>
        <author><first-name>Y</first-name><last-name>Z</last-name></author>
        <book-title>Hello</book-title><lang>en</lang></title-info></description>
        <body><section><p>Chapter one.</p></section></body></FictionBook>"""
        result = extract("fb2", data, True)
        self.assertEqual(result["author"], "Y Z")
        self.assertEqual(result["title"], "Hello")
        self.assertEqual(result["excerpt"], "Chapter one.")
        raw = archive({"ComicInfo.xml": "<ComicInfo><Title>Hero</Title><Tags>Red, Blue</Tags></ComicInfo>"})
        self.assertEqual(extract("cbz", raw)["tags"], ["Red", "Blue"])
        self.assertEqual(list(extract("cbz", archive({"1.jpg": b"image"}))), ["note"])

    def test_no_guesses_from_extension_name_or_invalid_payload(self):
        for ext in ("epub", "fb2", "mobi", "pdf", "unknown"):
            self.assertEqual(list(extract(ext, b"not valid", True)), ["note"])
        self.assertEqual(list(extract("pdf", b"")), ["note"])

    @unittest.skipUnless(pymupdf, "Optional PyMuPDF unavailable")
    def test_pdf_fields_preview_and_classification_keep_provenance(self):
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 50), "ISBN 978-1-234-56789-7")
            doc.new_page().insert_text((50, 50), "Table of Contents")
            doc.set_metadata({"title": "Book One", "author": "Author", "subject": "Testing",
                              "keywords": "Testing, Blue;blue; Red"})
            data = doc.tobytes()
        shallow = extract("pdf", data)
        self.assertEqual(shallow["kind"], "PDF candidate")
        self.assertEqual(shallow["title"], "Book One")
        self.assertEqual(shallow["description"], "Testing")
        self.assertEqual(shallow["author"], "Author")
        self.assertEqual(shallow["tags"], ["Testing", "Blue", "Red"])
        self.assertEqual(shallow["pages"], 2)
        self.assert_png(shallow)
        self.assertIn("preview", shallow["cover_source"])
        deep = extract("pdf", data, True)
        for key in ("title", "description", "author", "tags", "pages", "cover"):
            self.assertEqual(deep[key], shallow[key])
        self.assertIn("Table of Contents", deep["excerpt"])
        self.assertEqual(deep["kind"], "E-book")
        self.assertIn("ISBN", deep["evidence"])

    @unittest.skipUnless(pymupdf, "Optional PyMuPDF unavailable")
    def test_pdf_xmp_complements_info_and_bad_xmp_preserves_known_fields(self):
        with pymupdf.open() as doc:
            doc.new_page()
            doc.set_metadata({"title": "Info title", "keywords": "Existing"})
            doc.set_xml_metadata("""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                xmlns:dc="http://purl.org/dc/elements/1.1/">
              <rdf:Description dc:identifier="urn:test" dc:language="en">
                <dc:title>Different title</dc:title>
                <dc:creator><rdf:Seq><rdf:li>A</rdf:li><rdf:li>B</rdf:li></rdf:Seq></dc:creator>
                <dc:publisher><rdf:Bag><rdf:li>Test Press</rdf:li></rdf:Bag></dc:publisher>
                <dc:subject><rdf:Bag><rdf:li>Nature</rdf:li></rdf:Bag></dc:subject>
              </rdf:Description></rdf:RDF>""")
            result = extract("pdf", doc.tobytes(deflate=True))
            self.assertEqual(result["title"], "Info title")
            self.assertEqual(result["author"], "A; B")
            self.assertEqual(result["publisher"], "Test Press")
            self.assertEqual(result["identifier"], "urn:test")
            self.assertEqual(result["language"], "en")
            self.assertEqual(result["tags"], ["Existing", "Nature"])
            doc.set_xml_metadata("<!DOCTYPE x><x/>")
            result = extract("pdf", doc.tobytes())
            self.assertEqual(result["title"], "Info title")
            self.assertIn("XMP", result["note"])

    @unittest.skipUnless(pymupdf, "Optional PyMuPDF unavailable")
    def test_pdf_no_metadata_invoice_and_encryption(self):
        with pymupdf.open() as doc:
            doc.new_page()
            blank = extract("pdf", doc.tobytes(), True)
            self.assertNotIn("title", blank)
            self.assertEqual(blank["kind"], "PDF candidate")
            self.assertIn("No selectable text", blank["note"])
            doc[0].insert_text((50, 50), "Invoice 100\nTotal 5")
            self.assertEqual(extract("pdf", doc.tobytes(), True)["kind"], "Document")
            locked = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,
                                 owner_pw="fixture", user_pw="fixture")
            result = extract("pdf", locked, True)
            self.assertEqual(list(result), ["note"])
            self.assertIn("Encrypted", result["note"])
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 50), "ISBN 978-1-234-56789-1\nChapter 1")
            self.assertEqual(extract("pdf", doc.tobytes(), True)["kind"], "PDF candidate")
