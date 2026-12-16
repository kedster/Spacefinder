"""Owner-local inventory-name-v1 producer. No network, receiver or delta dependency."""
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from transfer_registry import authorized, projection, require


VERSION = {"schemaVersion": "1.0.0", "producer": "spacefinder"}
UNAVAILABLE = {**VERSION, "kind": "unavailable", "reason": "unavailable"}
PROVENANCE = {"extractor": "inventory", "extractorRevision": "1",
              "origin": "observed", "observedAt": None}


def canonical(value):
    # RFC 8785 subset used here: fixed ASCII keys, scalar Unicode text, null
    # and nonnegative 32-bit integers. No floats or dynamic object keys.
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _event(header, row, ordinal):
    scope = header["scope"]
    value = {"type": "text", "value": row["value"]}
    revision = row["revision"]
    # A record has exactly one approved field in this profile.
    evidence = [header["schemaVersion"], header["producer"], header["sourceId"],
                scope["scopeId"], scope["policyRevision"], row["record_id"], revision,
                row["evidence_id"], revision, "name", value, PROVENANCE]
    return {"op": "upsert", "ordinal": ordinal, "recordId": row["record_id"],
            "recordRevision": revision, "evidenceId": row["evidence_id"],
            "evidenceRevision": revision, "fieldId": "name", "value": value,
            "provenance": PROVENANCE, "evidenceDigest": digest(evidence)}


def _header(grant, coverage, rows):
    scope = {"scopeId": grant["scope"], "policyRevision": grant["policy"],
             "profile": grant["profile"]}
    size = grant["page_size"]
    require(1 <= size <= 100 and len(rows) <= size * 1000)
    # A changed exclusion or a new completed refresh creates a distinct snapshot.
    snapshot = digest([coverage["source_id"], scope, coverage["revision"], size,
                       [[r["record_id"], r["revision"]] for r in rows]])
    return {**VERSION, "sourceId": coverage["source_id"], "scope": scope,
            "snapshotId": snapshot}


def _pages(header, rows, size):
    for start in range(0, len(rows), size):
        index = start // size
        end = min(start + size, len(rows))
        page = {**header, "kind": "page", "pageIndex": index,
                "events": [_event(header, rows[i], i) for i in range(start, end)]}
        cursor = digest([header, index + 1]) if end < len(rows) else None
        yield {**page, "pageDigest": digest(page), "nextCursor": cursor}


def _manifest(header, coverage, count, hashes):
    manifest = {**header, "kind": "manifest", "state": "ready" if count else "empty",
                "snapshotStatus": "completed", "mode": "full", "baseSnapshotId": None,
                "completedAt": coverage["completed"].removesuffix("+00:00") + "Z",
                "eventCount": count, "pageDigests": hashes}
    return {**manifest, "snapshotDigest": digest(manifest)}


def _stage(stream, header, coverage, rows, size):
    # JSON Lines: one complete page per line followed by a completion manifest.
    hashes = []
    for page in _pages(header, rows, size):
        stream.write(canonical(page) + b"\n")
        hashes.append(page["pageDigest"])
    stream.write(canonical(_manifest(header, coverage, len(rows), hashes)) + b"\n")
    stream.flush()
    os.fsync(stream.fileno())


def _validate(stream, header, coverage, rows, size):
    # Compare canonical bytes with the entire authorized projection, not merely
    # self-reported counts or hashes. Duplicate keys and extra data fail closed.
    hashes = []
    for expected in _pages(header, rows, size):
        line = canonical(expected) + b"\n"
        require(stream.read(len(line)) == line)
        hashes.append(expected["pageDigest"])
    manifest = _manifest(header, coverage, len(rows), hashes)
    last = canonical(manifest) + b"\n"
    require(stream.read(len(last) + 1) == last)
    return manifest


def _transfer(index, scope, recipient, purpose, publish):
    # A read transaction in the app's rollback-journal mode keeps the current
    # grant valid through publication. WAL permits concurrent commits, so do
    # not publish under that weaker guarantee.
    path = Path(index).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        require(db.execute("PRAGMA journal_mode").fetchone()[0] != "wal")
        grant, coverage, rows = projection(db, scope, recipient, purpose)
        header = _header(grant, coverage, rows)
        size = grant["page_size"]
        target = path.with_name("evidence-" + header["snapshotId"] + ".jsonl")
        require(not target.is_symlink() and target != path)
        if not publish or target.exists():
            require(target.is_file())
            with target.open("rb") as stream:
                manifest = _validate(stream, header, coverage, rows, size)
            authorized(db, scope, recipient, purpose)
            return manifest
        # The database's private directory is the only output location. Link
        # a fully verified file without ever replacing an existing artifact.
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".evidence-",
                                         delete=False) as stream:
            temporary = Path(stream.name)
            try:
                _stage(stream, header, coverage, rows, size)
                stream.seek(0)
                manifest = _validate(stream, header, coverage, rows, size)
                stream.close()
                authorized(db, scope, recipient, purpose)
                os.link(temporary, target)
                return manifest
            finally:
                stream.close()
                temporary.unlink(missing_ok=True)


def publish(index, scope, *, recipient, purpose):
    """Return the completed manifest or a generic denial without source details."""
    try:
        return _transfer(index, scope, recipient, purpose, True)
    except (OSError, ValueError, sqlite3.Error):
        return UNAVAILABLE.copy()


def verify(index, scope, *, recipient, purpose):
    """Recheck an existing artifact against current owner approval and coverage."""
    try:
        return _transfer(index, scope, recipient, purpose, False)
    except (OSError, ValueError, sqlite3.Error):
        return UNAVAILABLE.copy()
