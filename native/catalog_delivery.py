"""Read an enrolled native index. Advance its private checkpoint only on readback.

The caller supplies one registered alias and one separate checkpoint per index.
The index is never migrated. Optional observations are JSON scalars in a sparse
inventory_attributes(identity BLOB, field TEXT, value TEXT) producer table.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3

import index_graph as graph
import vortex_publisher as vp


CHECKPOINT_ID = 0x53464331
MAX_INTEGER = 2**53 - 1


def definitions(optional):
    fields = vp.FIELD_TYPES.copy()
    for key, kind in (optional or {}).items():
        if (not re.fullmatch("[a-z][a-z_]{0,47}", key) or key in graph.TYPES or key == "record"
                or kind not in ("text", "boolean", "integer", "timestamp", "decimal")):
            raise vp.Incomplete("unsupported_optional_field")
        fields[key] = kind
    return fields


def typed(kind, value):
    if kind == "text" and isinstance(value, str) and len(value) <= 8192 and not re.search(
            r"[\\/\x00-\x1f]|file:", value, re.I):
        return value
    if kind == "integer" and type(value) is int and 0 <= value <= MAX_INTEGER:
        return value
    if kind == "decimal" and type(value) in (int, float) and math.isfinite(value):
        return float(value)
    if kind == "boolean" and type(value) is bool:
        return value
    if kind == "timestamp" and isinstance(value, str) and value.endswith("Z"):
        try:
            if vp.utc(datetime.fromisoformat(value[:-1] + "+00:00")) == value:
                return value
        except ValueError:
            pass
    raise vp.Incomplete("invalid_" + kind)


def item_id(catalog, source, identity):
    if any(not isinstance(v, bytes) or len(v) != 16 for v in (source, identity)):
        raise vp.Incomplete("missing_stable_identity")
    return vp.digest([catalog, source.hex(), identity.hex()])


def _receipt(db):
    tables = {t for t, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not {"inventory_keys", "inventory_receipt"} <= tables:
        raise vp.Incomplete("missing_stable_identity")
    (source, generation, revision, stamp), = db.execute("SELECT * FROM inventory_receipt")
    (root, scanned), = db.execute("SELECT root,scanned FROM meta")
    (config, skipped), = db.execute("SELECT config,skipped FROM scan_info")
    graph.check_scope(root)
    for path in json.loads(config)["roots"]:
        graph.check_scope(path)
    if db.execute(r"""SELECT 1 FROM dirs WHERE upper(substr(path,1,2))='H:'
                      OR instr(upper(path),'\H:') OR instr(upper(path),'/H:') LIMIT 1""").fetchone():
        raise vp.Incomplete("excluded_volume")
    if (not scanned or stamp != scanned or type(generation) is not int or generation < 1
            or not isinstance(revision, bytes) or len(revision) != 16
            or not isinstance(source, bytes) or len(source) != 16):
        raise vp.Incomplete("stale_inventory_receipt")
    (count, gaps), = db.execute("SELECT sum(own_count),sum(skipped) FROM dirs")
    if skipped != 0 or gaps != 0:
        raise vp.Incomplete("incomplete_scan")
    (expected,), = db.execute("SELECT file_count FROM dirs WHERE parent=0")
    if count != expected or count != db.execute("SELECT count(*) FROM files").fetchone()[0]:
        raise vp.Incomplete("catalog_count_mismatch")
    return source, generation, revision, vp.digest(json.loads(config)), count


def _stage(db, out, catalog, source, optional):
    out.execute("CREATE TEMP TABLE staged(id TEXT PRIMARY KEY, hash TEXT, body BLOB) WITHOUT ROWID")
    query = """SELECT k.identity, f.name,f.ext,f.cat,f.size,f.mtime,f.atime,f.system
               FROM files f JOIN dirs d ON f.dir=d.id
               LEFT JOIN inventory_keys k ON k.dir=f.dir AND k.name=f.name"""
    attributes = None
    if optional:
        attributes = ("SELECT field,value FROM inventory_attributes WHERE identity=? AND field IN (" +
                      ",".join("?" for _ in optional) + ")")
        db.execute(attributes, (b"", *optional))
    for identity, name, ext, cat, size, modified, accessed, system in db.execute(query):
        key = item_id(catalog, source, identity)
        if not name or not cat or not isinstance(ext, str):
            raise vp.Incomplete("missing_fields")
        if type(system) is not int or system not in (0, 1):
            raise vp.Incomplete("invalid_boolean")
        values = dict(name=name, extension=ext or "(no extension)", category=cat, size=size,
                      modified=vp.utc(datetime.fromtimestamp(modified, timezone.utc)),
                      accessed=vp.utc(datetime.fromtimestamp(accessed, timezone.utc)), system_file=bool(system))
        for field, kind in vp.FIELD_TYPES.items():
            typed(kind, values[field])
        if attributes:
            for field, raw in db.execute(attributes, (identity, *optional)):
                if field in values:
                    raise vp.Incomplete("duplicate_attribute")
                values[field] = typed(optional[field], json.loads(raw))
        try:
            out.execute("INSERT INTO staged VALUES(?,?,?)", (key, vp.digest(values), vp.encode(values)))
        except sqlite3.IntegrityError:
            raise vp.Incomplete("duplicate_identity") from None


def _events(out):
    for key, body in out.execute("""SELECT s.id,s.body FROM staged s LEFT JOIN verified v USING(id)
                                   WHERE s.hash IS NOT v.hash ORDER BY s.id"""):
        yield dict(op="upsert", id=key, values=json.loads(body))
    for key, in out.execute("SELECT id FROM verified EXCEPT SELECT id FROM staged"):
        yield dict(op="remove", id=key)


def _proof(rows):
    h = hashlib.sha256()
    for key, revision in rows:
        h.update(bytes.fromhex(key) + bytes.fromhex(revision))
    return h.hexdigest()


def deliver(index, catalog, checkpoint, send, optional=None):
    """Send begin, ordered pages and end. send(end) must return the verified proof.

    The proof covers the complete resulting state in sorted ID order, hashing
    the binary ID and SHA-256 of each canonical values object. Retries following
    a lost acknowledgement carry the same snapshot ID and idempotent operations.
    """
    if not re.fullmatch("[a-z][a-z0-9_-]{0,47}", catalog) or catalog == "installation":
        raise vp.Incomplete("invalid_catalog")
    fields = definitions(optional)
    graph.check_scope(index)
    graph.check_scope(checkpoint)
    try:
        path = Path(index).absolute()
        if path.resolve(strict=True) != path:
            raise vp.Incomplete("catalog_moved")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db, \
                closing(sqlite3.connect(checkpoint)) as out, out:
            for conn in (db, out):
                conn.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            source, generation, revision, scope, count = _receipt(db)
            out.execute("BEGIN IMMEDIATE")
            if out.execute("PRAGMA application_id").fetchone()[0] != CHECKPOINT_ID:
                if out.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise vp.Incomplete("wrong_checkpoint")
                out.execute(f"PRAGMA application_id={CHECKPOINT_ID}")
                out.execute("CREATE TABLE verified(id TEXT PRIMARY KEY, hash TEXT) WITHOUT ROWID")
                out.execute("CREATE TABLE head(owner, generation, revision, snapshot, proof)")
            owner = vp.digest([catalog, source.hex(), scope])
            prior = out.execute("SELECT * FROM head").fetchone()
            if prior:
                if (owner != prior[0] or generation < prior[1]
                        or (generation == prior[1]) != (revision == prior[2])):
                    raise vp.Incomplete("catalog_discontinuity")
                if _proof(out.execute("SELECT id,hash FROM verified ORDER BY id")) != prior[4]:
                    raise vp.Incomplete("checkpoint_corrupt")
            _stage(db, out, catalog, source, optional)
            if out.execute("SELECT count(*) FROM staged").fetchone()[0] != count:
                raise vp.Incomplete("catalog_count_mismatch")
            if prior and generation == prior[1] and out.execute(
                    "SELECT id FROM verified EXCEPT SELECT id FROM staged LIMIT 1").fetchone():
                raise vp.Incomplete("unconfirmed_removal")
            proof = _proof(out.execute("SELECT id,hash FROM staged ORDER BY id"))
            snapshot = vp.digest([owner, generation, revision.hex(), fields, proof])
            send(dict(kind="begin", catalog=catalog, fields=fields, schemaRevision=vp.digest(fields),
                      snapshot=snapshot, base=prior[3] if prior else None, records=count))
            page, pages, changes = [], 0, 0
            for event in _events(out):
                page.append(event)
                changes += 1
                if len(page) == 100:
                    send(dict(kind="page", snapshot=snapshot, index=pages, events=page))
                    pages += 1
                    page = []
            if page:
                send(dict(kind="page", snapshot=snapshot, index=pages, events=page))
                pages += 1
            end = dict(kind="end", snapshot=snapshot, pages=pages, changes=changes, proof=proof)
            if send(end) != proof:
                raise vp.Incomplete("readback_failed")
            if changes:
                out.execute("DELETE FROM verified")
                out.execute("INSERT INTO verified SELECT id,hash FROM staged")
            out.execute("DELETE FROM head")
            out.execute("INSERT INTO head VALUES(?,?,?,?,?)", (owner, generation, revision, snapshot, proof))
            return end
    except vp.Incomplete:
        raise
    except (OSError, ValueError, KeyError, TypeError, OverflowError, sqlite3.Error):
        raise vp.Incomplete("catalog_unavailable") from None
