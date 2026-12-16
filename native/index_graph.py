"""Project registered SpaceFinder catalogs into an immutable local RDF dataset.

No file listed in a catalog is opened. One subject per indexed occurrence,
including duplicate paths across sources. A snapshot is complete for the rows
in these databases only. Scan gaps travel with the export.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import vortex_publisher as vp


PROFILE = "spacefinder-index-v3"
TYPES = dict(vp.FIELD_TYPES, catalog="text", kind="text", path="text", parent="text",
             identity="text", file_count="integer", own_size="integer", own_count="integer",
             empty="boolean", depth="integer", seen="integer", skipped="integer", links="integer",
             scanned="timestamp", mtime="decimal", atime="decimal")
NS = "urn:spacefinder:"
XSD = "http://www.w3.org/2001/XMLSchema#"
DATE = "strftime('%Y-%m-%dT%H:%M:%fZ',nullif({},0),'unixepoch')"


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4194304), b""):
            digest.update(chunk)
    return digest.hexdigest()


def attribute_types(attributes):
    """Resolve the union of the explicitly registered per-catalog definitions."""
    import catalog_delivery
    import windows_context
    types = {}
    for fields in attributes.values():
        catalog_delivery.definitions(fields)
        for name, kind in fields.items():
            if (name in windows_context.FIELDS or name in {"id", "folder", "subject", "parent_iri", "object"}
                    or types.setdefault(name, kind) != kind):
                raise vp.Incomplete("attribute_collision")
    return types


def schema(db, snapshot, attributes=None):
    if not re.fullmatch("[0-9a-f]{32}", snapshot):
        raise ValueError("invalid snapshot")
    db.executescript("""
        PRAGMA trusted_schema=OFF;
        PRAGMA cache_size=-131072;
        PRAGMA temp_store=FILE;
        CREATE TABLE catalogs(catalog TEXT PRIMARY KEY, scanned TEXT, files INTEGER,
            folders INTEGER, skipped INTEGER, links INTEGER, scan_config TEXT, backends TEXT);
        CREATE TABLE nodes(id INTEGER PRIMARY KEY, catalog TEXT NOT NULL, kind TEXT NOT NULL,
            parent INTEGER, name TEXT NOT NULL, folder TEXT, extension TEXT, category TEXT,
            size INTEGER, modified TEXT, accessed TEXT, system_file INTEGER, identity TEXT,
            file_count INTEGER, own_size INTEGER, own_count INTEGER, empty INTEGER, depth INTEGER,
            seen INTEGER, skipped INTEGER, links INTEGER, mtime REAL, atime REAL);
        CREATE TABLE predicates(field TEXT PRIMARY KEY, iri TEXT UNIQUE, datatype TEXT);
        CREATE TABLE attributes(node INTEGER, field TEXT, value NOT NULL,
                                PRIMARY KEY(node,field)) WITHOUT ROWID;
    """)
    types = {**TYPES, **(attributes or {})}
    datatypes = {"text": "string", "timestamp": "dateTime", "decimal": "double"}
    db.executemany("INSERT INTO predicates VALUES (?,?,?)", [
        (key, NS + key, None if key == "parent" else XSD + datatypes.get(kind, kind))
        for key, kind in types.items()])
    # Materialize observations once. Project triples on demand instead of
    # duplicating every subject IRI and full parent path for every literal.
    prefix = NS + snapshot + ":"
    columns = "".join(f""", (SELECT value FROM attributes WHERE node=n.id AND field='{key}') AS "{key}" """
                      for key in (attributes or {}))
    db.execute(rf"""CREATE VIEW records AS SELECT n.*, c.scanned,
        '{prefix}' || n.id AS subject,
        '{prefix}' || n.parent AS parent_iri,
        CASE WHEN n.kind='folder' THEN n.folder WHEN d.folder IS NOT NULL
             THEN rtrim(d.folder, '/\') || CASE WHEN instr(d.folder,'\') THEN '\' ELSE '/' END
                  || n.name END AS path {columns}
        FROM nodes n JOIN catalogs c ON c.catalog=n.catalog LEFT JOIN nodes d ON d.id=n.parent""")
    cases = " ".join(f"""WHEN '{key}' THEN r."{key if key != 'parent' else 'parent_iri'}" """ for key in types)
    db.execute(f"""CREATE VIEW rdf AS SELECT r.subject, p.iri AS predicate,
        CASE p.field {cases} END AS object, p.datatype, r.id AS node_id FROM records r
        CROSS JOIN predicates p WHERE object IS NOT NULL""")


def check_scope(value):
    if re.search(r"(?i)(?:^|[\\/])h:", str(value)):
        raise vp.Incomplete("excluded_volume")


def native(db, alias, catalog, optional=None):
    tables = {r[0] for r in db.execute(f"SELECT name FROM {alias}.sqlite_schema WHERE type='table'")}
    if not {"files", "dirs", "meta", "scan_info"} <= tables:
        raise vp.Incomplete("unknown_schema")
    (root, scanned), = db.execute(f"SELECT root,scanned FROM {alias}.meta")
    (config, skipped, links, backends), = db.execute(f"SELECT * FROM {alias}.scan_info")
    check_scope(root)
    for item in json.loads(config)["roots"]:
        check_scope(item)
    if db.execute(rf"""SELECT 1 FROM {alias}.dirs WHERE upper(substr(path,1,2))='H:'
                      OR instr(upper(path),'\H:') OR instr(upper(path),'/H:') LIMIT 1""").fetchone():
        raise vp.Incomplete("excluded_volume")
    directories, expected = db.execute(f"SELECT count(*),sum(own_count) FROM {alias}.dirs").fetchone()
    base = db.execute("SELECT coalesce(max(id),0) FROM nodes").fetchone()[0]
    if not directories or not scanned or db.execute(f"SELECT 1 FROM {alias}.dirs WHERE id<=0 LIMIT 1").fetchone():
        raise vp.Incomplete("invalid_catalog")
    folders = db.execute(f"""INSERT INTO nodes(id,catalog,kind,parent,name,folder,size,modified,
        file_count,own_size,own_count,empty,depth,seen,skipped,links,mtime)
        SELECT id+?1,?2,'folder',nullif(parent,0)+?1,name,path,size,{DATE.format('mtime')},
        file_count,own_size,own_count,empty,depth,seen,skipped,links,mtime FROM {alias}.dirs""",
        (base, catalog)).rowcount
    identity = "NULL"
    if "inventory_keys" in tables:
        expression = "hex(identity)"
        if "inventory_receipt" in tables:
            import catalog_delivery
            (source,), = db.execute(f"SELECT source FROM {alias}.inventory_receipt")
            db.create_function("stable_id", 1, lambda key: catalog_delivery.item_id(catalog, source, key))
            expression = "stable_id(identity)"
        identity = f"(SELECT {expression} FROM {alias}.inventory_keys k WHERE k.dir=f.dir AND k.name=f.name)"
    count = db.execute(f"""INSERT INTO nodes(catalog,kind,parent,name,extension,category,size,
        modified,accessed,system_file,identity,mtime,atime)
        SELECT ?,'file',dir+?,name,ext,cat,size,{DATE.format('mtime')},{DATE.format('atime')},
               system,{identity},mtime,atime FROM {alias}.files f""", (catalog, base)).rowcount
    if folders != directories or count != expected:
        raise vp.Incomplete("catalog_count_mismatch")
    if optional:
        import catalog_delivery
        if not {"inventory_attributes", "inventory_keys", "inventory_receipt"} <= tables:
            raise vp.Incomplete("missing_attribute_source")
        if db.execute("SELECT 1 FROM nodes WHERE catalog=? AND kind='file' AND "
                      "(identity IS NULL OR length(identity)!=64) LIMIT 1", (catalog,)).fetchone():
            raise vp.Incomplete("missing_stable_identity")
        db.execute(f"CREATE UNIQUE INDEX items_{alias} ON nodes(identity) WHERE catalog='{catalog}'")
        fields = ",".join("?" for _ in optional)
        query = f"""SELECT n.id,a.field,a.value FROM {alias}.inventory_attributes a
            JOIN nodes n ON n.catalog='{catalog}' AND n.identity=stable_id(a.identity)
            WHERE a.field IN ({fields})"""
        for node, key, raw in db.execute(query, tuple(optional)):
            value = catalog_delivery.typed(optional[key], json.loads(raw))
            db.execute("INSERT INTO attributes VALUES(?,?,?)", (node, key, value))
    db.execute(f"INSERT INTO catalogs VALUES (?,{DATE.format('?')},?,?,?,?,?,?)",
               (catalog, scanned, count, folders, skipped, links, config, backends))


def build(path, sources, inventory, snapshot, attributes=None):
    if not sources or path.exists():
        raise ValueError("fresh target and registered catalogs required")
    with closing(sqlite3.connect(path.as_uri(), uri=True)) as db, db:
        attributes = attributes or {}
        if attributes.keys() - sources.keys():
            raise vp.Incomplete("unknown_attribute_catalog")
        schema(db, snapshot, attribute_types(attributes) if attributes else None)
        db.commit()
        for i, (catalog, src) in enumerate(sources.items()):
            if not re.fullmatch("[a-z][a-z0-9_-]{0,47}", catalog) or catalog == "installation":
                raise ValueError("invalid catalog")
            alias = f"catalog{i}"
            db.execute(f"ATTACH DATABASE ? AS {alias}", (src.as_uri() + "?mode=ro",))
            native(db, alias, catalog, attributes.get(catalog))
            db.commit()
            db.execute(f"DETACH DATABASE {alias}")
        if inventory is not None:
            db.execute("ATTACH DATABASE ? AS app", (inventory.as_uri() + "?mode=ro",))
            count = db.execute("""INSERT INTO nodes(catalog,kind,name,identity,extension,category,
                size,modified,accessed,system_file) SELECT 'installation','file',
                json_extract(fields,'$.name'),id,json_extract(fields,'$.extension'),
                json_extract(fields,'$.category'),json_extract(fields,'$.size'),
                json_extract(fields,'$.modified'),json_extract(fields,'$.accessed'),
                json_extract(fields,'$.system_file') FROM app.metadata""").rowcount
            if not count:
                raise vp.Incomplete("missing_installation")
            db.execute("INSERT INTO catalogs SELECT 'installation',completed,?,0,0,0,NULL,NULL FROM app.receipt",
                       (count,))
        if db.execute("""SELECT 1 FROM nodes n LEFT JOIN nodes p ON n.parent=p.id
            WHERE n.parent IS NOT NULL AND (p.id IS NULL OR p.kind!='folder' OR p.catalog!=n.catalog)
            LIMIT 1""").fetchone():
            raise vp.Incomplete("orphan_record")
        db.execute("CREATE INDEX by_kind ON nodes(kind)")
        db.execute("CREATE INDEX by_extension ON nodes(extension COLLATE NOCASE)")
        db.execute("CREATE INDEX by_name ON nodes(name COLLATE NOCASE)")
        db.execute("CREATE INDEX by_parent ON nodes(parent)")
        db.commit()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise vp.Incomplete("readback_failed")
        totals = {k: dict(files=f, folders=d, skipped=s, links=l, scanned=t) for k, t, f, d, s, l
                  in db.execute("SELECT catalog,scanned,files,folders,skipped,links FROM catalogs")}
        if (len(totals) != len(sources) + int(inventory is not None)
                or sum(r["files"]+r["folders"] for r in totals.values()) !=
                db.execute("SELECT count(*) FROM records").fetchone()[0]):
            raise vp.Incomplete("readback_mismatch")
        return totals


def revision(sources, inventory, scope):
    stamps = {}
    for name, src in sources.items():
        check_scope(src)
        if src.resolve(strict=True) != src:
            raise vp.Incomplete("catalog_moved")
        parts = []
        for path in (src, Path(str(src) + "-wal")):
            try:
                info = path.stat()
            except FileNotFoundError:
                if path == src:
                    raise
                continue
            if info.st_size:
                parts.append([info.st_ino, info.st_size, info.st_mtime_ns])
        with closing(sqlite3.connect(src.as_uri()+"?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            (stamp,), = db.execute("SELECT scanned FROM meta")
        stamps[name] = [str(src), parts, stamp]
    with closing(sqlite3.connect(inventory.as_uri()+"?mode=ro", uri=True)) as db:
        (app,), = db.execute("SELECT revision FROM receipt")
    return vp.digest([PROFILE, scope, stamps, app])


def active(home, root):
    for marker in (home / "PAUSED", root / "REVOKED", root / "spacefinder.REVOKED"):
        try:
            marker.lstat()
        except FileNotFoundError:
            continue
        raise vp.Incomplete("registration_paused")


def publish(home):
    config = json.loads((home / "publisher.json").read_bytes())
    registration = json.loads((home / "indexes.json").read_bytes())
    sources = {k: Path(p) for k, p in registration["sources"].items()}
    scope = registration["scopeId"]
    inbox = Path(config["inbox"])
    if inbox.resolve(strict=True) != inbox or not sources:
        raise vp.Incomplete("invalid_registration")
    active(home, inbox.parent)
    inventory = home / "inventory.sqlite"
    status = home / "index-status.json"
    prior = json.loads(status.read_bytes()) if status.exists() else {}
    attributes = registration.get("attributes", {})
    policy = [scope, attributes] if attributes else scope
    stamp = revision(sources, inventory, policy)
    if prior.get("revision") == stamp:
        data = prior.copy()
        graph = inbox / ("spacefinder-" + data["digest"] + ".sqlite")
        if (graph.resolve(strict=True) != graph or graph.stat().st_size != data["bytes"]
                or graph.stat().st_mtime_ns != int(data["modifiedNs"])):
            raise vp.Incomplete("graph_changed")
    else:
        snapshot = secrets.token_hex(16)
        with tempfile.TemporaryDirectory(dir=inbox) as folder:
            candidate = Path(folder) / "graph.sqlite"
            totals = build(candidate, sources, inventory, snapshot, attributes)
            digest = checksum(candidate)
            graph = inbox / ("spacefinder-" + digest + ".sqlite")
            active(home, inbox.parent)
            os.replace(candidate, graph)
        data = dict(profile=PROFILE, scopeId=scope, revision=stamp, snapshotId=snapshot,
                    generation=prior.get("generation", 0)+1, digest=digest, catalogs=totals,
                    bytes=graph.stat().st_size, modifiedNs=str(graph.stat().st_mtime_ns),
                    eligible=sum(r["files"] + r["folders"] for r in totals.values()))
    data["attributes"] = attributes
    if registration.get("windows") is True:
        import windows_context
        windows = windows_context.publish(inbox, prior.get("windows"), checksum)
        data["windows"] = windows
        data["generation"] = prior.get("generation", 0)+1
    elif "windows" in data:
        del data["windows"]
        data["generation"] += 1
    now = datetime.now(timezone.utc)
    data.update(observedAt=vp.utc(now), expiresAt=vp.utc(now+timedelta(minutes=15)))
    raw = vp.b64(vp.encode(data))
    packet = dict(payload=raw, signature=vp.crypto(config["node"], payload=raw,
                  secret=vp.b64(vp.protect(base64.b64decode(config["key"]), decrypt=True))))
    if stamp != revision(sources, inventory, policy) or json.loads((home / "indexes.json").read_bytes()) != registration:
        raise vp.Incomplete("catalog_changed")
    active(home, inbox.parent)
    vp.save(status, data)
    vp.save(inbox / "spacefinder-index.json", packet)
    return data


def retire(inbox, data):
    # Acknowledge before retiring. Keep the previous verified graph available
    # during a handoff. Do not touch any other producer's files.
    head = json.loads((inbox.parent / "spacefinder.head.json").read_bytes())
    if head.get("state") != "ready" or head.get("fileDigest", head["receipt"]["graph_digest"]) != data["digest"]:
        return
    accepted = head.get("windows", {}).get("digest")
    if accepted and data.get("windows"):
        keep = {accepted, data["windows"]["digest"]}
        for path in inbox.glob("windows-*.sqlite"):
            if (re.fullmatch("windows-[a-f0-9]{64}[.]sqlite", path.name)
                    and path.resolve() == path and path.stem[8:] not in keep):
                path.unlink()
    current = inbox / ("spacefinder-" + data["digest"] + ".sqlite")
    older = [p for p in inbox.glob("spacefinder-*.sqlite")
             if re.fullmatch("spacefinder-[a-f0-9]{64}[.]sqlite", p.name)
             and p.resolve() == p and p.stat().st_mtime_ns < current.stat().st_mtime_ns]
    for path in sorted(older, key=lambda p: p.stat().st_mtime_ns, reverse=True)[1:]:
        path.unlink()


def refresh(home):
    failure = home / "index-failure.json"
    try:
        vp.refresh(home)
        data = publish(home)
    except Exception as error:
        reason = str(error) if isinstance(error, vp.Incomplete) else "index_unavailable"
        vp.save(failure, dict(state="unavailable", reason=reason,
                              checkedAt=vp.utc(datetime.now(timezone.utc))))
        raise
    failure.unlink(missing_ok=True)
    try:
        retire(Path(json.loads((home / "publisher.json").read_bytes())["inbox"]), data)
    except (OSError, KeyError, ValueError):
        pass
    return data


if __name__ == "__main__":
    try:
        refresh(Path(__file__).resolve().parent)
    except Exception:
        sys.exit(1)
