import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import vortex_publisher as vp
from desktop_tools import vortex_status


class VortexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.app = self.home / "app"
        self.app.mkdir()
        self.inbox = self.home / "inbox"
        self.inbox.mkdir()
        self.packet = self.inbox / "spacefinder.json"
        self.names = [f"component-{n}.py" for n in range(202)]
        for name in self.names + ["private.txt"]:
            (self.app / name).touch()
        self.node = shutil.which("node")

    def setup_publisher(self):
        self.grant = vp.register(self.home, self.app, self.names, self.inbox, self.node)
        self.assertEqual(vp.refresh(self.home), 202)

    def payload(self):
        return json.loads(base64.b64decode(json.loads(self.packet.read_bytes())["payload"]))

    @unittest.skipUnless(os.name == "nt" and shutil.which("node"), "Windows DPAPI and Node required")
    def test_signed_repeat_and_interrupted_refresh(self):
        self.setup_publisher()
        verify = """
        const c=require('node:crypto'), packet=JSON.parse(require('node:fs').readFileSync(0))
        const body=Buffer.from(packet.payload,'base64'), sig=Buffer.from(packet.signature,'base64')
        if(!c.verify(null,body,packet.key,sig))process.exit(1)
        body[0]^=1
        if(c.verify(null,body,packet.key,sig))process.exit(1)
        """
        packet = dict(json.loads(self.packet.read_bytes()), key=self.grant["publicKey"])
        subprocess.run([self.node, "-e", verify], input=vp.encode(packet), check=True, timeout=30)
        data = self.payload()
        pages = [json.loads(base64.b64decode(p)) for p in data["pages"]]
        self.assertEqual([len(p["events"]) for p in pages], [100, 100, 2])
        manifest = json.loads(base64.b64decode(data["manifest"]))
        self.assertEqual(manifest["pageDigests"], [p["pageDigest"] for p in pages])
        self.assertEqual(manifest.pop("manifestDigest"), vp.digest(manifest))
        self.assertEqual(manifest["coverage"]["eligibleRecords"], len(self.names))
        items = [e for p in pages for e in p["events"]]
        self.assertEqual(sorted(e["value"]["value"] for e in items), sorted(self.names))
        self.assertEqual({e["fieldId"] for e in items}, {"name"})
        self.assertEqual(len({e["evidenceId"] for e in items}), len(self.names))
        self.assertNotIn(str(self.app).encode(), vp.encode(items))
        vp.refresh(self.home)
        self.assertEqual(self.payload()["manifest"], data["manifest"])
        previous = self.packet.read_bytes()
        (self.app / self.names[0]).rename(self.app / "retired")
        with self.assertRaises(OSError):
            vp.refresh(self.home)
        self.assertEqual(previous, self.packet.read_bytes())
        (self.app / self.names[0]).touch()
        vp.refresh(self.home)
        self.assertEqual(self.payload()["generation"], data["generation"]+1)
        self.assertNotEqual(self.payload()["snapshotId"], data["snapshotId"])
        (self.home / "spacefinder.REVOKED").touch()
        with self.assertRaises(ValueError):
            vp.refresh(self.home)

    def test_pending_delivery_survives_an_overlapping_refresh(self):
        now = vp.datetime.now(vp.timezone.utc)
        self.packet.write_bytes(b"pending")
        status = dict(snapshotId="a", observedAt=vp.utc(now), expiresAt=vp.utc(now+vp.timedelta(minutes=15)),
                      packetDigest=hashlib.sha256(b"pending").hexdigest())
        vp.save(self.home / "status.json", status)
        self.assertTrue(vp.pending(self.home, self.inbox, "a", now))
        self.assertFalse(vp.pending(self.home, self.inbox, "b", now))
        self.assertFalse(vp.pending(self.home, self.inbox, "a", now+vp.timedelta(minutes=11)))
        head = dict(state="ready", receipt=dict(snapshot_id="a", observed_at="older"))
        vp.save(self.home / "spacefinder.head.json", head)
        self.assertTrue(vp.pending(self.home, self.inbox, "a", now))
        head["receipt"]["observed_at"] = status["observedAt"]
        vp.save(self.home / "spacefinder.head.json", head)
        self.assertFalse(vp.pending(self.home, self.inbox, "a", now))

    def test_escapes_are_rejected(self):
        with self.assertRaises(ValueError):
            vp.inventory(dict(root=str(self.app), components={"../private.txt": "id"}))

    def test_graph_receipt_requires_current_matching_snapshot(self):
        vp.save(self.home / "status.json", dict(snapshotId="a", eligible=202))
        proof = dict(snapshot_id="a", observed_revision="a", applied_revision="a", applied_at="now")
        head = dict(state="ready", count=202, until=time.time()*1000+60000, receipt=proof)
        def connected():
            vp.save(self.home / "spacefinder.head.json", head)
            return vortex_status(self.home, self.home).startswith("Connected")
        self.assertTrue(connected())
        proof["snapshot_id"] = "b"
        self.assertFalse(connected())
        proof["snapshot_id"] = "a"
        head["until"] = 1
        self.assertFalse(connected())
