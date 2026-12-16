import unittest

from ebook_classify import pdf_reading_shelf


class ReadingShelfTests(unittest.TestCase):
    def test_long_report_is_still_a_report(self):
        r = pdf_reading_shelf(pages=51, kind="report")
        self.assertEqual((r.on_reading_shelf, r.pdf_category, r.reason), (True, "report", "page_count"))

    def test_threshold_is_strict_and_every_pdf_has_a_category(self):
        self.assertFalse(pdf_reading_shelf(pages=50, kind="article").on_reading_shelf)
        for pages in (None, -1, True, "51"):
            r = pdf_reading_shelf(pages=pages)
            self.assertEqual((r.on_reading_shelf, r.pdf_category), (False, "unresolved"))

    def test_verified_reading_material_can_be_short(self):
        for kind in ("manual", "guide", "book"):
            self.assertTrue(pdf_reading_shelf(pages=12, kind=kind, kind_verified=True).on_reading_shelf)
            self.assertFalse(pdf_reading_shelf(pages=12, kind=kind).on_reading_shelf)

    def test_explicit_transactional_category_and_exact_manual_reject_override(self):
        for kind in ("form", "invoice", "receipt"):
            r = pdf_reading_shelf(pages=90, kind=kind, kind_verified=True)
            self.assertEqual((r.on_reading_shelf, r.pdf_category, r.reason), (False, kind, "transactional"))
        r = pdf_reading_shelf(pages=90, kind="manual", kind_verified=True, owner_rejected=True)
        self.assertEqual((r.on_reading_shelf, r.pdf_category, r.reason), (False, "manual", "owner_rejected"))
        self.assertTrue(pdf_reading_shelf(pages=90, kind="invoice").on_reading_shelf)
