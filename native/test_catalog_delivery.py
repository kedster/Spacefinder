"""#16 isolated upgrade and restore check: python -B native/test_catalog_delivery.py -v"""
from contextlib import closing
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

import catalog_delivery as delivery
import index_graph as graph
import scan_core
import vortex_publisher as vp


HERE = Path(__file__).resolve().parent
NODE = shutil.which("node")


def fixture(path, count=107):
    with closing(sqlite3.connect(path)) as db, db:
        for ddl in scan_core.SCHEMA:
            db.execute(ddl)
        db.executescript("""
            INSERT INTO meta VALUES('fixture',12345);
            INSERT INTO scan_info VALUES('{"roots":["fixture"]}',0,0,'[]');
            CREATE TABLE inventory_receipt(source,generation,revision,scanned);
            INSERT INTO inventory_receipt VALUES(randomblob(16),1,randomblob(16),12345);
            CREATE TABLE inventory_keys(dir,name,identity,PRIMARY KEY(dir,name)) WITHOUT ROWID;
            CREATE TABLE inventory_attributes(identity BLOB,field TEXT,value TEXT,
                         PRIMARY KEY(identity,field)) WITHOUT ROWID;
        """)
        db.execute("""INSERT INTO dirs(id,parent,name,path,file_count,own_count,depth,seen)
                      VALUES(1,0,'fixture','fixture',?,?,0,1)""", (count, count))
        for i in range(count):
            name = ["README", "Sample.mkv"][i] if i < 2 else f"item-{i}.txt"
            ext = Path(name).suffix[1:]
            db.execute("INSERT INTO inventory_keys VALUES(1,?,?)", (name, i.to_bytes(16, "big")))
            db.execute("INSERT INTO files VALUES(1,?,?,?,?,?,10000,11000,?)",
                       (name, name.lower(), ext, scan_core.EXT_CAT.get(ext, "Other"), i, i % 2))


class Receiver:
    """Independently stage a full or incremental delivery before advancing."""
    def __init__(self):
        self.rows = {}
        self.snapshot = None

    def send(self, message):
        if message["kind"] == "begin":
            if self.snapshot not in (message["base"], message["snapshot"]):
                raise ValueError("wrong base")
            self.start = message
            self.pending = self.rows.copy()
            self.seen = set()
            self.pages = 0
            return
        if message["snapshot"] != self.start["snapshot"]:
            raise ValueError("wrong snapshot")
        if message["kind"] == "page":
            if message["index"] != self.pages:
                raise ValueError("out of sequence")
            self.pages += 1
            for event in message["events"]:
                key = event["id"]
                if key in self.seen:
                    raise ValueError("duplicate item")
                self.seen.add(key)
                if event["op"] == "remove":
                    self.pending.pop(key, None)
                else:
                    self.pending[key] = event["values"]
            return
        h = hashlib.sha256()
        for key, values in sorted(self.pending.items()):
            h.update(bytes.fromhex(key))
            h.update(hashlib.sha256(vp.encode(values)).digest())
        if (len(self.pending) != self.start["records"] or message["pages"] != self.pages
                or message["changes"] != len(self.seen) or message["proof"] != h.hexdigest()):
            raise ValueError("incomplete readback")
        self.rows, self.snapshot = self.pending, message["snapshot"]
        return h.hexdigest()


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.src = self.home / "desktop.sqlite"
        self.checkpoint = self.home / "checkpoint.sqlite"
        self.receiver = Receiver()
        fixture(self.src)

    def send(self, **kwargs):
        return delivery.deliver(self.src, "desktop", self.checkpoint, self.receiver.send, **kwargs)

    def test_backfill_move_edit_remove_retry_restore(self):
        untouched = graph.checksum(self.src)
        full = self.send()
        self.assertEqual(graph.checksum(self.src), untouched)
        self.assertEqual((full["pages"], full["changes"]), (2, 107))
        old = self.receiver.rows
        schema = self.receiver.start["schemaRevision"]
        ids = {v["name"]: k for k, v in old.items()}
        self.assertIs(old[ids["README"]]["system_file"], False)
        self.assertIs(old[ids["Sample.mkv"]]["system_file"], True)
        with closing(sqlite3.connect(self.src)) as db, db:
            db.executemany("INSERT INTO inventory_attributes VALUES(?,?,?)",
                           [(i.to_bytes(16, "big"), "score", str(i)) for i in (0, 1)])
            db.execute("INSERT INTO inventory_attributes VALUES(zeroblob(16),'unapproved','true')")
        optional = {"score": "integer"}
        self.assertEqual(self.send(optional=optional)["changes"], 2)
        self.assertNotEqual(self.receiver.start["schemaRevision"], schema)
        row = self.receiver.rows[ids["README"]]
        self.assertEqual(row, dict(old[ids["README"]], score=0))
        self.assertIs(type(row["score"]), int)
        self.assertEqual(self.receiver.rows[ids["item-2.txt"]], old[ids["item-2.txt"]])
        self.src = self.src.rename(self.home / "relocated.sqlite")
        self.assertEqual(self.send(optional=optional)["changes"], 0)
        with closing(sqlite3.connect(self.src)) as db, db:
            db.executescript("""
                UPDATE files SET name='renamed',size=20 WHERE name='README';
                UPDATE inventory_keys SET name='renamed' WHERE name='README';
                DELETE FROM files WHERE name='item-2.txt';
                DELETE FROM inventory_keys WHERE name='item-2.txt';
                UPDATE dirs SET own_count=106,file_count=106;
                UPDATE inventory_receipt SET generation=2,revision=randomblob(16);
            """)
        original = self.checkpoint.read_bytes()
        def lost_ack(message):
            self.receiver.send(message)
        with self.assertRaisesRegex(vp.Incomplete, "readback_failed"):
            delivery.deliver(self.src, "desktop", self.checkpoint, lost_ack, optional)
        self.assertEqual(original, self.checkpoint.read_bytes())
        self.assertEqual(self.send(optional=optional)["changes"], 2)
        self.assertEqual(self.send(optional=optional)["changes"], 0)
        self.assertEqual(self.receiver.rows[ids["README"]]["name"], "renamed")
        self.assertNotIn(ids["item-2.txt"], self.receiver.rows)
        rebuilt = Receiver()
        delivery.deliver(self.src, "desktop", self.home / "rebuilt", rebuilt.send, optional)
        self.assertEqual(self.receiver.rows, rebuilt.rows)
        self.assertEqual(self.receiver.snapshot, rebuilt.snapshot)

    def test_unavailable_gap_duplicate_legacy_leave_last_checkpoint(self):
        self.send()
        original = self.checkpoint.read_bytes()
        portable = self.home / "portable.sqlite"
        fixture(portable)
        other = Receiver()
        delivery.deliver(portable, "portable", self.home / "second", other.send)
        self.assertTrue(self.receiver.rows.keys().isdisjoint(other.rows))
        offline = self.src.rename(self.home / "offline")
        with self.assertRaisesRegex(vp.Incomplete, "unavailable"):
            self.send()
        self.assertFalse(self.src.exists())
        self.assertEqual(original, self.checkpoint.read_bytes())
        offline.rename(self.src)
        for sql, reason in [
            ("UPDATE scan_info SET skipped=1", "incomplete_scan"),
            ("UPDATE inventory_keys SET identity=zeroblob(16)", "duplicate_identity"),
            ("DELETE FROM inventory_keys", "missing_stable_identity"),
            ("DROP TABLE inventory_receipt", "missing_stable_identity"),
            ("UPDATE inventory_keys SET identity=randomblob(16) WHERE name='README'", "unconfirmed_removal"),
            ("UPDATE inventory_receipt SET source=randomblob(16)", "discontinuity")]:
            with self.subTest(reason=reason):
                backup = self.home / "backup"
                shutil.copy2(self.src, backup)
                with closing(sqlite3.connect(self.src)) as db, db:
                    db.execute(sql)
                with self.assertRaisesRegex(vp.Incomplete, reason):
                    self.send()
                self.assertEqual(original, self.checkpoint.read_bytes())
                backup.replace(self.src)
        self.assertEqual(self.send()["changes"], 0)

    def test_reject_duplicate_missing_last_page_and_wrong_type(self):
        messages = []
        with self.assertRaisesRegex(vp.Incomplete, "readback_failed"):
            delivery.deliver(self.src, "desktop", self.checkpoint, messages.append)
        duplicate = copy.deepcopy(messages)
        duplicate[-2]["events"][0] = duplicate[1]["events"][0]
        for sequence in (duplicate, messages[:-2]+messages[-1:]):
            with self.assertRaises(ValueError):
                for message in sequence:
                    self.receiver.send(message)
            self.assertFalse(self.receiver.rows)
        with closing(sqlite3.connect(self.src)) as db, db:
            db.execute("INSERT INTO inventory_attributes VALUES(zeroblob(16),'score','true')")
        with self.assertRaisesRegex(vp.Incomplete, "invalid_integer"):
            self.send(optional={"score":"integer"})
        self.assertEqual(self.send()["changes"], 107)

    @unittest.skipUnless(NODE, "Node required for signed V2 readback")
    def test_signed_seven_fields_clean_reinstall(self):
        permit = dict(sourceId=vp.SOURCE, scopeId="fixture", policyRevision="p", authorityRevision="a",
                      fieldRegistryVersion=vp.PROFILE, fields=vp.field_rules(vp.FIELD_TYPES))
        public, key = vp.crypto(NODE, create=True)
        stamp = "2026-01-01T00:00:00.000Z"
        rows = [(vp.digest(i), dict(name=name, extension=Path(name).suffix[1:] or "(no extension)",
                category="Videos" if i == 1 else "Other", modified=stamp, accessed=stamp,
                size=str(i), system_file=bool(i % 2)))
                for i, name in enumerate(["README", "Sample.mkv"]+[f"item-{n}.txt" for n in range(30)])]
        expected = {record: {field: dict(type=kind, evidenceId=vp.digest(["fixture",record,field]),
                            value=int(values[field]) if field == "size" else values[field])
                            for field, kind in vp.FIELD_TYPES.items()} for record,values in rows}
        body = vp.snapshot(permit, rows, 1, stamp)
        self.assertEqual(len(body["pages"]), 3)
        vp.reconcile(body, permit, rows)

        def readback(adapter, data):
            payload = vp.b64(vp.encode(data))
            packet = dict(payload=payload, signature=vp.crypto(NODE, payload=payload, secret=key))
            return subprocess.run([NODE, adapter], capture_output=True, timeout=20,
                                  input=vp.encode(dict(packet=packet, publicKey=public, scopeId="fixture")))

        for version in ("install", "reinstall"):
            adapter = self.home / (version + ".mjs")
            shutil.copyfile(HERE / "verify-delivery.mjs", adapter)
            result = readback(adapter, body)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(vp.encode(json.loads(result.stdout)), vp.encode(expected))
        self.assertIn(b"missing page", readback(adapter, dict(body,pages=body["pages"][:-1])).stderr)
        rows[0][1]["size"] = str(2**53)
        self.assertIn(b"unsafe size", readback(adapter, vp.snapshot(permit, rows, 2, stamp)).stderr)

    @unittest.skipUnless(os.name == "nt" and NODE, "Windows DPAPI and Node required for indexed upgrade")
    def test_indexed_reinstall_direct_query_and_disconnected_registration(self):
        app, inbox = self.home / "app", self.home / "inbox"
        app.mkdir()
        inbox.mkdir()
        (app / "README").touch()
        (app / "extra.txt").touch()
        grant = vp.register(self.home, app, ["README"], inbox, NODE, fields=vp.FIELD_TYPES)
        portable = self.home / "portable.sqlite"
        fixture(portable)
        registration = dict(scopeId="fixture", sources={"desktop":str(self.src), "portable":str(portable)})
        vp.save(self.home / "indexes.json", registration)
        config = dict(root=str(self.home), sources=dict(spacefinder=dict(version=graph.PROFILE)),
                      indexBinding=dict(scopeId="fixture", publicKey=grant["publicKey"],
                                        catalogs=["desktop","installation","portable"]))
        code = """
            import {acceptIndex} from './spacefinder-index.mjs';
            import fs from 'node:fs';
            const save=(p,data)=>fs.writeFileSync(p,JSON.stringify(data));
            const head=await acceptIndex(JSON.parse(fs.readFileSync(0)),()=>true,save);
            save('spacefinder.head.json',head);
        """
        def reinstall():
            for name in ("spacefinder-index.mjs", "spacefinder_graph.py"):
                shutil.copyfile(HERE / name, self.home / name)
            result = subprocess.run([NODE,"--input-type=module","-e",code], input=vp.encode(config),
                                    cwd=self.home, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, "indexed receipt adapter rejected delivery")
            reader = runpy.run_path(str(self.home / "spacefinder_graph.py"))
            head = json.loads((self.home / "spacefinder.head.json").read_bytes())
            self.assertEqual(set(head["catalogs"]), set(config["indexBinding"]["catalogs"]))
            source = dict(head["receipt"], source_id="spacefinder")
            fields = dict(graph.TYPES, record="text")
            path = reader["graph_path"](self.home, head)
            cards, offset = [], 0
            while True:
                hits = reader["lookup"](path, source, fields, "@files", offset)
                page, cursor = reader["page"]([], hits, offset, "spacefinder")
                cards.extend(page)
                if cursor is None:
                    break
                self.assertGreater(int(cursor), offset)
                offset = int(cursor)
            self.assertEqual(len(cards), 215)
            self.assertEqual(len({c["evidence_id"] for c in cards}), len(cards))
            last = cards[-1]["evidence_id"]
            self.assertEqual(reader["lookup"](path,source,fields,"",evidence_id=last), cards[-1:])
            records = [json.loads(card["typed_value"]["value"]) for card in cards]
            self.assertEqual({r["catalog"] for r in records if r["name"] == "Sample.mkv"},
                             {"desktop","portable"})
            self.assertEqual([r["name"] for r in records if r["catalog"]=="installation"], ["README"])
            self.assertTrue(all(type(r["size"]) is int and type(r["system_file"]) is bool for r in records))
            # Parent IRIs bind to this particular snapshot. Compare persistent
            # identities and the seven observed values across the adapter upgrade.
            return [{k:r[k] for k in ("catalog", "identity", *vp.FIELD_TYPES)} for r in records]

        graph.refresh(self.home)
        original = reinstall()
        signed = inbox / "spacefinder-index.json"
        saved = signed.read_bytes()
        moved = portable.rename(self.home / "moved.sqlite")
        with self.assertRaises((OSError, vp.Incomplete)):
            graph.refresh(self.home)
        self.assertEqual(signed.read_bytes(), saved)
        self.assertTrue((self.home / "index-failure.json").exists())
        registration["sources"]["portable"] = str(moved)
        vp.save(self.home / "indexes.json", registration)
        graph.refresh(self.home)
        self.assertEqual(reinstall(), original)
        self.assertFalse((self.home / "index-failure.json").exists())


if __name__ == "__main__":
    if not NODE or os.name != "nt":
        raise SystemExit("Full deployment check requires Node and Windows DPAPI")
    unittest.main()
