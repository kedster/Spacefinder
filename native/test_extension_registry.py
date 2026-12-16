import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from scan_core import Scanner
from reports import file_rows
from extension_registry import classify_filename, create_review_index, normalize_extension


class ExtensionRegistryTests(unittest.TestCase):
    def test_ebook_suffix_routes_and_ambiguities(self):
        for ext in ('EPUB', 'MOBI', 'AZW', 'azw3', 'KFX', 'FB2'):
            self.assertEqual(classify_filename('test.' + ext).route, 'ebook_candidate')
        self.assertEqual(classify_filename('test.EPUB.tmp').route, 'unsupported')
        self.assertEqual(classify_filename('test.PDF').route, 'pdf_review')
        self.assertEqual(classify_filename('test.PDB').route, 'shared_format_review')
        self.assertEqual(classify_filename('test.CHM').route, 'shared_format_review')
        self.assertEqual(classify_filename('test.PNG').route, 'other')
        self.assertEqual(normalize_extension(' .EPUB '), 'epub')

    def test_stock_index_projection_is_versioned_and_separates_reviews(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            files=root/'files'
            files.mkdir()
            names=['novel.EPUB','kindle.KFX','temp.epub.tmp','manual.CHM','symbols.PDB','book.PDF','receipt.pdf','ambiguous.pdf','photo.JPG']
            for name in names:
                (files/name).write_bytes(b'this fixture is not parsed')
            stock=root/'active.sqlite'
            sc=Scanner(files,db_path=stock,backend='crawl')
            sc.run()
            self.assertIsNone(sc.error)
            with closing(sqlite3.connect(stock)) as original:
                self.assertEqual([f.name for f in file_rows(original,query='novel.EPUB')],['novel.EPUB'])
            initial=stock.read_bytes()
            (files/'receipt.pdf').unlink()  # The projection still reads only the completed index.
            output=root/'review.sqlite'
            summary=create_review_index(stock,output)
            self.assertEqual(summary,{'ebook_candidate':2,'shared_format_review':2,'pdf_review':3})
            self.assertEqual(stock.read_bytes(),initial)
            with closing(sqlite3.connect(output)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(),('ok',))
                self.assertEqual(db.execute('SELECT DISTINCT version FROM extension_registry').fetchall(),[(1,)])
                self.assertEqual(db.execute("SELECT filename FROM ebook_candidates ORDER BY filename").fetchall(), [('kindle.KFX',),('novel.EPUB',)])
                self.assertEqual(db.execute('SELECT count(*) FROM shared_format_review').fetchone(),(2,))
                self.assertEqual(db.execute('SELECT DISTINCT status FROM pdf_review').fetchall(),[('needs_review',)])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pdf_review WHERE reason LIKE 'Content not evaluated%'").fetchone(),(3,))
                self.assertEqual(db.execute('SELECT count(*) FROM owner_decisions').fetchone(),(0,))
                self.assertNotEqual(db.execute("SELECT value FROM scan_receipt WHERE key='scanned_at_epoch'").fetchone(),None)
            with self.assertRaises(FileExistsError):
                create_review_index(stock,output)

if __name__ == '__main__':
    unittest.main()
