import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ebook_review import ReviewStore
from extension_registry import create_review_index
from scan_core import Scanner


class VerifiedShelfTests(unittest.TestCase):
    def test_projection_and_owner_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            files = base / 'stock'
            files.mkdir()
            items = []
            for name in ('known.pdf', 'changed.pdf', 'changed-same-size.pdf', 'wrong-path.pdf', 'bad-sha.pdf'):
                path = files / name
                path.write_bytes(b'old')
                identity = path.stat()
                items.append(dict(path=str(path), bytes=identity.st_size, modified_ns=identity.st_mtime_ns,
                                  sha256=hashlib.sha256(b'old').hexdigest(), title='Example', kind='pdf'))
            items[3]['path'] = str(base / 'wrong-path.pdf')
            items[4]['sha256'] = 'bad'
            (base / 'reading-shelf-verified.json').write_text(json.dumps(dict(version=1, items=items)), encoding='utf-8')
            (files / 'changed.pdf').write_bytes(b'new size')
            same = files / 'changed-same-size.pdf'
            same.write_bytes(b'new')
            import os
            os.utime(same, ns=(items[2]['modified_ns'], items[2]['modified_ns'] + 1000000000))
            stock = base / 'stock.sqlite'
            scan = Scanner(files, db_path=stock, backend='crawl')
            scan.run()
            self.assertIsNone(scan.error)
            output = base / 'review.sqlite'
            create_review_index(stock, output)
            known = str(files / 'known.pdf')
            with ReviewStore(output) as review:
                self.assertEqual([r['path'] for r in review.page('reading_shelf_verified')], [known])
                self.assertEqual(review.count('pdf_review'), 4)
                self.assertEqual(review.classification_input([known]), [])
                self.assertEqual(len(review.classification_input([str(files / 'changed.pdf')])), 1)
                review.decide(known, 'not_ebook', 'Owner corrected the shelf')
                self.assertEqual(review.count('reading_shelf_verified'), 0)
                self.assertEqual([r['decision'] for r in review.page('pdf_review', status='not_ebook')], ['not_ebook'])
                self.assertEqual(review.classification_input([known]), [])

    def test_deterministic_projection_caches_exact_identity_and_reuses_owner_override(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            files = base / "stock"
            files.mkdir()
            long_pdf = files / "long.pdf"
            long_pdf.write_bytes(b"simulated")
            short_pdf = files / "short.pdf"
            short_pdf.write_bytes(b"simulated")
            stock = base / "stock.sqlite"
            scan = Scanner(files, db_path=stock, backend="crawl")
            scan.run()
            self.assertIsNone(scan.error)
            first = base / "first.sqlite"
            with patch("extension_registry._page_metadata", return_value={
                str(long_pdf): (long_pdf.stat().st_mtime_ns, 51),
                str(short_pdf): (short_pdf.stat().st_mtime_ns, 50),
            }):
                create_review_index(stock, first)
            with ReviewStore(first) as review:
                self.assertEqual(review.count("reading_shelf_verified"), 1)
                self.assertEqual(review.count("pdf_review"), 1)
                self.assertEqual(review.classification_input([str(long_pdf)]), [])
                review.decide(str(short_pdf), "not_ebook", "Owner inspected the exact PDF")
            second = base / "second.sqlite"
            with patch("extension_registry._page_metadata", return_value={}) as probe:
                create_review_index(stock, second, previous_review=first)
                self.assertEqual(probe.call_args.args[0], [])
            with ReviewStore(second) as review:
                self.assertEqual(review.count("reading_shelf_verified"), 1)
                self.assertEqual(review.count("pdf_review", status="not_ebook"), 1)


    def test_configured_preview_refresh_reuses_source_and_previous_shelf(self):
        from review_analysis import analyze_review, approved_stock, latest_review, analysis_is_due
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            files = base / "files"
            files.mkdir()
            (files / "ambiguous.pdf").write_bytes(b"not an actual PDF")
            stock = base / "stock.sqlite"
            scan = Scanner(files, db_path=stock, backend="crawl")
            scan.run()
            self.assertIsNone(scan.error)
            output = base / "review.sqlite"
            create_review_index(stock, output)
            snapshot = output.read_bytes()
            stock_snapshot = stock.read_bytes()
            first = analyze_review(output, stock=stock)
            self.assertEqual(approved_stock(output), stock)
            self.assertEqual(latest_review(output), first)
            self.assertFalse(analysis_is_due(first))
            next_output = analyze_review(output)
            self.assertNotEqual(first, next_output)
            self.assertEqual(latest_review(output), next_output)
            self.assertEqual(output.read_bytes(), snapshot)
            self.assertEqual(stock.read_bytes(), stock_snapshot)
            with ReviewStore(next_output) as review:
                self.assertEqual(review.count("pdf_review"), 1)
