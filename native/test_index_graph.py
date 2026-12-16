import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import index_graph as graph
import spacefinder_graph as reader
import vortex_publisher as vp
from desktop_tools import vortex_status


class IndexedGraphTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.src = self.home / "fixture.db"
        self.target = self.home / "derived.sqlite"
        self.sources = {"desktop": self.src, "portable": self.src}
        self.fields = dict(graph.TYPES, record="text")
        self.source = dict(snapshot_id="a"*32, graph_digest="b"*64, source_id="spacefinder",
                           applied_revision="c"*64)
        with closing(sqlite3.connect(self.src)) as db, db:
            db.executescript(r"""
                CREATE TABLE meta(root,scanned);
                INSERT INTO meta VALUES ('C:',12345);
                CREATE TABLE scan_info(config,skipped,links,backends);
                INSERT INTO scan_info VALUES ('{"roots":["C:"]}',1,2,'[]');
                CREATE TABLE dirs(id,parent,name,path,size,file_count,mtime,own_size,own_count,
                                  empty,depth,seen,skipped,links);
                INSERT INTO dirs VALUES(7,0,'root','C:\root',3,126,12,3,126,0,0,1,1,2);
                CREATE TABLE files(dir,name,ext,cat,size,mtime,atime,system);
                CREATE TABLE inventory_keys(dir,name,identity);
                INSERT INTO inventory_keys VALUES(7,'0.log',x'0123');
                INSERT INTO files VALUES(7,'movie.MKV','MKV','Other',9,0,0,0);
                INSERT INTO files VALUES(7,'no extension','','Other',0,0,0,0);
            """)
            db.executemany("INSERT INTO files VALUES(7,?,'log','Logs',0,17.5,2,1)",
                           [(f"{i}.log",) for i in range(124)])

    def build(self):
        return graph.build(self.target, self.sources, None, self.source["snapshot_id"])

    def fetch(self, term, start=0, eid=None):
        return reader.lookup(self.target, self.source, self.fields, term, start, eid)

    def test_every_occurrence_and_gap_including_system_logs(self):
        original = graph.checksum(self.src)
        totals = self.build()
        self.assertEqual(graph.checksum(self.src), original)
        for name in self.sources:
            self.assertEqual(totals[name]["files"], 126)
            self.assertEqual(totals[name]["skipped"], 1)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT count(DISTINCT subject) FROM rdf").fetchone()[0], 254)
            self.assertEqual(db.execute("SELECT count(*) FROM rdf WHERE predicate=? AND object=1",
                                        (graph.NS+"system_file",)).fetchone()[0], 248)
            self.assertEqual(db.execute("SELECT count(*) FROM rdf WHERE predicate=? AND object=?",
                                        (graph.NS+"path", r"C:\root\0.log")).fetchone()[0], 2)
        log = json.loads(self.fetch("@logs")[0]["typed_value"]["value"])
        self.assertEqual(log["identity"], "0123")
        self.assertTrue(log["system_file"])
        self.assertEqual(log["mtime"], 17.5)
        self.assertEqual(log["size"], 0)
        self.assertEqual(len(self.fetch("@videos")), 2)
        self.assertEqual(len(self.fetch("no extension")), 2)
        self.assertFalse(self.fetch("' OR 1=1 --"))

    def test_continuation_and_provenance_reach_last_occurrence(self):
        self.build()
        for term, count in (("@all", 254), ("@files", 252), ("@folders", 2),
                            ("@system", 248), ("@logs", 248), ("modified", 250)):
            start, ids = 0, set()
            while True:
                page, cursor = reader.page([], self.fetch(term, start), start, "spacefinder")
                ids.update(c["evidence_id"] for c in page)
                if cursor is None:
                    break
                self.assertGreater(int(cursor), start)
                start = int(cursor)
            self.assertEqual(len(ids), count)
            eid = page[-1]["evidence_id"]
            self.assertEqual(self.fetch("", eid=eid), page[-1:])
            self.assertEqual(self.fetch("", eid=eid.replace("a"*32, "b"*32)), [])

    def test_inconsistent_catalog_rejected(self):
        with closing(sqlite3.connect(self.src)) as db, db:
            db.execute("DELETE FROM files")
        with self.assertRaisesRegex(vp.Incomplete, "catalog_count_mismatch"):
            self.build()

    def test_excluded_volume_and_pause(self):
        with closing(sqlite3.connect(self.src)) as db, db:
            db.execute("UPDATE scan_info SET config=?", (json.dumps({"roots": ["h:/"]}),))
        with self.assertRaisesRegex(vp.Incomplete, "excluded_volume"):
            self.build()
        (self.home / "PAUSED").touch()
        with self.assertRaisesRegex(vp.Incomplete, "registration_paused"):
            graph.active(self.home, self.home)

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "Windows DPAPI and Node required")
    def test_signed_receiver_refresh_and_tamper(self):
        home = self.home
        inbox = home / "inbox"
        inbox.mkdir()
        app = home / "app"
        app.mkdir()
        (app / "fixture.txt").touch()
        grant = vp.register(home, app, ["fixture.txt"], inbox, shutil.which("node"))
        config = json.loads((home / "publisher.json").read_bytes())
        vp.select_fields(config, vp.FIELD_TYPES)
        vp.save(home / "publisher.json", config)
        vp.save(home / "indexes.json", dict(scopeId="scope", sources={"desktop": str(self.src)}))
        status = graph.refresh(home)
        self.assertEqual(graph.refresh(home)["generation"], 1)
        self.assertEqual(status["eligible"], 128)
        adapter = Path(__file__).with_name("spacefinder-index.mjs").resolve()
        shutil.copy2(adapter, home / adapter.name)
        vp.save(home / "config.json", dict(root=str(home), sources=dict(spacefinder=dict(version=graph.PROFILE)),
                indexBinding=dict(scopeId="scope", publicKey=grant["publicKey"], catalogs=["desktop", "installation"])))
        code = """
            import {acceptIndex} from './spacefinder-index.mjs';
            import fs from 'node:fs';
            const cfg=JSON.parse(fs.readFileSync('config.json'));
            const save=(p,data)=>fs.writeFileSync(p,JSON.stringify(data));
            save('spacefinder.head.json',await acceptIndex(cfg,()=>true,save));
        """

        def accept():
            return subprocess.run(["node", "--input-type=module", "-e", code], cwd=home,
                                  capture_output=True, timeout=20).returncode

        self.assertEqual(accept(), 0)
        self.assertIn("128 indexed records", vortex_status(home, home))
        path = inbox / ("spacefinder-" + status["digest"] + ".sqlite")
        with path.open("r+b") as f:
            f.write(b"bad")
        self.assertNotEqual(accept(), 0)
        with self.assertRaises(vp.Incomplete):
            graph.refresh(home)
        self.assertNotIn("Connected", vortex_status(home, home))


if __name__ == "__main__":
    unittest.main()
