"""Publish the installed application's inventory to a registered local Vortex inbox."""
import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path


PROFILE = "approved-metadata-v2"
VERSION = "2.0.0-draft"
SOURCE = "spacefinder"


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf8")


def digest(obj):
    return hashlib.sha256(encode(obj)).hexdigest()


def b64(data):
    return base64.b64encode(data).decode("ascii")


def utc(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def save(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encode(data) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def protect(data, decrypt=False):
    """Windows DPAPI, current user only."""
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]
    buf = ctypes.create_string_buffer(data)
    src, dest = Blob(len(data), ctypes.addressof(buf)), Blob()
    api = ctypes.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dest)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(dest.data, dest.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dest.data))


# Node's built-in Ed25519 implementation. No key material in arguments or environment.
SIGNER = """
const c=require('node:crypto'), data=JSON.parse(require('node:fs').readFileSync(0));
if(data.create){
 const {publicKey,privateKey}=c.generateKeyPairSync('ed25519');
 process.stdout.write(JSON.stringify([publicKey.export({format:'pem',type:'spki'}),
    privateKey.export({format:'der',type:'pkcs8'}).toString('base64')]));
}else{
 const key=c.createPrivateKey({key:Buffer.from(data.secret,'base64'),type:'pkcs8',format:'der'});
 process.stdout.write(JSON.stringify(c.sign(null,Buffer.from(data.payload,'base64'),key).toString('base64')));
}
"""


def crypto(node, **data):
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "TMP", "TEMP")}
    return json.loads(subprocess.run([node, "-e", SIGNER], input=encode(data), capture_output=True,
                                     check=True, env=env, timeout=45,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)


def register(home, root, components, inbox, node):
    if (home / "publisher.json").exists() or not components or len(set(components)) != len(components):
        raise ValueError("Expected a new installation registration")
    public, key = crypto(node, create=True)
    permit = dict(sourceId=SOURCE, scopeId=secrets.token_hex(16), policyRevision=secrets.token_hex(16),
                  fieldRegistryVersion=PROFILE, authorityRevision=secrets.token_hex(16),
                  fields={"name": dict(selector="name", type="text", unit=None,
                                       extractorRevision="inventory-1", nullable=False)})
    grant = dict(publicKey=public, permit=permit, **{k: permit[k] for k in
                 ("scopeId", "authorityRevision", "policyRevision")})
    # One independent component slot per installed entry, even for hard-linked libraries.
    config = dict(root=str(root), node=str(node), inbox=str(inbox), grant=grant,
                  components={name: secrets.token_hex(32) for name in components},
                  key=b64(protect(base64.b64decode(key))))
    inventory(config)
    save(home / "publisher.json", config)
    return grant


def inventory(config):
    root = Path(config["root"])
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Invalid installation root")
    records = []
    for relative, slot in config["components"].items():
        path = root / relative
        if (not path.is_relative_to(root) or ".." in path.parts or Path(relative).anchor
                or path.resolve(strict=True) != path):
            raise ValueError("Unregistered component")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_ino or re.search(r"[\\/\x00-\x1f]", path.name):
            raise ValueError("Unavailable component")
        # A replacement gets a fresh identity. Neither paths nor file contents leave the app.
        birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else None)
        records.append((digest([slot, info.st_dev, info.st_ino, birth]), path.name))
    if not 0 < len(records) <= 100000 or len({r[0] for r in records}) != len(records):
        raise ValueError("Invalid installation inventory")
    return sorted(records)


def snapshot(permit, records, generation, completed):
    revision = digest(records)
    sid = digest([permit, generation, revision])
    header = dict(schemaVersion=VERSION, producer=SOURCE, profile=PROFILE, generation=generation,
                  snapshotId=sid, **{k: permit[k] for k in
                  ("sourceId", "scopeId", "policyRevision", "fieldRegistryVersion")})
    prov = dict(origin="observed", extractor="native-inventory", extractorRevision="inventory-1")
    pages, hashes = [], []
    for start in range(0, len(records), 100):
        events = []
        for i, (record, name) in enumerate(records[start:start+100], start):
            eid = digest([permit["scopeId"], record, "name"])
            value = dict(type="text", value=name)
            rr, er = digest([record, name]), digest([eid, value, prov])
            proof = digest([VERSION, SOURCE, permit["scopeId"], permit["policyRevision"], PROFILE,
                            record, rr, eid, er, "name", value, prov])
            events.append(dict(op="upsert", ordinal=i, recordId=record, recordRevision=rr, evidenceId=eid,
                               evidenceRevision=er, fieldId="name", value=value, provenance=prov, evidenceDigest=proof))
        page = dict(header, kind="page", pageIndex=len(pages), events=events)
        hashes.append(digest(page))
        pages.append(b64(encode(dict(page, pageDigest=hashes[-1])) + b"\n"))
    n = len(records)
    coverage = dict(complete=True, eligibleRecords=n, emittedRecords=n,
                    approvedFields={"name": dict(eligible=n, emitted=n, tombstoned=0)})
    manifest = dict(header, kind="manifest", sourceRevision=revision, completedAt=completed, mode="full",
                    baseSnapshotId=None, state="ready", eventCount=n, coverage=coverage, pageDigests=hashes)
    manifest["manifestDigest"] = digest(manifest)
    binding = dict(header, sourceRevision=revision, authorityRevision=permit["authorityRevision"],
                   sourceWitness=digest([permit, revision]), state="completed", eligibleByField={"name": n},
                   manifestDigest=manifest["manifestDigest"])
    del binding["schemaVersion"]
    return dict(binding=binding, manifest=b64(encode(manifest) + b"\n"), pages=pages)


def pending(home, inbox, snapshot_id, now):
    """Avoid replacing identical signed bytes during a long Jena readback."""
    try:
        last = json.loads((home / "status.json").read_bytes())
        if last["snapshotId"] != snapshot_id:
            return False
        expiry = datetime.fromisoformat(last["expiresAt"].replace("Z", "+00:00"))
        if expiry <= now + timedelta(minutes=5):
            return False
        if hashlib.sha256((inbox / "spacefinder.json").read_bytes()).hexdigest() != last["packetDigest"]:
            return False
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False
    try:
        head = json.loads((inbox.parent / "spacefinder.head.json").read_bytes())
        return not (head["state"] == "ready" and head["receipt"]["snapshot_id"] == snapshot_id
                    and head["receipt"]["observed_at"] == last["observedAt"])
    except (OSError, KeyError, TypeError, ValueError):
        return True


def refresh(home):
    config = json.loads((home / "publisher.json").read_bytes())
    inbox = Path(config["inbox"])
    if inbox.resolve(strict=True) != inbox:
        raise ValueError("Inbox moved")
    receiver = inbox.parent
    permit = config["grant"]["permit"]

    def active():
        for path in (home / "PAUSED", receiver / "REVOKED", receiver / "spacefinder.REVOKED"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("Registration paused")

    with closing(sqlite3.connect(home / "inventory.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        active()
        records = inventory(config)
        now = datetime.now(timezone.utc)
        db.execute("CREATE TABLE IF NOT EXISTS receipt(generation INTEGER, revision TEXT, completed TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS names(id TEXT PRIMARY KEY, name TEXT)")
        prior = db.execute("SELECT * FROM receipt").fetchone()
        revision = digest(records)
        if not prior or prior[1] != revision:
            generation = prior[0]+1 if prior else 1
            completed = utc(now)
            db.execute("DELETE FROM names")
            db.executemany("INSERT INTO names VALUES(?,?)", records)
            db.execute("DELETE FROM receipt")
            db.execute("INSERT INTO receipt VALUES(?,?,?)", (generation, revision, completed))
        else:
            generation, _, completed = prior
        indexed = db.execute("SELECT id,name FROM names ORDER BY id").fetchall()
        if indexed != records:
            raise ValueError("Inconsistent inventory")
        body = snapshot(permit, indexed, generation, completed)
        binding = body["binding"]
        if pending(home, inbox, binding["snapshotId"], now):
            return len(indexed)
        payload = dict(body, protocol="context-rdf.delivery.v1", producer=SOURCE, state="ready",
                       eligible=len(indexed), complete=True, observedAt=utc(now),
                       expiresAt=utc(now+timedelta(minutes=15)), **{k: binding[k] for k in
                       ("sourceId", "scopeId", "policyRevision", "authorityRevision", "fieldRegistryVersion",
                        "generation", "sourceRevision", "snapshotId")})
        raw = b64(encode(payload))
        packet = dict(payload=raw, signature=crypto(config["node"], payload=raw,
                      secret=b64(protect(base64.b64decode(config["key"]), decrypt=True))))
        if inventory(config) != records:
            raise ValueError("Inventory changed while publishing")
        active()
        # Persist the generation before publication so a crash cannot reuse it for another revision.
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT generation FROM receipt").fetchone()[0] != generation:
            raise ValueError("Superseded")
        active()
        save(inbox / "spacefinder.json", packet)
        status = {k: payload[k] for k in ("generation", "snapshotId", "eligible", "observedAt", "expiresAt")}
        status["packetDigest"] = hashlib.sha256(encode(packet) + b"\n").hexdigest()
        save(home / "status.json", status)
        return len(records)


if __name__ == "__main__":
    try:
        refresh(Path(__file__).resolve().parent)
    except Exception:
        sys.exit(1)
