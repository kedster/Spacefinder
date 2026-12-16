"""Local multi-index files and offline replay. Independent of the V1 wire format."""
import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path

from context_catalog import APP_ID
from transfer_registry import _coverage


VERSION = "spacefinder-local-bundle/1"
RECEIVER_ID = 0x53465231
FIELDS = {"name": "filename", "size": "bytes", "extension": "suffix",
          "row": "typed values of selected view columns"}
INVENTORY = {"Name": "name", "Size in bytes": "size", "Extension": "extension"}
SCHEMA = """CREATE TABLE IF NOT EXISTS evidence(
    id TEXT PRIMARY KEY, source TEXT, field TEXT, revision TEXT, body BLOB) WITHOUT ROWID"""


def check(ok, message="Incomplete or inconsistent export"):
    if not ok:
        raise ValueError(message)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf8")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_index(index):
    path = Path(index).resolve(strict=True)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def discover(index):
    with closing(read_index(index)) as db:
        if db.execute("PRAGMA application_id").fetchone()[0] == APP_ID:
            return [(r["id"], r["strategy"], r["state"]) for r in db.execute(
                "SELECT id,strategy,state FROM context_sources WHERE state!='removed' ORDER BY id")]
        check(db.execute("SELECT scanned FROM meta").fetchone(), "No completed scan")
        skipped = db.execute("SELECT skipped FROM scan_info").fetchone()[0]
        return [("", "native", "partial" if skipped else "current")]


def native(db):
    config, skipped = db.execute("SELECT config,skipped FROM scan_info").fetchone()
    check(not skipped, "Native inventory has unreadable entries. Last export retained.")
    stamp = db.execute("SELECT scanned FROM meta").fetchone()[0]
    receipt = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_receipt'").fetchone():
        receipt = db.execute("SELECT hex(source),generation,hex(revision),scanned FROM inventory_receipt").fetchone()
        check(receipt and stamp == receipt[3], "Native identity receipt is stale")
    expected = db.execute("SELECT file_count FROM dirs WHERE parent=0").fetchone()[0]
    head = dict(generation=receipt[1] if receipt else 0,
                revision=receipt[2] if receipt else sha(encode(stamp)),
                authority=receipt[0] if receipt else "legacy", config=sha(config.encode()),
                continuous=bool(receipt))

    def rows():
        query = ("SELECT f.name,f.size,f.ext,k.identity FROM files f LEFT JOIN inventory_keys k "
                 "ON k.dir=f.dir AND k.name=f.name" if receipt else
                 "SELECT name,size,ext,NULL FROM files")
        total = 0
        query += " ORDER BY f.dir,f.name" if receipt else " ORDER BY dir,name"
        for total, (name, size, ext, identity) in enumerate(db.execute(query), 1):
            if identity is None:
                head["continuous"] = False
            key = identity.hex() if identity else f"{head['revision']}:{total}"
            yield key, {"name": name, "size": size, "extension": ext}
        check(total == expected, "Native inventory count changed")
    return head, rows()


def catalog(db, alias):
    row = db.execute("SELECT * FROM context_sources WHERE id=?", (alias,)).fetchone()
    check(row and row["state"] == "current" and not row["attempt"] and not row["error"],
          "Source is refreshing, stale, or unavailable. Last export retained.")
    config = json.loads(row["config"])
    root = "source:" + alias
    relational = row["strategy"] in ("relational", "mysql")
    inventory = row["strategy"] == "folder" and not config.get("body")
    coverage = _coverage(db, alias) if inventory else None
    check(db.execute("SELECT count(*) FROM files WHERE root=? AND present=1", (root,)).fetchone()[0]
          == row["records"])
    check(db.execute("SELECT count(*) FROM files f JOIN raw r ON r.file=f.id WHERE f.root=? AND f.present=1",
                     (root,)).fetchone()[0] == row["observations"])
    if not relational:
        check(not db.execute("""SELECT 1 FROM raw r JOIN files f ON f.id=r.file WHERE f.root=?
              AND f.present=1 AND field='Extraction status' AND value='partial' LIMIT 1""", (root,)).fetchone(),
              "Partial extraction. Last export retained.")
    head = dict(generation=coverage["generation"] if inventory else row["last_success"],
                revision=coverage["revision"] if inventory else sha(encode(row["last_success"])),
                authority=coverage["source_id"] if inventory else row["strategy"],
                config=sha(encode([row["location"], config])), continuous=inventory or relational)

    def rows():
        query = """SELECT f.id, f.key, a.field, a.kind, a.value, a.source, i.record_id
            FROM files f JOIN active_observations a ON a.file_id=f.id
            LEFT JOIN transfer_identity i ON i.file=f.id AND i.source=?
            WHERE f.root=? AND f.present=1 AND a.edited=0 AND
            ((a.source='inventory' AND a.field IN ('Name','Size in bytes','Extension'))
              OR substr(a.source,1,5)='view:') ORDER BY f.id,a.field"""
        from itertools import groupby
        for ordinal, (_, group) in enumerate(groupby(db.execute(query, (alias, root)), lambda r:r[0])):
            values = {}
            for r in group:
                if relational and r["field"] in config["columns"] and r["source"] == "view:"+config["view"]+":"+r["field"]:
                    kind = r["kind"]
                    raw = None if kind == "null" else int(r["value"]) if kind == "integer" else r["value"]
                    values.setdefault("row", {})[r["field"]] = {"type": kind, "value": raw}
                elif not relational and r["source"] == "inventory":
                    field = INVENTORY[r["field"]]
                    check(field not in values)
                    values[field] = int(r["value"]) if field == "size" else r["value"]
            if not values:
                continue
            if relational:
                identity = r["key"].rsplit("/", 1)[-1]  # digest of the typed primary key
            elif inventory:
                identity = r["record_id"]
                check(identity)
            else:
                identity = f"{head['revision']}:{ordinal}"
            yield identity, values
    return head, rows()


def proof(db, table):
    result = hashlib.sha256()
    for body, in db.execute(f"SELECT body FROM {table} ORDER BY id"):
        result.update(body + b"\n")
    return result.hexdigest()


def totals(db, table):
    return [[s, f, n] for s, f, n in db.execute(
        f"SELECT source,field,count(*) FROM {table} GROUP BY source,field ORDER BY source,field")]


def write_pages(stream, header, changes):
    from itertools import islice
    checksum = hashlib.sha256()
    count = pages = 0
    while True:
        block = list(islice(changes, 100))
        if not block:
            break
        page = dict(snapshot=header["snapshot"], index=pages, events=block)
        page["digest"] = sha(encode(page))
        checksum.update(bytes.fromhex(page["digest"]))
        stream.write(encode(page) + b"\n")
        count += len(block)
        pages += 1
    manifest = dict(header, events=count, pages=pages, pageDigest=checksum.hexdigest())
    manifest["seal"] = sha(encode(manifest))
    stream.write(encode({"manifest": manifest}) + b"\n")
    stream.flush()
    os.fsync(stream.fileno())
    return manifest


def replay(path, receiver, seal):
    """Rebuild or advance a separate receiver database. Never open source indexes."""
    with closing(sqlite3.connect(receiver)) as db, db, open(path, "rb") as stream:
        db.execute("BEGIN IMMEDIATE")
        check(db.execute("PRAGMA application_id").fetchone()[0] == RECEIVER_ID or
              not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone(),
              "Destination is not a SpaceFinder replay database")
        db.execute(f"PRAGMA application_id={RECEIVER_ID}")
        db.execute(SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS received(snapshot TEXT, policy TEXT, proof TEXT)")
        prior = db.execute("SELECT * FROM received").fetchone()
        db.execute("CREATE TEMP TABLE changes(id TEXT PRIMARY KEY, op TEXT, body BLOB) WITHOUT ROWID")
        pages = count = 0
        checksum = hashlib.sha256()
        snapshot = None
        for line in stream:
            page = json.loads(line)
            check(encode(page)+b"\n" == line)
            if "manifest" in page:
                check(set(page) == {"manifest"} and not stream.read(1))
                manifest = page["manifest"]
                break
            supplied = page.pop("digest")
            check(supplied == sha(encode(page)) and page["index"] == pages)
            checksum.update(bytes.fromhex(supplied))
            snapshot = page["snapshot"] if pages == 0 else snapshot
            check(snapshot == page["snapshot"] and 1 <= len(page["events"]) <= 100)
            for event in page["events"]:
                db.execute("INSERT INTO changes VALUES(?,?,?)", (event["id"], event["op"], encode(event)))
                count += 1
            pages += 1
        else:
            raise ValueError("Missing completion manifest")
        check(manifest.pop("seal") == seal == sha(encode(manifest)), "Unrecognized artifact or digest")
        check(manifest["version"] == VERSION and manifest["registry"] == FIELDS)
        check((not pages or manifest["snapshot"] == snapshot) and manifest["pages"] == pages
              and manifest["events"] == count and manifest["pageDigest"] == checksum.hexdigest())
        if prior and prior[0] == manifest["snapshot"] and prior[1] == manifest["policy"]:
            check(proof(db, "evidence") == prior[2] == manifest["proof"])
            return manifest
        if manifest["mode"] == "full":
            db.execute("DELETE FROM evidence")
        else:
            check(manifest["mode"] == "delta" and prior and prior[0] == manifest["base"]
                  and prior[1] == manifest["policy"] and prior[2] == proof(db, "evidence"),
                  "Replay the matching full snapshot first")
        for key, op, body in db.execute("SELECT * FROM changes"):
            e = json.loads(body)
            if op == "remove":
                check(manifest["mode"] == "delta" and set(e) == {"id","previous","op","reason"}
                      and e["reason"] in {"removed","withdrawn"})
                check(db.execute("DELETE FROM evidence WHERE id=? AND revision=?", (key, e["previous"])).rowcount)
            else:
                check(op == "upsert" and e["source"] in manifest["sources"] and e["field"] in manifest["fields"])
                db.execute("INSERT OR REPLACE INTO evidence VALUES(?,?,?,?,?)",
                           (key, e["source"], e["field"], e["revision"], body))
        check(totals(db, "evidence") == manifest["counts"] and proof(db, "evidence") == manifest["proof"])
        db.execute("DELETE FROM received")
        db.execute("INSERT INTO received VALUES(?,?,?)", (manifest["snapshot"], manifest["policy"], manifest["proof"]))
        return manifest


def export(folder, sources, fields, *, delta=False, progress=lambda text: None):
    """Commit one local selection. Save the previous projection for exact replay."""
    folder = Path(folder)
    sources = sorted(set((str(Path(p).resolve(strict=True)), s) for p, s in sources))
    fields = sorted(set(fields))
    check(sources and fields and set(fields) <= FIELDS.keys(), "Choose indexes and fields")
    folder.mkdir(exist_ok=True, parents=True)
    policy_key = sha(encode([VERSION, sources, fields, FIELDS]))
    with ExitStack() as stack:
        db = stack.enter_context(closing(sqlite3.connect(folder / ".spacefinder-exports.sqlite")))
        stack.enter_context(db)
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS grants(key TEXT PRIMARY KEY, seed BLOB, manifest BLOB)")
        db.execute("CREATE TABLE IF NOT EXISTS artifacts(file TEXT PRIMARY KEY, seal TEXT, grant_key TEXT)")
        db.execute("INSERT OR IGNORE INTO grants VALUES(?,randomblob(32),NULL)", (policy_key,))
        seed, last = db.execute("SELECT seed,manifest FROM grants WHERE key=?", (policy_key,)).fetchone()
        def token(*items):
            return hmac.digest(seed, encode(items), "sha256").hex()[:32]
        policy = token("policy")
        table = "prior_" + policy
        db.execute(SCHEMA.replace("evidence(", table+"("))
        db.execute(SCHEMA.replace("CREATE TABLE", "CREATE TEMP TABLE"))
        prior = json.loads(last) if last else None
        check(not delta or prior, "Export a full snapshot first with this selection and destination")
        headers = {}
        for number, (path, alias) in enumerate(sources, 1):
            index = stack.enter_context(closing(read_index(path)))
            head, rows = catalog(index, alias) if alias else native(index)
            sid = token("source", number)
            head["authority"] = token("authority", head["authority"])
            head["config"] = token("config", head["config"])
            old = prior["sources"][sid] if prior else None
            if old and old["authority"] == head["authority"]:
                check(head["generation"] > old["generation"] or
                      (head["generation"] == old["generation"] and head["revision"] == old["revision"]),
                      "Source generation moved backwards")
            if delta:
                check(old["config"] == head["config"] and old["authority"] == head["authority"],
                      "Index configuration changed. Export a full snapshot.")
            progress(f"Reading index {number} of {len(sources)}…")
            for ordinal, (identity, values) in enumerate(rows, 1):
                record = token("record", sid, head["authority"], identity)
                for field in fields:
                    if field not in values:
                        continue
                    key = token("field", record, field)
                    value = values[field]
                    revision = token(key, value)
                    body = encode(dict(id=key, op="upsert", record=record, revision=revision,
                                       source=sid, field=field, value=value, origin="observed"))
                    try:
                        db.execute("INSERT INTO evidence VALUES(?,?,?,?,?)", (key, sid, field, revision, body))
                    except sqlite3.IntegrityError:
                        raise ValueError("Ambiguous file identity. Resolve duplicate links before export.") from None
                if ordinal % 10000 == 0:
                    progress(f"Index {number} of {len(sources)} • {ordinal:,} records read")
            if delta and old["revision"] != head["revision"]:
                check(old["continuous"] and head["continuous"], "No continuity receipt. Export a new full snapshot.")
            headers[sid] = head
        counts = totals(db, "evidence")
        header = dict(version=VERSION, registry=FIELDS, fields=fields, policy=policy,
                      sources=headers, proof=proof(db, "evidence"), counts=counts,
                      state="ready" if counts else "empty")
        header["snapshot"] = sha(encode(header))
        header.update(mode="delta" if delta else "full", base=prior["snapshot"] if delta else None)
        def changes():
            if delta:
                for key, revision in db.execute(f"""SELECT p.id,p.revision FROM {table} p
                        LEFT JOIN evidence n ON p.id=n.id WHERE n.id IS NULL ORDER BY p.id"""):
                    yield dict(id=key, previous=revision, op="remove", reason="withdrawn")
                query = f"""SELECT n.body FROM evidence n LEFT JOIN {table} p ON p.id=n.id
                            WHERE p.revision IS NOT n.revision ORDER BY n.id"""
            else:
                query = "SELECT body FROM evidence ORDER BY id"
            for body, in db.execute(query):
                yield json.loads(body)
        progress("Verifying all pages and replaying into a temporary receiver…")
        with tempfile.TemporaryDirectory(dir=folder, prefix=".export-") as temporary:
            temp = Path(temporary)
            stage = temp / "bundle"
            with stage.open("xb") as stream:
                manifest = write_pages(stream, header, changes())
            receiver = temp / "receiver"
            if delta:
                with closing(sqlite3.connect(receiver)) as target, target:
                    target.execute(f"PRAGMA application_id={RECEIVER_ID}")
                    target.execute(SCHEMA)
                    target.executemany("INSERT INTO evidence VALUES(?,?,?,?,?)", db.execute(f"SELECT * FROM {table}"))
                    target.execute("CREATE TABLE received(snapshot,policy,proof)")
                    target.execute("INSERT INTO received VALUES(?,?,?)", (prior["snapshot"], policy, prior["proof"]))
            replay(stage, receiver, manifest["seal"])
            name = manifest["mode"] + "-" + manifest["seal"] + ".jsonl"
            output = folder / name
            if output.exists():
                import filecmp
                check(not output.is_symlink() and filecmp.cmp(stage, output, shallow=False),
                      "Existing export is damaged. It was left untouched.")
            else:
                os.link(stage, output)
            db.execute(f"DELETE FROM {table}")
            db.execute(f"INSERT INTO {table} SELECT * FROM evidence")
            db.execute("UPDATE grants SET manifest=? WHERE key=?", (encode(manifest), policy_key))
            db.execute("INSERT OR REPLACE INTO artifacts VALUES(?,?,?)", (name, manifest["seal"], policy_key))
        return output, manifest


def replay_local(path, receiver):
    path = Path(path)
    registry_file = path.parent / ".spacefinder-exports.sqlite"
    if registry_file.is_file():
        with closing(read_index(registry_file)) as registry:
            row = registry.execute("SELECT seal FROM artifacts WHERE file=?", (path.name,)).fetchone()
            if row:
                return replay(path, receiver, row[0])
    # A copied file has no access to the producer registry. Its original
    # filename carries an integrity digest, not an authorization credential.
    mode, _, seal = path.stem.partition("-")
    check(mode in {"full", "delta"} and len(seal) == 64, "Choose the original full or delta JSONL file")
    return replay(path, receiver, seal)
