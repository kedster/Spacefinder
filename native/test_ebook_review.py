import sqlite3
import tempfile
import unittest
from pathlib import Path
from ebook_review import ReviewStore

class ReviewTests(unittest.TestCase):
    def test_active_index_with_pending_wal_and_reopen(self):
        from contextlib import closing
        from review_analysis import current_review
        from scan_core import Scanner, connect
        folder = self.file.parent / "books"
        folder.mkdir()
        stock = self.file.parent / "stock.db"
        (folder / "story.epub").touch()
        with closing(connect(stock)) as db:
            for expected in (1, 2):
                scanner = Scanner(folder, db_path=stock, backend="crawl")
                scanner.run()
                self.assertIsNone(scanner.error)
                path = current_review(stock)
                self.assertEqual(path, current_review(stock))
                with ReviewStore(path) as review:
                    self.assertEqual(review.count("ebook_candidate"), expected)
                (folder / "more.mobi").touch()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "review.sqlite"
        with sqlite3.connect(self.file) as conn:
            conn.executescript("""
            CREATE TABLE candidates(path TEXT PRIMARY KEY, filename TEXT, extension TEXT,
                bytes INTEGER, modified REAL, decision_route TEXT, status TEXT, reason TEXT);
            CREATE TABLE owner_decisions(path TEXT PRIMARY KEY REFERENCES candidates(path),
                decision TEXT, reason TEXT, decided_at TEXT);
            CREATE TABLE scan_receipt(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO scan_receipt VALUES('unreadable_entries','161');
            INSERT INTO candidates VALUES('Book.EPUB','Book.EPUB','epub',10,0,'ebook_candidate','format_candidate','Format');
            INSERT INTO candidates VALUES('Receipt.pdf','Receipt.pdf','pdf',10,0,'pdf_review','needs_review','Content not evaluated');
            INSERT INTO candidates VALUES('Draft.pdf','Draft.pdf','pdf',10,0,'pdf_review','needs_review','Content not evaluated');
            """)
    def test_scope_counts_and_literal_search(self):
        with ReviewStore(self.file) as db:
            self.assertEqual(db.count("pdf_review"),2)
            self.assertEqual(db.count("pdf_review","%"),0)
            self.assertEqual(db.page("ebook_candidate")[0]["filename"],"Book.EPUB")
            self.assertEqual(db.receipt()["unreadable_entries"],161)
            self.assertEqual(len(db.page("pdf_review", limit=1)),1)
    def test_manual_decisions_persist_without_changing_source_status(self):
        with ReviewStore(self.file) as db:
            with self.assertRaises(ValueError): db.decide("Book.EPUB","likely_ebook","x")
            with self.assertRaises(ValueError): db.decide("Receipt.pdf","not_ebook","")
            db.decide("Receipt.pdf","not_ebook","Manually identified as a receipt.")
        with ReviewStore(self.file) as db:
            self.assertEqual(db.count("pdf_review", status="not_ebook"),1)
            row=db.page("pdf_review", status="not_ebook")[0]
            self.assertEqual(row["status"],"needs_review")
            self.assertEqual(row["decision"],"not_ebook")
            db.decide("Receipt.pdf","needs_review","Needs another look.")
            self.assertEqual(db.count("pdf_review", status="needs_review"),2)

    def test_heuristic_and_model_metadata_do_not_override_owner(self):
        place=Path(self.tmp.name)
        for name,extension,route in (("Synthetic_Long.Title.epub","epub","ebook_candidate"),
                                      ("synthetic-long title.pdf","pdf","pdf_review")):
            p=place/name
            p.write_bytes(b"synthetic metadata fixture")
            bits=p.stat()
            with sqlite3.connect(self.file) as conn:
                conn.execute("INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?)",
                             (str(p),name,extension,bits.st_size,bits.st_mtime,route,"needs_review","seed"))
        pdf=str(place/"synthetic-long title.pdf")
        with ReviewStore(self.file) as db:
            self.assertEqual(db.classification_input([pdf]),[])
            self.assertEqual(db.db.execute("SELECT provenance FROM classifier_decisions WHERE path=?",(pdf,)).fetchone()[0],"heuristic")
            self.assertEqual(db.classification_input([pdf]),[])
            db.decide(pdf,"not_ebook","Owner knows this is a different document.")
            self.assertEqual(db.classification_input([pdf]),[])
            row=db.db.execute("SELECT * FROM candidates WHERE path=?",(pdf,)).fetchone()
            db.save_classification(row,dict(status="likely_ebook",reason="would otherwise override"))
            selected=[r for r in db.page("pdf_review",status="not_ebook") if r["path"]==pdf]
            self.assertEqual(len(selected),1)
            self.assertEqual(selected[0]["decision"],"not_ebook")
            self.assertEqual(selected[0]["provenance"],"heuristic")

    def test_model_tags_reusable_and_batch_limit(self):
        with ReviewStore(self.file) as db:
            row=db.classification_input(["Receipt.pdf","Draft.pdf","Receipt.pdf"])[0]
            db.save_classification(row,dict(status="not_ebook",kind="receipt",reason="synthetic receipt"))
            self.assertEqual(db.classification_input(["Receipt.pdf"]),[])
            saved=db.page("pdf_review",status="not_ebook")[0]
            self.assertEqual(saved["provenance"],"model")
            self.assertIn('"kind": "receipt"',saved["classifier_summary"])
