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
FIELD_TYPES = {"name": "text", "extension": "text", "category": "text", "size": "integer",
               "modified": "timestamp", "accessed": "timestamp", "system_file": "boolean"}


class Incomplete(ValueError):
    """Safe status code for the operator, without record or filesystem details."""


def field_rules(fields):
    keys = list(fields)
    if not keys or len(set(keys)) != len(keys) or set(keys) - FIELD_TYPES.keys():
        raise Incomplete("unsupported_fields")
    return {key: dict(selector=key, type=FIELD_TYPES[key], unit="byte" if key == "size" else None,
                      extractorRevision="inventory-1", nullable=False) for key in sorted(keys)}


def approved(permit):
    if (permit.get("sourceId") != SOURCE or permit.get("fieldRegistryVersion") != PROFILE
            or set(permit) != {"sourceId", "scopeId", "policyRevision", "fieldRegistryVersion",
                               "authorityRevision", "fields"}
            or not isinstance(permit.get("fields"), dict)):
        raise Incomplete("unsupported_profile")
    rules = field_rules(permit["fields"])
    if encode(rules) != encode(permit["fields"]):
        raise Incomplete("unsupported_field_revision")
    return rules


def select_fields(config, fields):
    """Prepare an explicit registration change. The receiver enrolls the same permit independently."""
    rules = field_rules(fields)
    grant = config["grant"]
    permit = grant["permit"]
    approved(permit)
    if "category" in rules:
        # Capture the scanner's own extension map at registration. The scheduled
        # publisher runs in isolation and never imports from the installation.
        from scan_core import EXT_CAT
        config["categories"] = dict(EXT_CAT)
    if permit["fields"] != rules:
        permit["fields"] = rules
        for key in ("policyRevision", "authorityRevision"):
            grant[key] = permit[key] = secrets.token_hex(16)
    return grant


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


def register(home, root, components, inbox, node, *, fields=("name",)):
    if (home / "publisher.json").exists() or not components or len(set(components)) != len(components):
        raise ValueError("Expected a new installation registration")
    public, key = crypto(node, create=True)
    permit = dict(sourceId=SOURCE, scopeId=secrets.token_hex(16), policyRevision=secrets.token_hex(16),
                  fieldRegistryVersion=PROFILE, authorityRevision=secrets.token_hex(16),
                  fields=field_rules(["name"]))
    grant = dict(publicKey=public, permit=permit, **{k: permit[k] for k in
                 ("scopeId", "authorityRevision", "policyRevision")})
    # One independent component slot per installed entry, even for hard-linked libraries.
    config = dict(root=str(root), node=str(node), inbox=str(inbox), grant=grant,
                  components={name: secrets.token_hex(32) for name in components},
                  key=b64(protect(base64.b64decode(key))))
    select_fields(config, fields)
    inventory(config)
    save(home / "publisher.json", config)
    return grant


def inventory(config):
    root = Path(config["root"])
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Invalid installation root")
    if "grant" not in config:
        raise Incomplete("missing_registration")
    rules = approved(config["grant"]["permit"])
    if "category" in rules and not config.get("categories"):
        raise Incomplete("missing_category_map")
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
        ext = os.path.splitext(path.name)[1][1:].lower()
        values = {}
        for key in rules:
            if key == "name":
                values[key] = path.name
            elif key == "extension":
                # The V2 text decoder rejects an empty string. This is a known
                # extensionless entry, distinct from an unavailable observation.
                values[key] = ext or "(no extension)"
            elif key == "category":
                values[key] = config["categories"].get(ext, "Other")
            elif key == "size":
                values[key] = str(info.st_size)
            elif key in {"modified", "accessed"}:
                stamp = info.st_mtime if key == "modified" else info.st_atime
                values[key] = utc(datetime.fromtimestamp(stamp, timezone.utc))
            elif key == "system_file" and hasattr(info, "st_file_attributes"):
                values[key] = bool(info.st_file_attributes & 4)
        if set(values) != rules.keys():
            raise Incomplete("missing_fields")
        records.append((digest([slot, info.st_dev, info.st_ino, birth]), values))
    if not 0 < len(records) <= 100000 or len({r[0] for r in records}) != len(records):
        raise ValueError("Invalid installation inventory")
    return sorted(records)


def snapshot(permit, records, generation, completed):
    rules = approved(permit)
    n = len(records)
    if (not n or len({record for record, _ in records}) != n
            or any(not re.fullmatch("[0-9a-f]{64}", key) for key, _ in records)):
        raise Incomplete("incomplete_records")
    if n * len(rules) > 100000:
        raise Incomplete("receiver_event_limit")
    revision = digest(records)
    sid = digest([permit, generation, revision])
    header = dict(schemaVersion=VERSION, producer=SOURCE, profile=PROFILE, generation=generation,
                  snapshotId=sid, **{k: permit[k] for k in
                  ("sourceId", "scopeId", "policyRevision", "fieldRegistryVersion")})
    pages, hashes, events = [], [], []
    counts = {field: 0 for field in rules}
    ordinal = 0
    byte_count = 0
    for record, values in records:
        if not isinstance(values, dict) or values.keys() != rules.keys():
            raise Incomplete("missing_or_unapproved_fields")
        rr = digest([record, values])
        for field, rule in rules.items():
            raw = values[field]
            if rule["type"] == "boolean":
                if type(raw) is not bool:
                    raise Incomplete("missing_fields")
            elif (not isinstance(raw, str) or not raw or len(raw) > 8192
                  or re.search(r"[\\/\x00-\x1f]|file:", raw, re.I)
                  or (rule["type"] == "integer" and not re.fullmatch(r"0|[1-9][0-9]{0,79}", raw))
                  or (rule["type"] == "timestamp" and not re.fullmatch(
                      r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", raw))):
                raise Incomplete("missing_or_invalid_value")
            prov = dict(origin="observed", extractor="native-inventory", extractorRevision=rule["extractorRevision"])
            if rule["unit"]:
                prov["unit"] = rule["unit"]
            eid = digest([permit["scopeId"], record, field])
            value = dict(type=rule["type"], value=raw)
            er = digest([eid, value, prov])
            proof = digest([VERSION, SOURCE, permit["scopeId"], permit["policyRevision"], PROFILE,
                            record, rr, eid, er, field, value, prov])
            events.append(dict(op="upsert", ordinal=ordinal, recordId=record, recordRevision=rr, evidenceId=eid,
                               evidenceRevision=er, fieldId=field, value=value, provenance=prov, evidenceDigest=proof))
            counts[field] += 1
            ordinal += 1
            if len(events) == 100 or ordinal == n * len(rules):
                page = dict(header, kind="page", pageIndex=len(pages), events=events)
                hashes.append(digest(page))
                framed = encode(dict(page, pageDigest=hashes[-1])) + b"\n"
                byte_count += len(framed)
                if byte_count > 32 * 1024 * 1024:
                    raise Incomplete("receiver_byte_limit")
                pages.append(b64(framed))
                events = []
    if events or any(emitted != n for emitted in counts.values()):
        raise Incomplete("incomplete_coverage")
    coverage = dict(complete=True, eligibleRecords=n, emittedRecords=n,
                    approvedFields={k: dict(eligible=n, emitted=count, tombstoned=0) for k, count in counts.items()})
    manifest = dict(header, kind="manifest", sourceRevision=revision, completedAt=completed, mode="full",
                    baseSnapshotId=None, state="ready", eventCount=ordinal, coverage=coverage, pageDigests=hashes)
    manifest["manifestDigest"] = digest(manifest)
    binding = dict(header, sourceRevision=revision, authorityRevision=permit["authorityRevision"],
                   sourceWitness=digest([permit, revision]), state="completed", eligibleByField=counts,
                   manifestDigest=manifest["manifestDigest"])
    del binding["schemaVersion"]
    framed = encode(manifest) + b"\n"
    if byte_count + len(framed) > 32 * 1024 * 1024:
        raise Incomplete("receiver_byte_limit")
    return dict(binding=binding, manifest=b64(framed), pages=pages)


def reconcile(body, permit, indexed):
    """Read back every framed page before signing. Check coverage against SQLite."""
    rules = approved(permit)
    manifest = json.loads(base64.b64decode(body["manifest"], validate=True))
    seal = manifest.pop("manifestDigest")
    binding = body["binding"]
    hashes = manifest["pageDigests"]
    count = len(indexed)
    counts = {field: 0 for field in rules}
    expected = {key: dict(eligible=count, emitted=count, tombstoned=0) for key in rules}
    if (digest(manifest) != seal or seal != binding["manifestDigest"]
            or len(hashes) != len(body["pages"]) or manifest["eventCount"] != count * len(rules)
            or manifest["sourceRevision"] != digest(indexed)
            or manifest["coverage"] != dict(complete=True, eligibleRecords=count, emittedRecords=count,
                                             approvedFields=expected)):
        raise Incomplete("incomplete_coverage")
    ordinal = 0
    keys = list(rules)
    for index, encoded in enumerate(body["pages"]):
        page = json.loads(base64.b64decode(encoded, validate=True))
        page_digest = page.pop("pageDigest")
        if (page["pageIndex"] != index or not 0 < len(page["events"]) <= 100
                or page_digest != hashes[index] or digest(page) != page_digest
                or page["snapshotId"] != manifest["snapshotId"]):
            raise Incomplete("invalid_page")
        for event in page["events"]:
            if ordinal >= manifest["eventCount"]:
                raise Incomplete("incomplete_coverage")
            row, column = divmod(ordinal, len(keys))
            record, values = indexed[row]
            key = keys[column]
            if (event["ordinal"] != ordinal or event["recordId"] != record or event["fieldId"] != key
                    or event["value"] != dict(type=rules[key]["type"], value=values[key])):
                raise Incomplete("record_mismatch")
            counts[key] += 1
            ordinal += 1
    if ordinal != manifest["eventCount"] or counts != binding["eligibleByField"]:
        raise Incomplete("incomplete_coverage")
    return counts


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


def publish(home):
    config = json.loads((home / "publisher.json").read_bytes())
    inbox = Path(config["inbox"])
    if inbox.resolve(strict=True) != inbox:
        raise ValueError("Inbox moved")
    receiver = inbox.parent
    permit = config["grant"]["permit"]
    rules = approved(permit)
    if any(config["grant"].get(k) != permit.get(k) for k in ("scopeId", "policyRevision", "authorityRevision")):
        raise Incomplete("registration_mismatch")

    def active():
        for path in (home / "PAUSED", receiver / "REVOKED", receiver / "spacefinder.REVOKED"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise Incomplete("registration_paused")

    with closing(sqlite3.connect(home / "inventory.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        active()
        records = inventory(config)
        now = datetime.now(timezone.utc)
        db.execute("CREATE TABLE IF NOT EXISTS receipt(generation INTEGER, revision TEXT, completed TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS metadata(id TEXT PRIMARY KEY, fields TEXT NOT NULL)")
        prior = db.execute("SELECT * FROM receipt").fetchone()
        revision = digest([permit, records])
        if not prior or prior[1] != revision:
            generation = prior[0]+1 if prior else 1
            completed = utc(now)
            db.execute("DELETE FROM metadata")
            db.executemany("INSERT INTO metadata VALUES(?,?)",
                           ((key, encode(fields).decode("utf8")) for key, fields in records))
            db.execute("DELETE FROM receipt")
            db.execute("INSERT INTO receipt VALUES(?,?,?)", (generation, revision, completed))
        else:
            generation, _, completed = prior
        indexed = [(key, json.loads(values)) for key, values in db.execute(
            "SELECT id,fields FROM metadata ORDER BY id")]
        if indexed != records:
            raise ValueError("Inconsistent inventory")
        body = snapshot(permit, indexed, generation, completed)
        binding = body["binding"]
        counts = reconcile(body, permit, indexed)
        if pending(home, inbox, binding["snapshotId"], now):
            return len(indexed)
        payload = dict(body, protocol="context-rdf.delivery.v1", producer=SOURCE, state="ready",
                       eligible=sum(counts.values()), complete=True, observedAt=utc(now),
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
        status.update(profile=PROFILE, schemaVersion=VERSION, records=len(indexed), pages=len(body["pages"]),
                      fields={key: rule["type"] for key, rule in rules.items()},
                      emittedByField=counts, complete=True)
        status["packetDigest"] = hashlib.sha256(encode(packet) + b"\n").hexdigest()
        save(home / "status.json", status)
        return len(records)


def refresh(home):
    failure = home / "failure.json"
    try:
        count = publish(home)
    except Exception as error:
        reason = str(error) if isinstance(error, Incomplete) else "incomplete_inventory"
        save(failure, dict(state="unavailable", complete=False, reason=reason,
                           checkedAt=utc(datetime.now(timezone.utc))))
        raise
    failure.unlink(missing_ok=True)
    return count


if __name__ == "__main__":
    try:
        refresh(Path(__file__).resolve().parent)
    except Exception:
        sys.exit(1)
