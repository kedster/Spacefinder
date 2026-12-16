import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from context_sources import Sources
from context_sources_gui import extraction_summary


class ReaderStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.folder = base / "input"
        self.folder.mkdir()
        self.sources = Sources(base / "catalog.sqlite")
        self.addCleanup(self.sources.close)
        self.sources.register("sample", "folder", self.folder, body=True)

    def test_missing_readers_retain_previous_generation_without_paths(self):
        (self.folder / "first.txt").write_text("fixture")
        original = self.sources.refresh("sample")
        self.assertEqual(original["state"], "current")
        for ext, module, deps in (("png", "PIL", ["Pillow"]),
                                  ("pdf", "context_document_engine", ["PyMuPDF", "pypdf"])):
            with self.subTest(ext=ext), patch.dict(sys.modules, {module: None}):
                extra = self.folder / ("private-name." + ext)
                extra.write_bytes(b"test")
                result = self.sources.refresh("sample")
                self.assertEqual(result["state"], "stale")
                self.assertEqual(result["last_success"], original["last_success"])
                self.assertEqual(result["records"], 1)
                for dep in deps:
                    self.assertIn(dep, result["error"])
                self.assertNotIn("private-name", result["error"])
                self.assertNotIn(str(self.folder), result["error"])
                extra.unlink()

    def test_ocr_warning_retains_native_fields_and_clears_on_retry(self):
        (self.folder / "sample.pdf").touch()
        notes = ["page:1:ocr:private-sentinel"]
        result = {"metadata": [], "visible": [{"key": "Title", "value": "Page title",
                                              "source": "pdf:native:page:1"}], "warnings": notes}
        engine = SimpleNamespace(pdf=lambda path, warnings: result, word=None)
        db = self.sources.db
        with patch.dict(sys.modules, {"context_document_engine": engine}):
            for expected in ("partial", "extracted"):
                self.assertEqual(self.sources.refresh("sample")["state"], "current")
                fields = dict(db.execute("SELECT field,value FROM raw"))
                self.assertEqual(fields["Title"], "Page title")
                self.assertEqual(fields["Extraction status"], expected)
                message = extraction_summary(db, "sample")
                self.assertNotIn("private-sentinel", message)
                self.assertEqual(extraction_summary(db, "unrelated"), "")
                if notes:
                    self.assertIn("OCR incomplete", message)
                else:
                    self.assertEqual(message, "")
                notes.clear()
