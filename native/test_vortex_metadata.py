"""Generated native inventory and signed metadata transfer checks for #13."""
import base64
import copy
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import vortex_publisher as vp
from desktop_tools import vortex_status
from scan_core import Scanner


def permit(*fields):
    return dict(sourceId=vp.SOURCE, scopeId="generated", fieldRegistryVersion=vp.PROFILE,
                authorityRevision="a", policyRevision="p", fields=vp.field_rules(fields))


def decode(data):
    return json.loads(base64.b64decode(data, validate=True))


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.permit = permit("name", "extension", "category")
        self.rows = [(vp.digest(i), dict(name=f"Movie {i}.MKV", extension="mkv", category="Videos"))
                     for i in range(101)]
        self.completed = "2026-01-01T00:00:00.000Z"

    def test_complete_pages_can_split_records_and_missing_pages_fail(self):
        body = vp.snapshot(self.permit, self.rows, 1, self.completed)
        self.assertEqual(vp.reconcile(body, self.permit, self.rows),
                         {"name":101, "extension":101, "category":101})
        pages = [decode(page) for page in body["pages"]]
        self.assertEqual([len(p["events"]) for p in pages], [100, 100, 100, 3])
        events = [e for p in pages for e in p["events"]]
        self.assertEqual(len({e["evidenceId"] for e in events}), 303)
        self.assertEqual(events[99]["recordId"], events[100]["recordId"])
        self.assertEqual(events[99]["recordRevision"], events[100]["recordRevision"])
        for bad in (body["pages"][:-1], body["pages"][::-1], body["pages"][:1] * 4):
            with self.assertRaises(vp.Incomplete):
                vp.reconcile(dict(body, pages=bad), self.permit, self.rows)

    def test_missing_and_unauthorized_values_do_not_become_null(self):
        for change in ({"extension": None}, {"location": "private"}, {"name":"subfolder/file.mkv"}):
            rows = copy.deepcopy(self.rows[:1])
            rows[0][1].update(change)
            with self.assertRaises(vp.Incomplete):
                vp.snapshot(self.permit, rows, 1, self.completed)
        del self.rows[0][1]["category"]
        with self.assertRaisesRegex(vp.Incomplete, "missing_or_unapproved_fields"):
            vp.snapshot(self.permit, self.rows, 1, self.completed)
        with self.assertRaisesRegex(vp.Incomplete, "unsupported_profile"):
            vp.approved(dict(self.permit, fieldRegistryVersion="inventory-name-v1"))
        self.permit["fields"]["extension"]["extractorRevision"] = "unknown"
        with self.assertRaisesRegex(vp.Incomplete, "unsupported_field_revision"):
            vp.approved(self.permit)

    def test_typed_fields_stable_across_single_value_edit(self):
        values = dict(size="0", system_file=False, modified=self.completed, accessed=self.completed)
        fields = permit(*values)
        def events(n):
            body = vp.snapshot(fields, [(vp.digest(1), values)], n, self.completed)
            return {e["fieldId"]:e for e in decode(body["pages"][0])["events"]}
        first = events(1)
        self.assertEqual(first["size"]["value"], {"type":"integer", "value":"0"})
        self.assertEqual(first["size"]["provenance"]["unit"], "byte")
        self.assertIs(first["system_file"]["value"]["value"], False)
        self.assertEqual(first["modified"]["value"]["type"], "timestamp")
        values["size"] = "100"
        second = events(2)
        for key in fields["fields"]:
            self.assertEqual(first[key]["evidenceId"], second[key]["evidenceId"])
            self.assertEqual(first[key]["evidenceRevision"] == second[key]["evidenceRevision"], key != "size")

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "Windows DPAPI and Node required")
    def test_native_index_to_signed_delivery_and_failure_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            app = root / "app"
            inbox = root / "inbox"
            app.mkdir()
            inbox.mkdir()
            names = ["Example.MKV", "Example.mkv.bak", "README"]
            for name in names:
                (app / name).touch()
            native = root / "source.db"
            scan = Scanner(app, db_path=native, backend="crawl")
            scan.run()
            self.assertIsNone(scan.error)
            with closing(sqlite3.connect(native)) as db:
                movie = db.execute("SELECT name,ext,cat FROM files WHERE name=?", (names[0],)).fetchone()
            self.assertEqual(movie, ("Example.MKV", "mkv", "Videos"))
            (app / "not-enrolled.mkv").touch()
            rules = ("name", "extension", "category")
            vp.register(root, app, names, inbox, shutil.which("node"), fields=rules)
            self.assertEqual(vp.refresh(root), 3)
            packet = inbox / "spacefinder.json"
            saved = packet.read_bytes()
            payload = decode(json.loads(saved)["payload"])
            self.assertEqual(payload["eligible"], 9)
            self.assertEqual(decode(payload["manifest"])["coverage"]["emittedRecords"], 3)
            with closing(sqlite3.connect(root / "inventory.sqlite")) as db:
                indexed = {key:json.loads(row) for key,row in db.execute("SELECT id,fields FROM metadata")}
            observed = {}
            for page in payload["pages"]:
                for event in decode(page)["events"]:
                    observed.setdefault(event["recordId"], {})[event["fieldId"]] = event["value"]["value"]
            self.assertEqual(observed, indexed)
            self.assertIn(dict(zip(rules, movie)), observed.values())
            self.assertNotIn("not-enrolled", str(observed))
            self.assertNotIn(str(app), str(observed))
            self.assertIn("(no extension)", {row["extension"] for row in observed.values()})
            proof = dict(snapshot_id=payload["snapshotId"], observed_revision="a", applied_revision="a",
                         field_registry_version=vp.PROFILE, applied_at=self.completed)
            vp.save(root/"spacefinder.head.json", dict(state="ready", until=time.time()*1000+60000,
                                                       count=9, receipt=proof))
            self.assertIn("3 files · 9 observations", vortex_status(root, root))
            with patch.object(vp, "reconcile", side_effect=vp.Incomplete("incomplete_coverage")):
                with self.assertRaises(vp.Incomplete):
                    vp.refresh(root)
            self.assertEqual(packet.read_bytes(), saved)
            self.assertNotIn("Connected", vortex_status(root, root))
            vp.refresh(root)
            self.assertFalse((root / "failure.json").exists())
            (app / names[0]).unlink()
            with self.assertRaises(OSError):
                vp.refresh(root)
            failure = json.loads((root / "failure.json").read_bytes())
            self.assertFalse(failure["complete"])
            self.assertEqual(failure["reason"], "incomplete_inventory")
            self.assertNotIn(names[0], str(failure))
