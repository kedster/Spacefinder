"""Generated channel observations only. Never open host event logs in tests."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import index_graph as graph
import spacefinder_graph as reader
import windows_context as win


class WindowsContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.start = self.now - timedelta(minutes=3)
        self.process = dict(name="Example", process_id=123, started=self.start.isoformat(),
                            command_line="private arguments")
        self.event = dict(provider="Example", level=3, event_id=5, record_id=1,
                          event_time=self.start.isoformat(), message="private text")
        self.batch = dict(System=[self.event], Application=[], Processes=[self.process])

    def test_windows_round_trip_timestamps(self):
        self.assertEqual(win.instant("2026-12-15T23:57:02.0123456Z"), "2026-12-15T23:57:02.012Z")
        row = dict(self.process, started="2026-12-15T17:57:02.0123456-06:00")
        item = win.observation("Processes", row, win.vp.utc(self.now))
        self.assertEqual(item["started"], "2026-12-15T23:57:02.012Z")

    def test_provider_namespace_and_path_exclusions(self):
        for name in ("Example/Runtime", "Example"):
            item = win.observation("System", dict(self.event, provider=name), win.vp.utc(self.now))
            self.assertEqual(item["provider"], name)
        for name in ("//server/folder", "C:/path", "file:///doc", "../folder", "/absolute"):
            with self.assertRaises(ValueError):
                win.observation("System", dict(self.event, provider=name), win.vp.utc(self.now))

    def test_rollover_recovery_and_pid_reuse(self):
        path = self.home / "observations.db"
        with closing(sqlite3.connect(path)) as db, db:
            win.initialize(db)
            win.update(db, self.batch, self.now)
            win.update(db, self.batch, self.now)
            self.assertEqual(db.execute("SELECT count(*) FROM items").fetchone()[0], 5)
        with closing(sqlite3.connect(path)) as db, db:
            info = win.update(db, {}, self.now + timedelta(minutes=1))
            self.assertTrue(all(x["state"] == "stale" for x in info.values()))
            self.assertEqual(db.execute("SELECT count(*) FROM items WHERE kind='alert'").fetchone()[0], 1)
            self.batch["System"] = [dict(self.event, event_time=self.now.isoformat())]
            self.batch["Processes"] = [dict(self.process, started=self.now.isoformat())]
            info = win.update(db, self.batch, self.now + timedelta(minutes=2))
            self.assertEqual(info["System"]["gap"], "log_rotated")
            self.assertEqual(info["Processes"]["state"], "ready")
            keys = {json.loads(row[0])["process_key"] for row in
                    db.execute("SELECT payload FROM items WHERE kind='process'")}
            self.assertEqual(len(keys), 2)
            self.assertEqual(db.execute("SELECT count(*) FROM items WHERE kind='alert'").fetchone()[0], 2)
            self.assertFalse(db.execute("SELECT 1 FROM items WHERE payload LIKE '%private%'").fetchone())
            win.update(db, {}, self.now + timedelta(hours=25))
            self.assertEqual(db.execute("SELECT count(*) FROM items").fetchone()[0], 3)

    def test_access_failure_exclusions_and_retained_checkpoint(self):
        with closing(sqlite3.connect(":memory:")) as db:
            win.initialize(db)
            info = win.update(db, dict(System=[dict(self.event, private=True),
                                              dict(self.event, encrypted=True)]), self.now)
            self.assertEqual(info["System"]["state"], "partial")
            self.assertEqual(info["Application"]["state"], "unavailable")
            self.assertEqual(db.execute("SELECT count(*) FROM items").fetchone()[0], 3)
        saved = win.publish(self.home, None, graph.checksum, lambda: self.batch)
        new = win.publish(self.home, saved, graph.checksum, lambda: {})
        self.assertEqual(new["counts"]["alert"], 1)
        self.assertEqual(new["coverage"]["System"]["state"], "stale")
        path = self.home / ("windows-"+new["digest"]+".sqlite")
        path.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            win.publish(self.home, new, graph.checksum, lambda: self.batch)

    def test_paged_queries_and_provenance_cross_boundary(self):
        self.batch["System"] = [dict(self.event, record_id=i) for i in range(103)]
        info = win.publish(self.home, None, graph.checksum, lambda: self.batch)
        files = self.home / "files.sqlite"
        with closing(sqlite3.connect(files)) as db, db:
            graph.schema(db, "a"*32)
            db.execute("INSERT INTO catalogs(catalog) VALUES('desktop')")
            db.execute("INSERT INTO nodes(id,catalog,kind,name) VALUES(19,'desktop','file','one')")
        context = self.home / ("windows-"+info["digest"]+".sqlite")
        with closing(sqlite3.connect(context)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rdf WHERE predicate=?",
                                        (graph.NS+"event_id",)).fetchone()[0], 103)
        paths = files, context, win.FIELDS
        fields = dict(graph.TYPES, **win.FIELDS, record="text")
        source = dict(snapshot_id="a"*32, graph_digest=hashlib.sha256(b"snapshot").hexdigest(),
                      source_id="spacefinder", applied_revision="b"*64)
        for term, expected in (("@all", 108), ("@events", 103), ("@alerts", 103),
                               ("@processes", 1), ("@coverage", 3), ("event_id", 103), ("@files", 1)):
            seen, start = set(), 0
            while True:
                cards = reader.lookup(paths, source, fields, term, start)
                page, cursor = reader.page([], cards, start, "spacefinder")
                seen.update(c["evidence_id"] for c in page)
                if not cursor:
                    break
                self.assertGreater(int(cursor), start)
                start = int(cursor)
            self.assertEqual(len(seen), expected, term)
            self.assertEqual(reader.lookup(paths, source, fields, "", evidence_id=page[-1]["evidence_id"]),
                             page[-1:])
        self.assertEqual(len(reader.lookup(paths, source, fields, "@all", 100, keyset=False)), 8)
