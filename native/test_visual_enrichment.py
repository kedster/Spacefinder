"""Generated packets only. The reader receives no path or configuration."""
from io import BytesIO
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import office_metadata as office
import visual_enrichment as visual

try:
    from PIL import Image, PngImagePlugin
except ImportError:
    Image = None


def read(extension, raw, deep=False):
    return visual.extract(SimpleNamespace(extension=extension), raw, deep)


def package(members):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in members.items():
            z.writestr(name, body)
    return buf.getvalue()


def docx(**extra):
    return package({
        "[Content_Types].xml": f"""<Types xmlns="{office.CT}"><Override PartName="/word/document.xml"
            ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
            </Types>""",
        "word/document.xml": "never read body",
        "docProps/core.xml": f"""<coreProperties xmlns="{office.CORE}" xmlns:dc="{office.DC}" xmlns:t="{office.DCT}">
            <dc:title>Field notes</dc:title><dc:creator>Example Author</dc:creator>
            <dc:description>Chapter 2</dc:description><keywords>Land; Sea, land</keywords>
            <t:created>2025-12-01</t:created><lastModifiedBy>private editor</lastModifiedBy></coreProperties>""",
        **extra})


class VisualMetadataTests(unittest.TestCase):
    def test_office_and_opendocument(self):
        fields = read(".DOCX", docx(), True)
        self.assertEqual(fields, dict(format="DOCX", title="Field notes", author="Example Author",
                                      description="Chapter 2", date="2025-12-01", tags=["Land","Sea"]))
        odt = package({"mimetype":"application/vnd.oasis.opendocument.text",
                       "meta.xml":f"""<o:document-meta xmlns:o="{office.ODDOC}" xmlns:m="{office.ODMETA}"
                           xmlns:dc="{office.DC}"><o:meta><dc:title>Index</dc:title>
                           <m:initial-creator>Anonymous</m:initial-creator>
                           <m:keyword>One</m:keyword><m:keyword>Two</m:keyword></o:meta></o:document-meta>"""})
        self.assertEqual(read("odt", odt), dict(format="ODT", title="Index", author="Anonymous", tags=["One","Two"]))
        self.assertIn("note", read("ods", odt))

    def test_reject_oversize_or_ambiguous_properties_and_xml_entities(self):
        dtd = '<!DOCTYPE a [<!ENTITY x SYSTEM "file:///never">]><a>&x;</a>'
        for data in (dtd.encode(), dtd.encode("utf-16"), b"x"*(office.MAX+1)):
            result = read("docx", docx(**{"docProps/core.xml":data}))
            self.assertEqual(set(result), {"note"})
            self.assertNotIn("never", result["note"])
        self.assertIn("note", read("docx", package({"docProps/core.xml":"<metadata/>"})))
        self.assertIn("note", read("docx", docx()[:-12]))

    def test_archive_summary_never_inflates_members_or_copies_names(self):
        raw = package({"nested/":"", "nested/secret.JPG":"private", "../sample.jpg":"x", "one.txt":"x"*500000})
        with patch.object(zipfile.ZipFile, "open", side_effect=AssertionError("unexpected read")):
            fields = read("zip", raw, True)
        self.assertEqual(fields["file_count"], 3)
        self.assertIn("2 JPG", fields["description"])
        self.assertNotIn("secret", str(fields))
        with patch.object(zipfile, "ZipFile") as constructor:
            self.assertIn("note", read("zip", raw[:-12]+b"\xff\xff"+raw[-10:]))
            constructor.assert_not_called()

    def test_front_matter_limits_and_no_body_as_tags(self):
        md = b'---\ntitle: "Example"\nauthor: A\ntags:\n  - red\n  - Blue\n  - RED\n---\n# Heading\nTags: body'
        self.assertEqual(read("md", md), dict(format="MD", title="Example", author="A", tags=["red","Blue"]))
        result = read("markdown", b"---\ntags: [one, 'two']\n---\n# Chapter\n")
        self.assertEqual((result["title"], result["tags"]), ("Chapter", ["one","two"]))
        self.assertEqual(read("txt", "Title: Name\nKeywords: A; B".encode("utf-16"))["tags"], ["A","B"])
        self.assertIn("note", read("txt", b"unstructured body\nTags: private"))
        self.assertIn("note", read("md", b"---\ntags: invalid"))
        self.assertIn("note", read("txt", b"Title: bad\0data"))
        self.assertIn("note", read("txt", b"x"*65536+b"\nTitle: past limit"))
        self.assertEqual(len(read("md", ("Tags: "+",".join(map(str, range(200)))).encode())["tags"]), 32)

    def test_missing_reader_bad_signature_and_unknown_type(self):
        with patch.dict(sys.modules, {"PIL":None}):
            self.assertIn("Pillow", read("jpg", b"unreadable")["note"])
        for ext in ("jpg", "zip", "pdf", "epub", "exe"):
            self.assertEqual(set(read(ext,b"private")), {"note"})

    @unittest.skipUnless(Image, "Pillow optional")
    def test_jpeg_iptc_exif_and_thumbnail_omit_gps(self):
        exif = Image.Exif()
        exif[271], exif[272] = "Camera", "Model"
        exif[40094] = "Bird;Forest".encode("utf-16le")
        exif[34853] = {1:"N", 2:(45.0,12.0,3.0)}
        exif[34665] = {36867:"2025:03:04 12:00:00"}
        buf = BytesIO()
        Image.new("RGB", (500, 200)).save(buf, "JPEG", exif=exif)
        tags = b"".join(bytes([28,2,t])+len(v).to_bytes(2,"big")+v for t,v in (
            (5,b"Portrait"), (25,b"forest"), (25,b"Leaves"), (80,b"Photographer")))
        block = b"Photoshop 3.0\0"+b"8BIM\x04\x04\0\0"+len(tags).to_bytes(4,"big")+tags
        raw = buf.getvalue()
        raw = raw[:2]+b"\xff\xed"+(len(block)+2).to_bytes(2,"big")+block+raw[2:]
        basic = read("jpg", raw)
        self.assertEqual(basic, dict(format="JPEG", width=500, height=200, camera="Camera Model",
                                     title="Portrait", author="Photographer", date="2025:03:04 12:00:00",
                                     tags=["Bird","Forest","Leaves"]))
        deep = read("jpeg", raw, True)
        self.assertEqual({k:deep[k] for k in basic}, basic)
        self.assertLessEqual(len(deep["cover"]), 96*1024)
        with Image.open(BytesIO(deep["cover"])) as thumb:
            self.assertLessEqual(max(thumb.size), 256)
            self.assertFalse(thumb.getexif())
            self.assertNotIn("photoshop", thumb.info)
        self.assertIn("note", read("png", raw))

    @unittest.skipUnless(Image, "Pillow optional")
    def test_oversize_webp_rejected_before_open(self):
        oversized = b"RIFF"+bytes(4)+b"WEBPVP8X"+bytes(8)+b"\xff"*6
        with patch.object(Image, "open") as decoder:
            self.assertEqual(set(read("webp", oversized, True)), {"note"})
            decoder.assert_not_called()

    @unittest.skipUnless(Image, "Pillow optional")
    def test_png_metadata_and_embedded_thumbnail_are_separate(self):
        info = PngImagePlugin.PngInfo()
        info.add_text("Title","Image title")
        info.add_text("Keywords","red, blue")
        buf = BytesIO()
        Image.new("RGB", (40, 20)).save(buf, "PNG", pnginfo=info)
        raw = buf.getvalue()
        self.assertEqual(read("png", raw)["tags"], ["red","blue"])
        with patch.object(visual, "_MAX_PIXELS", 100):
            self.assertEqual(set(read("png", raw, True)), {"note"})
        pack = docx(**{"docProps/thumbnail.png":raw})
        self.assertNotIn("cover", read("docx", pack))
        deep = read("docx", pack, True)
        self.assertEqual(deep["title"], "Field notes")
        self.assertIn("cover", deep)
        self.assertNotIn("Image title", str(deep))


if __name__ == "__main__":
    unittest.main()
