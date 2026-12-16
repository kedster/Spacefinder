"""Issue #13 follow-on design, executable only against generated SQLite indexes.

The shipped inventory-name-v1 contract stays unchanged. This separate fixture
models a future grant containing the exact registered sources and reviewed field
map. A native inventory or Context Sources adapter would have to supply its own
complete, stable identity and visibility proof before joining the grant. Neither
adapter is enabled by this model. The owner can narrow visibility in each index.

At completion the producer pins a monotonic generation, opaque revision and
eligible projection digest per source. It stages all pages against these pins.
Only the complete set is published. The receiver gets the approved manifest
digest from a trusted channel independent of incoming bytes. No incoming field,
clock or digest grants access. The private registry and withheld counts stay
local. A failed attempt leaves the previous artifact stale. Revocation blocks
even that artifact. Removal requires an explicit producer receipt for previously
visible evidence and an exact base. Runtime deltas remain disabled.
"""
import hashlib
import json
import sqlite3
import unittest
from copy import deepcopy
from uuid import uuid4


# This fixture version has no production wire identifier. Null is an explicit
# observed value only for the optional JSON field. Missing rows are omissions.
FIELDS = {
    "name": ("text", "reviewed inventory label", "observed"),
    "size": ("integer", "logical length in bytes", "observed"),
    "traits": ("json", "reviewed synthetic attributes or explicit null", "corrected"),
}
VERSION = "fixture-1"


def opaque():
    return uuid4().hex


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def check(condition):
    if not condition:
        raise ValueError("unavailable")


def inventory():
    """Model one completed index with a restricted, read-only projection."""
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE facts(record TEXT, evidence TEXT PRIMARY KEY, revision TEXT,
                           field TEXT, value TEXT, visible INTEGER, UNIQUE(record, field));
        CREATE VIEW allowed AS SELECT record,evidence,revision,field,value
            FROM facts WHERE visible=1;
    """)
    for i in range(4):
        record = opaque()
        values = {"name": f"Item {i}", "size": i, "path": "hidden-sentinel"}
        if i < 2:
            values["traits"] = None if i == 0 else {"pages": [1, 2], "sample": True}
        for field, value in values.items():
            db.execute("INSERT INTO facts VALUES(?,?,?,?,?,?)",
                       (record, opaque(), opaque(), field, json.dumps(value), i != 3))
    db.commit()
    return db


def project(db, approved):
    check(approved and set(approved) <= FIELDS.keys())
    rows = []
    for field in sorted(approved):
        kind, _, origin = FIELDS[field]
        for record, key, revision, raw in db.execute(
                "SELECT record,evidence,revision,value FROM allowed WHERE field=? ORDER BY evidence",
                (field,)):
            value = json.loads(raw)
            check((kind == "integer" and type(value) is int and value >= 0)
                  or (kind == "text" and isinstance(value, str) and value)
                  or (kind == "json" and (value is None or isinstance(value, dict))))
            rows.append(dict(record=record, evidence=key, revision=revision, field=field,
                             value=value, kind=kind, origin=origin))
    return rows


def counts(rows, fields):
    return {field: sum(row["field"] == field for row in rows) for field in fields}


class Owner:
    """Synthetic producer registry. The grant and completed pins are private."""
    def __init__(self, indexes, grant):
        self.indexes = indexes
        self.grant = {s: frozenset(fields) for s, fields in grant.items()}
        self.scope, self.policy = opaque(), opaque()
        self.registry = (VERSION, digest(FIELDS))
        self.pins = {}
        self.last = None
        self.stale = True
        self.base = None
        self.withdrawn = False
        self.states = {s: "unavailable" for s in grant}
        self.removed = {}

    def complete(self, source, generation, removed=()):
        check(source in self.grant and not self.withdrawn)
        previous = self.pins.get(source)
        check(not previous or generation > previous["generation"])
        rows = project(self.indexes[source], self.grant[source])
        present = {r["evidence"] for r in rows}
        prior = {} if not self.last else {
            e["evidence"]: e for page in json.loads(self.last)["pages"]
            if page["source"] == source for e in page["events"]}
        check(set(removed) <= prior.keys() - present)
        self.stale = True
        self.pins[source] = dict(generation=generation, revision=opaque(),
                                 eligible=counts(rows, self.grant[source]), proof=digest(rows))
        self.removed[source] = {key: prior[key] for key in removed}
        self.states[source] = "completed"

    def publish(self, *, max_pages=100, max_bytes=65536, interrupt_after=None):
        self.stale = True
        if self.withdrawn:
            return {"state": "withdrawn"}
        if self.registry != (VERSION, digest(FIELDS)):
            return {"state": "unavailable"}
        for state in self.states.values():
            if state != "completed":
                return {"state": state}
        pages, coverage = [], {}
        manifest = dict(registry=VERSION, fields=digest(FIELDS), scope=self.scope,
                        policy=self.policy, coverage=coverage)
        snapshot = digest([manifest, self.pins])
        used = 0
        try:
            for source in sorted(self.grant):
                pin = self.pins[source]
                rows = project(self.indexes[source], self.grant[source])
                check(digest(rows) == pin["proof"])
                emitted = []
                for offset in range(0, len(rows), 2):
                    block = rows[offset:offset + 2]
                    page = dict(snapshot=snapshot, source=source, index=len(pages), events=block)
                    used += len(encode(page))
                    check(len(pages) < max_pages and used <= max_bytes)
                    pages.append(page)
                    emitted.extend(block)
                    if len(pages) == interrupt_after:
                        raise InterruptedError
                actual = counts(emitted, self.grant[source])
                check(actual == pin["eligible"])
                coverage[source] = dict(generation=pin["generation"], revision=pin["revision"],
                                        eligible=pin["eligible"], emitted=actual,
                                        tombstoned=counts(list(self.removed[source].values()), self.grant[source]))
            manifest.update(snapshot=snapshot, pages=[digest(p) for p in pages],
                            state="completed" if pages else "empty")
            check(used + len(encode(manifest)) <= max_bytes)
            artifact = dict(manifest=manifest, pages=pages)
            # Publish only after a separate read of every staged page succeeds.
            rebuild(artifact, digest(manifest))
            if self.last != encode(artifact):
                self.base, self.last = self.last, encode(artifact)
            self.stale = False
            return {"state": manifest["state"], "seal": digest(manifest)}
        except (InterruptedError, ValueError, sqlite3.Error, KeyError):
            return {"state": "unavailable"}

    def changes(self, base):
        """Only a completed replacement can authorize replay of a specific base."""
        check(not self.withdrawn and not self.stale and self.base)
        previous = json.loads(self.base)
        old = rebuild(previous, base)
        current = json.loads(self.last)
        for key in ("scope", "policy", "registry", "fields"):
            check(previous["manifest"][key] == current["manifest"][key])
        result = []
        for source, fields in self.grant.items():
            rows = project(self.indexes[source], fields)
            check(self.states[source] == "completed" and digest(rows) == self.pins[source]["proof"])
            for event in rows:
                prior = old.pop((source, event["evidence"]), None)
                check(prior is not None)
                if event != prior:
                    check(event["record"] == prior["record"] and event["revision"] != prior["revision"])
                    result.append(dict(source=source, evidence=event["evidence"],
                                       previous=prior["revision"], op="update", event=event))
        for (source, evidence), prior in old.items():
            check(self.removed[source].get(evidence) == prior)
            result.append(dict(source=source, evidence=evidence, previous=prior["revision"], op="removed"))
        return result


def rebuild(artifact, trusted_seal):
    """Receiver fixture. Only plain data crosses this boundary."""
    manifest, pages = artifact["manifest"], artifact["pages"]
    check(set(artifact) == {"manifest", "pages"} and digest(manifest) == trusted_seal)
    check(manifest["registry"] == VERSION and manifest["fields"] == digest(FIELDS))
    check(manifest["pages"] == [digest(p) for p in pages])
    check(manifest["state"] == ("completed" if pages else "empty"))
    records = {}
    for i, page in enumerate(pages):
        check(page["index"] == i and page["snapshot"] == manifest["snapshot"])
        source = page["source"]
        check(source in manifest["coverage"] and 1 <= len(page["events"]) <= 2)
        for event in page["events"]:
            check(event["field"] in manifest["coverage"][source]["eligible"])
            key = (source, event["evidence"])
            check(key not in records)
            records[key] = event
    for source, receipt in manifest["coverage"].items():
        emitted = [v for (s, _), v in records.items() if s == source]
        check(counts(emitted, receipt["eligible"]) == receipt["eligible"] == receipt["emitted"])
    return records


def replay(before, base, expected_base, changes, expected_proof):
    check(base == expected_base)
    result = before.copy()
    for change in changes:
        key = (change["source"], change["evidence"])
        check(key in result and change["previous"] == result[key]["revision"])
        if change["op"] == "removed":
            check(set(change) == {"source", "evidence", "op", "previous"})
            del result[key]
        else:
            check(change["op"] == "update" and change["event"]["evidence"] == key[1])
            result[key] = change["event"]
    check(proof(result) == expected_proof)
    return result


def proof(records):
    return digest(sorted(records.items()))


class RegisteredIndexTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b, self.hidden = opaque(), opaque(), opaque()
        indexes = {s: inventory() for s in (self.a, self.b, self.hidden)}
        for db in indexes.values():
            self.addCleanup(db.close)
        self.owner = Owner(indexes, {self.a: FIELDS, self.b: {"name"}})
        for source in self.owner.grant:
            self.owner.complete(source, 1)

    def full(self):
        receipt = self.owner.publish()
        self.assertEqual(receipt["state"], "completed")
        return rebuild(json.loads(self.owner.last), receipt["seal"])

    def test_projection_pages_and_independent_rebuild(self):
        owner = self.owner
        records = self.full()
        original = owner.last
        artifact = json.loads(original)
        seal = digest(artifact["manifest"])
        self.assertEqual(self.full(), records)
        self.assertEqual(owner.last, original)
        self.assertEqual(len(records), 11)
        self.assertNotIn(self.hidden.encode(), original)
        self.assertNotIn(b"hidden-sentinel", original)
        self.assertNotIn(b"Item 3", original)
        for source, expected in ((self.a, {"name": 3, "size": 3, "traits": 2}),
                                 (self.b, {"name": 3})):
            self.assertEqual(artifact["manifest"]["coverage"][source]["emitted"], expected)
            self.assertGreater(sum(p["source"] == source for p in artifact["pages"]), 1)
        traits = [v["value"] for v in records.values() if v["field"] == "traits"]
        self.assertCountEqual(traits, [None, {"pages": [1, 2], "sample": True}])
        with self.assertRaises(ValueError):
            owner.complete(self.hidden, 1)
        with self.assertRaises(ValueError):
            project(owner.indexes[self.a], {"path"})
        with self.assertRaises(ValueError):
            owner.complete(self.a, 1)
        pages = artifact["pages"]
        for bad in (pages[:-1], pages + [pages[0]], pages[::-1]):
            with self.assertRaises(ValueError):
                rebuild(dict(artifact, pages=bad), seal)
        for field, value in (("source", self.hidden), ("field", "path"), ("generation", 99)):
            bad = deepcopy(artifact)
            if field == "generation":
                bad["manifest"]["coverage"][self.a][field] = value
            elif field == "source":
                bad["pages"][0][field] = value
            else:
                bad["pages"][0]["events"][0][field] = value
            bad["manifest"]["pages"] = [digest(p) for p in bad["pages"]]
            with self.assertRaises(ValueError):
                rebuild(bad, seal)
        artifact["manifest"]["registry"] = "incompatible"
        with self.assertRaises(ValueError):
            rebuild(artifact, digest(artifact["manifest"]))
        for db in owner.indexes.values():
            db.close()
        self.assertEqual(rebuild(json.loads(original), seal), records)

    def test_failure_and_withdrawal_are_never_empty(self):
        owner = self.owner
        self.full()
        prior = owner.last
        for state in ("refreshing", "unavailable", "locked", "failed"):
            owner.states[self.b] = state
            self.assertEqual(owner.publish(), {"state": state})
            self.assertTrue(owner.stale)
            self.assertEqual(owner.last, prior)
        owner.states[self.b] = "completed"
        registry = owner.registry
        owner.registry = ("other-version", digest(FIELDS))
        self.assertEqual(owner.publish(), {"state": "unavailable"})
        self.assertEqual(owner.last, prior)
        owner.registry = registry
        for limits in (dict(max_bytes=10), dict(max_pages=1), dict(interrupt_after=2)):
            self.assertEqual(owner.publish(**limits), {"state": "unavailable"})
            self.assertEqual(owner.last, prior)
        for source in owner.grant:
            owner.indexes[source].execute("DELETE FROM facts")
            self.assertEqual(owner.publish(), {"state": "unavailable"})
            self.assertEqual(owner.last, prior)
            owner.complete(source, 2)
        empty = owner.publish()
        self.assertEqual(empty["state"], "empty")
        self.assertEqual(rebuild(json.loads(owner.last), empty["seal"]), {})
        owner.withdrawn = True
        self.assertEqual(owner.publish(), {"state": "withdrawn"})

    def test_exact_base_update_and_verified_removal(self):
        owner = self.owner
        before = self.full()
        base = digest(json.loads(owner.last)["manifest"])
        a, b = self.a, self.b
        edit = next(k for k, r in before.items() if r["field"] == "size")
        drop = next(k for k in before if k[0] == b)
        owner.indexes[a].execute("UPDATE facts SET value='42',revision=? WHERE evidence=?",
                                 (opaque(), edit[1]))
        owner.indexes[b].execute("DELETE FROM facts WHERE record=?", (before[drop]["record"],))
        owner.complete(a, 2)
        with self.assertRaises(ValueError):
            owner.complete(b, 2, removed=[opaque()])
        owner.complete(b, 2, removed=[drop[1]])
        after = self.full()
        self.assertEqual(set(before) - set(after), {drop})
        self.assertEqual([k for k in after if after[k] != before[k]], [edit])
        self.assertEqual(after[edit]["record"], before[edit]["record"])
        self.assertNotEqual(after[edit]["revision"], before[edit]["revision"])
        self.assertEqual(after[edit]["value"], 42)
        counts_by_source = json.loads(owner.last)["manifest"]["coverage"]
        self.assertEqual(counts_by_source[b]["tombstoned"], {"name": 1})
        changes = owner.changes(base)
        change, tombstone = changes
        self.assertEqual(tombstone, dict(source=b, evidence=drop[1], previous=before[drop]["revision"],
                                         op="removed"))
        self.assertEqual(replay(before, base, base, changes, proof(after)), after)
        with self.assertRaises(ValueError):
            owner.changes(opaque())
        for start, ops in ((opaque(), changes), (base, [change]), (base, [change, dict(tombstone, previous=opaque())])):
            with self.assertRaises(ValueError):
                replay(before, start, base, ops, proof(after))
        prior = owner.last
        owner.complete(a, 3)
        self.assertEqual(owner.publish(interrupt_after=1), {"state": "unavailable"})
        self.assertEqual(owner.last, prior)
        with self.assertRaises(ValueError):
            owner.changes(base)

    def test_absence_without_removal_proof_and_withdrawal_cannot_emit_changes(self):
        owner = self.owner
        self.full()
        base = digest(json.loads(owner.last)["manifest"])
        owner.indexes[self.b].execute("UPDATE facts SET visible=0")
        owner.complete(self.b, 2)
        self.full()
        with self.assertRaises(ValueError):
            owner.changes(base)
        owner.withdrawn = True
        self.assertEqual(owner.publish(), {"state": "withdrawn"})
        with self.assertRaises(ValueError):
            owner.changes(base)
