"""Generated owner and receiver fixtures for SpaceFinder issue #13."""
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import evidence_transfer as transfer
import transfer_registry as registry
from context_catalog import Observation
from context_sources import FileSource, Sources


def sha(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


def read_full(path):
    """Independent fixture reader. It needs only the completed private artifact."""
    *pages, manifest = [json.loads(line) for line in path.read_bytes().splitlines()]
    return manifest, pages, [event for page in pages for event in page["events"]]


def records(events):
    return {e["evidenceId"]: {k: v for k, v in e.items() if k != "ordinal"} for e in events}


def iter_empty_snapshot():
    # A prematurely stopped iterator has no completion receipt.
    yield from ()


def replay(previous, base, full, before, changes):
    """Apply fixture changes without access to the rebuilt receiver's records."""
    keys = ("schemaVersion", "producer", "sourceId", "scope")
    if (previous["snapshotId"] != base or full.get("snapshotStatus") != "completed"
            or full.get("mode") != "full" or any(previous[k] != full.get(k) for k in keys)):
        raise ValueError("wrong base or scope")
    staged = before.copy()
    for ordinal, change in enumerate(changes):
        key = change["evidenceId"]
        old = staged.get(key)
        if change["ordinal"] != ordinal or not old or old["recordId"] != change["recordId"]:
            raise ValueError("unexpected fixture change")
        if change["op"] == "tombstone":
            if (change["previousEvidenceRevision"] != old["evidenceRevision"]
                    or change["reason"] not in ("removed", "withdrawn")):
                raise ValueError("wrong tombstone revision or reason")
            del staged[key]
        elif change["op"] == "upsert":
            staged[key] = {k: v for k, v in change.items() if k != "ordinal"}
        else:
            raise ValueError("unknown fixture operation")
    if len(staged) != full["eventCount"]:
        raise ValueError("incomplete replay")
    return staged


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "private-folder"
        self.root.mkdir()
        self.other = self.base / "second-folder"
        self.other.mkdir()
        self.names = {"Alpha", "Bravo", "Caf\u00e9", "Delta"}
        for name in self.names | {"hidden-sentinel"}:
            (self.root / name).write_text("body-sentinel")
        (self.other / "second-sentinel").touch()
        self.index = self.base / "catalog.sqlite"
        self.s = Sources(self.index)
        self.addCleanup(self.s.close)
        self.db = self.s.db
        self.s.register("local-a", "folder", self.root)
        self.s.register("local-b", "folder", self.other)
        self.assertEqual([r["state"] for r in self.s.refresh_all()], ["current", "current"])
        self.request = dict(recipient="fixture-consumer", purpose="test")
        self.expires = datetime.now(timezone.utc) + timedelta(days=1)
        self.generation, visible = registry.reviewable(self.db, "local-a")
        self.reviewed = {key: name for key, name in visible.items() if name in self.names}
        self.scope = self.approve(self.reviewed)

    def approve(self, names, size=2):
        return registry.approve(self.db, "local-a", self.generation, names, page_size=size,
                                expires=self.expires, **self.request)

    def publish(self):
        return transfer.publish(self.index, self.scope, **self.request)

    def path(self, manifest):
        return self.base / ("evidence-" + manifest["snapshotId"] + ".jsonl")

    def refresh(self):
        self.assertEqual(self.s.refresh("local-a")["state"], "current")

    def test_full_contract_exact_projection_and_replay_without_source_access(self):
        before = self.index.read_bytes()
        # No filesystem access beneath either enrolled source during export.
        original = Path.stat

        def guarded(path, *args, **kwargs):
            for root in (self.root, self.other):
                if path == root or root in path.parents:
                    self.fail("export inspected an original file")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", guarded), patch("os.listdir", side_effect=AssertionError):
            issued = self.publish()
            self.assertEqual(self.publish(), issued)
            self.assertEqual(transfer.verify(self.index, self.scope, **self.request), issued)
        self.assertEqual(before, self.index.read_bytes())
        path = self.path(issued)
        self.assertEqual(list(self.base.glob("*.jsonl")), [path])
        manifest, pages, events = read_full(path)
        self.assertEqual(manifest, issued)
        self.assertEqual([len(p["events"]) for p in pages], [2, 2])
        self.assertEqual([e["ordinal"] for e in events], list(range(4)))
        self.assertEqual(len(records(events)), 4)
        self.assertEqual({e["recordId"] for e in events}, self.reviewed.keys())
        self.assertEqual({e["value"]["value"] for e in events}, self.names)
        self.assertEqual(manifest["eventCount"], 4)
        self.assertEqual(manifest["state"], "ready")
        self.assertEqual(manifest["snapshotStatus"], "completed")
        self.assertEqual(manifest["mode"], "full")
        self.assertIsNone(manifest["baseSnapshotId"])
        self.assertEqual(manifest["schemaVersion"], "1.0.0")
        self.assertEqual(manifest["producer"], "spacefinder")
        self.assertTrue(manifest["completedAt"].endswith("Z"))
        scope = manifest["scope"]
        self.assertEqual(scope["profile"], "inventory-name-v1")
        self.assertEqual(scope["scopeId"], self.scope)
        self.assertEqual(manifest["pageDigests"], [p["pageDigest"] for p in pages])
        self.assertEqual(manifest.pop("snapshotDigest"), sha(manifest))
        for index, page in enumerate(pages):
            for key in ("schemaVersion", "producer", "sourceId", "scope", "snapshotId"):
                self.assertEqual(page[key], manifest[key])
            self.assertEqual(page["pageIndex"], index)
            self.assertEqual(page.pop("nextCursor") is None, index == 1)
            self.assertEqual(page.pop("pageDigest"), sha(page))
        for event in events:
            self.assertEqual(event["op"], "upsert")
            self.assertEqual(event["fieldId"], "name")
            self.assertEqual(event["value"]["type"], "text")
            self.assertEqual(event["provenance"]["origin"], "observed")
            self.assertEqual(event["provenance"]["extractor"], "inventory")
            self.assertEqual(event["evidenceDigest"], sha([
                "1.0.0", "spacefinder", manifest["sourceId"], self.scope, scope["policyRevision"],
                event["recordId"], event["recordRevision"], event["evidenceId"],
                event["evidenceRevision"], "name", event["value"], event["provenance"]]))
        data = path.read_text(encoding="utf8")
        for forbidden in ("sentinel", "private-folder", "local-a", "local-b", "fixture-consumer",
                          "file:", "Path", "location", "password", "source URI", "filename"):
            self.assertNotIn(forbidden, data)
        for row in self.db.execute("SELECT id FROM files"):
            self.assertNotIn(row[0], data)

    def test_rescan_update_removal_and_clean_rebuild(self):
        first, _, events = read_full(self.path(self.publish()))
        original = records(events)
        self.refresh()
        repeat, _, events = read_full(self.path(self.publish()))
        self.assertNotEqual(first["snapshotId"], repeat["snapshotId"])
        self.assertEqual(records(events), original)
        maintained = replay(first, first["snapshotId"], repeat, original, [])
        self.assertEqual(maintained, records(events))
        # Model a filesystem with a stable birth timestamp on hosts that
        # otherwise only expose change time after a rename.
        previous = self.db.execute(
            "SELECT continuity FROM transfer_identity WHERE name='Alpha'").fetchone()[0]
        (self.root / "Alpha").rename(self.root / "Edited")
        (self.root / "Bravo").unlink()
        observe = registry.Inventory.observe

        def observe_birth(inventory, rel, info):
            if rel == "Edited":
                info = SimpleNamespace(st_dev=info.st_dev, st_ino=info.st_ino,
                                       st_birthtime_ns=int(previous.rsplit(":", 1)[1]))
            observe(inventory, rel, info)

        with patch.object(registry.Inventory, "observe", observe_birth):
            self.refresh()
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        generation, names = registry.reviewable(self.db, "local-a")
        changed = {k: v for k, v in names.items() if v == "Edited"}
        self.assertEqual(self.reviewed[next(iter(changed))], "Alpha")
        registry.confirm_changes(self.db, self.scope, generation, changed)
        latest, _, events = read_full(self.path(self.publish()))
        # Drive the fixture from the two known operations, never by copying
        # the expected full result or inferring removals from missing rows.
        bravo = next(e for e in maintained.values() if e["value"]["value"] == "Bravo")
        removed = {"op": "tombstone", "ordinal": 0, "recordId": bravo["recordId"],
                   "evidenceId": bravo["evidenceId"], "reason": "removed",
                   "previousEvidenceRevision": bravo["evidenceRevision"]}
        edit = dict(next(e for e in events if e["value"]["value"] == "Edited"), ordinal=1)
        prior = maintained[edit["evidenceId"]]
        self.assertEqual(prior["recordId"], edit["recordId"])
        self.assertNotEqual(prior["evidenceRevision"], edit["evidenceRevision"])
        changes = [removed, edit]
        base = repeat["snapshotId"]
        for bad_base, target, ops in (
            (first["snapshotId"], latest, changes),
            (base, dict(latest, scope={}), changes),
            (base, transfer.UNAVAILABLE, changes),
            (base, latest, [dict(removed, previousEvidenceRevision="obsolete"), edit]),
            (base, latest, [dict(removed, evidenceId="unknown"), edit]),
            (base, latest, []),
        ):
            with self.assertRaises(ValueError):
                replay(repeat, bad_base, target, maintained, ops)
        maintained = replay(repeat, base, latest, maintained, changes)
        rebuilt = records(events)
        self.assertEqual(len(rebuilt), 3)
        self.assertEqual(maintained, rebuilt)
        self.assertEqual(sum(original[k] == v for k, v in rebuilt.items()), 2)

    def test_default_deny_expiry_revocation_and_no_widening(self):
        for scope, recipient, purpose in [
            ("local-b", "fixture-consumer", "test"), ("unknown", "unknown", "unknown"),
            (self.scope, "unapproved", "test"), (self.scope, "fixture-consumer", "other")
        ]:
            self.assertEqual(transfer.publish(self.index, scope, recipient=recipient,
                                              purpose=purpose), transfer.UNAVAILABLE)
        self.assertFalse(list(self.base.glob("*.jsonl")))
        generation, all_names = registry.reviewable(self.db, "local-a")
        with self.assertRaises(registry.Unavailable):
            registry.confirm_changes(self.db, self.scope, generation, all_names)
        with self.assertRaises(registry.Unavailable):
            self.approve({next(iter(self.reviewed)): "unreviewed"})
        with self.assertRaises(registry.Unavailable):
            self.approve(self.reviewed, 101)
        for locator in ("../secret", "file://hidden", r"C:\private", "https://host", "x%2fy"):
            with self.assertRaises(registry.Unavailable):
                registry._check_name(locator)
        artifact = self.path(self.publish())
        saved = artifact.read_bytes()
        registry.revoke(self.db, self.scope)
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.assertEqual(transfer.verify(self.index, self.scope, **self.request), transfer.UNAVAILABLE)
        self.assertEqual(artifact.read_bytes(), saved)
        self.scope = self.approve(self.reviewed)
        with self.db:
            self.db.execute("UPDATE transfer_grant SET expires='2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)

    def test_excluded_before_metadata_and_export(self):
        self.s.catalog.exclude("source:local-a", "Alpha")
        self.s.catalog.exclude("source:local-a", "private", tree=True)
        (self.root / "private").mkdir()
        (self.root / "private" / "blocked").touch()
        self.assertEqual(self.publish()["eventCount"], 3)
        original = Path.stat

        def guard(path, *args, **kwargs):
            if path.name in ("private", "blocked", "Alpha"):
                self.fail("excluded entry inspected")
            return original(path, *args, **kwargs)

        with patch.object(Path, "stat", guard):
            self.refresh()
            self.assertEqual(self.publish()["eventCount"], 3)
        self.s.catalog.exclude("source:local-a", "Bravo", field="Name")
        self.s.catalog.correct("source:local-a", "Delta",
                               Observation("Name", "correction-sentinel", "inventory"))
        _, _, events = read_full(self.path(self.publish()))
        self.assertEqual([e["value"]["value"] for e in events], ["Caf\u00e9"])
        self.s.catalog.restore("source:local-a", "Alpha")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)

    def test_verified_empty_and_no_reuse_after_absence(self):
        for item in self.root.iterdir():
            item.unlink()
        self.refresh()
        empty, pages, events = read_full(self.path(self.publish()))
        self.assertEqual((empty["state"], empty["eventCount"], pages, events), ("empty", 0, [], []))
        (self.root / "Alpha").touch()
        self.refresh()
        _, visible = registry.reviewable(self.db, "local-a")
        self.assertTrue(set(visible).isdisjoint(self.reviewed))
        self.assertEqual(self.publish()["state"], "empty")
        self.s.remove("local-a")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.assertEqual(self.db.execute("SELECT count(*) FROM transfer_grant").fetchone()[0], 0)

    def test_reopen_preserves_grant_and_rejects_obsolete_or_missing_coverage(self):
        original = self.publish()
        self.s.close()
        self.s = Sources(self.index)
        self.addCleanup(self.s.close)
        self.db = self.s.db
        self.assertEqual(self.publish(), original)
        self.refresh()
        with self.assertRaises(registry.Unavailable):
            self.approve(self.reviewed)
        current = self.publish()
        self.assertEqual(current["sourceId"], original["sourceId"])
        self.assertEqual(current["scope"], original["scope"])
        self.assertNotEqual(current["snapshotId"], original["snapshotId"])
        self.assertEqual(self.db.execute(
            "SELECT generation FROM transfer_coverage WHERE source='local-a'").fetchone()[0], 2)
        prior = self.path(current).read_bytes()
        with self.db:
            self.db.execute("DELETE FROM transfer_identity WHERE source='local-a'")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.assertEqual(self.path(current).read_bytes(), prior)

    def test_incomplete_status_rolls_back_generation_and_inventory(self):
        artifact = self.path(self.publish())
        saved = artifact.read_bytes()
        before = self.s.status("local-a")
        (self.root / "New").touch()
        original = FileSource.snapshots
        partial = Observation("Extraction status", "partial", "inventory")

        def invalid_snapshot(strategy, source):
            for rel, revision, observations in original(strategy, source):
                if rel == "Alpha":
                    if case != "conflicting":
                        observations = [o for o in observations if o.field != "Extraction status"]
                    if case != "missing":
                        observations.append(partial)
                yield rel, revision, observations

        for case in ("missing", "partial", "conflicting"):
            with self.subTest(case=case), patch.object(FileSource, "snapshots", invalid_snapshot):
                status = self.s.refresh("local-a")
                self.assertEqual(status["state"], "stale")
                self.assertEqual(status["last_success"], before["last_success"])
                self.assertEqual(self.db.execute(
                    "SELECT revision FROM transfer_coverage WHERE source='local-a'"
                ).fetchone()[0], self.generation)
                self.assertIsNone(self.db.execute(
                    "SELECT 1 FROM files WHERE root='source:local-a' AND path='New'"
                ).fetchone())
                self.assertEqual(self.publish(), transfer.UNAVAILABLE)
                self.assertEqual(list(self.base.glob("*.jsonl")), [artifact])
                self.assertEqual(artifact.read_bytes(), saved)
        self.refresh()
        self.assertEqual(self.publish()["eventCount"], 4)

    def test_conflicting_stored_status_blocks_publication_despite_matching_counts(self):
        # Simulate a pre-fix generation that counted both status observations.
        with self.db:
            self.db.execute("""
                INSERT INTO raw SELECT file,'Extraction status','inventory','partial','text'
                FROM transfer_identity WHERE source='local-a' AND name='Alpha'
            """)
            self.db.execute("UPDATE context_sources SET observations=observations+1 WHERE id='local-a'")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.assertFalse(list(self.base.glob("*.jsonl")))

    def test_partial_interrupted_skipped_and_offline_preserve_last_complete(self):
        output = self.path(self.publish())
        saved = output.read_bytes()
        with patch("context_sources.islink", side_effect=lambda p, st: p.name == "Alpha"):
            self.assertEqual(self.s.refresh("local-a")["state"], "stale")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.refresh()
        with patch("context_sources.FileSource.snapshots", return_value=iter_empty_snapshot()):
            self.assertEqual(self.s.refresh("local-a")["state"], "stale")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.refresh()
        with patch("os.listdir", side_effect=PermissionError):
            self.assertEqual(self.s.refresh("local-a")["state"], "stale")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.refresh()
        with self.db:
            self.db.execute("UPDATE context_sources SET attempt='pending' WHERE id='local-a'")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.refresh()
        with self.db:
            self.db.execute("""UPDATE raw SET value='partial' WHERE field='Extraction status'
                               AND file IN (SELECT file FROM transfer_identity WHERE source='local-a')""")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.refresh()
        with patch("evidence_transfer.os.link", side_effect=OSError):
            self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.db.execute("BEGIN EXCLUSIVE")
        try:
            self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        finally:
            self.db.rollback()
        missing = self.base / "missing.sqlite"
        self.assertEqual(transfer.publish(missing, self.scope, **self.request), transfer.UNAVAILABLE)
        self.assertFalse(missing.exists())
        self.assertEqual(list(self.base.glob("*.jsonl")), [output])
        self.assertFalse(list(self.base.glob(".evidence-*")))
        self.assertEqual(output.read_bytes(), saved)
        self.assertEqual(self.publish()["eventCount"], 4)

    def test_malformed_staged_artifacts_never_commit(self):
        prior = self.path(self.publish())
        saved = prior.read_bytes()
        self.refresh()
        stage = transfer._stage

        def corrupt(stream, *args):
            stage(stream, *args)
            stream.seek(0)
            first, second, last = stream.readlines()
            if case == "missing":
                lines = [first, last]
            elif case == "duplicate":
                lines = [first, first, last]
            elif case == "reordered":
                lines = [second, first, last]
            elif case == "mixed":
                lines = [saved.splitlines(keepends=True)[0], second, last]
            elif case == "duplicate-key":
                lines = [b'{"kind":"page",' + first[1:], second, last]
            else:
                page = json.loads(first)
                manifest = json.loads(last)
                if case == "oversize":
                    page["events"] *= 51
                elif case == "cursor":
                    page["nextCursor"] = "foreign"
                elif case == "event":
                    page["events"][0]["value"]["value"] = "hidden-sentinel"
                elif case == "page":
                    page["pageDigest"] = "0" * 64
                elif case == "manifest":
                    manifest["snapshotDigest"] = "0" * 64
                elif case == "count":
                    manifest["eventCount"] = 2
                elif case == "profile":
                    manifest["scope"]["profile"] = "approved-metadata-v1"
                lines = [transfer.canonical(page) + b"\n", second,
                         transfer.canonical(manifest) + b"\n"]
            stream.seek(0)
            stream.truncate()
            stream.writelines(lines)

        for case in ("missing", "duplicate", "reordered", "mixed", "duplicate-key", "oversize",
                     "cursor", "event", "page", "manifest", "count", "profile"):
            with self.subTest(case=case), patch.object(transfer, "_stage", corrupt):
                self.assertEqual(self.publish(), transfer.UNAVAILABLE)
                self.assertEqual(list(self.base.glob("*.jsonl")), [prior])
                self.assertEqual(prior.read_bytes(), saved)
                self.assertFalse(list(self.base.glob(".evidence-*")))
        target = self.path(self.publish())
        target.write_bytes(b"inconsistent replay")
        self.assertEqual(self.publish(), transfer.UNAVAILABLE)
        self.assertEqual(target.read_bytes(), b"inconsistent replay")

    def test_all_pages_beyond_search_limit_and_page_budget(self):
        for n in range(101):
            (self.root / f"item-{n}").touch()
        self.refresh()
        self.generation, names = registry.reviewable(self.db, "local-a")
        names = {key: name for key, name in names.items() if name.startswith("item-")}
        self.scope = self.approve(names, 100)
        manifest, pages, events = read_full(self.path(self.publish()))
        self.assertEqual(manifest["eventCount"], 101)
        self.assertEqual([len(page["events"]) for page in pages], [100, 1])
        self.assertEqual(len(records(events)), 101)
        grant, coverage, rows = registry.projection(self.db, self.scope, **self.request)
        with self.assertRaises(registry.Unavailable):
            transfer._header(dict(grant, page_size=1), coverage, rows * 10)
