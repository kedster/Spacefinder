"""Private continuity and completeness records for enrolled inventory snapshots."""
import json
import unicodedata
import uuid
from datetime import datetime, timezone

from context_catalog import pathkey


def opaque():
    return uuid.uuid4().hex


SCHEMA = """
CREATE TABLE IF NOT EXISTS transfer_coverage(
    source TEXT PRIMARY KEY REFERENCES context_sources(id) ON DELETE CASCADE,
    source_id TEXT UNIQUE NOT NULL, generation INTEGER NOT NULL,
    completed TEXT NOT NULL, revision TEXT NOT NULL, records INTEGER NOT NULL,
    exclusions TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfer_identity(
    source TEXT NOT NULL REFERENCES transfer_coverage(source) ON DELETE CASCADE,
    continuity TEXT NOT NULL, file TEXT UNIQUE NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    record_id TEXT UNIQUE NOT NULL, evidence_id TEXT UNIQUE NOT NULL,
    revision TEXT NOT NULL, name TEXT NOT NULL,
    PRIMARY KEY(source, continuity)
);
CREATE TABLE IF NOT EXISTS transfer_grant(
    scope TEXT PRIMARY KEY, source TEXT NOT NULL REFERENCES transfer_coverage(source) ON DELETE CASCADE,
    policy TEXT NOT NULL, recipient TEXT NOT NULL, purpose TEXT NOT NULL,
    expires TEXT NOT NULL, profile TEXT NOT NULL CHECK(profile='inventory-name-v1'),
    page_size INTEGER NOT NULL CHECK(page_size BETWEEN 1 AND 100),
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS transfer_review(
    scope TEXT NOT NULL REFERENCES transfer_grant(scope) ON DELETE CASCADE,
    record_id TEXT NOT NULL, revision TEXT NOT NULL, PRIMARY KEY(scope, record_id)
);
"""


def excluded_paths(db, root):
    return frozenset(map(tuple, db.execute(
        "SELECT key,tree FROM exclusions WHERE root=? AND field='' AND source=''", (root,)
    )))


class Inventory:
    """Collect proof from the existing folder traversal. Never inspect original files here."""

    def __init__(self, db, source):
        self.source = source
        self.root = "source:" + source
        self.exclusions = excluded_paths(db, self.root)
        self.exact = {row[0] for row in self.exclusions}
        self.trees = {row[0] for row in self.exclusions if row[1]}
        self.entries = {}
        self.finished = False

    def excluded(self, relative):
        key = pathkey(relative, allow_root=True)[1]
        if key in self.exact or "" in self.trees:
            return True
        while "/" in key:
            key = key.rpartition("/")[0]
            if key in self.trees:
                return True
        return False

    def observe(self, relative, metadata):
        # A catalog UUID is path-derived. Use it only for a private join. Never
        # infer continuity across replacement or an unobserved generation.
        birth = getattr(metadata, "st_birthtime_ns", None)
        if not metadata.st_ino:
            raise ValueError("inventory identity unavailable")
        if birth is None:
            # Creation time on older Windows Python, conservative change time
            # elsewhere. A changed identity must be reviewed again.
            birth = metadata.st_ctime_ns
        identity = f"{metadata.st_dev}:{metadata.st_ino}:{birth}"
        if identity in self.entries:
            raise ValueError("ambiguous inventory identity")
        self.entries[identity] = pathkey(relative)[1]

    def commit(self, db, completed, count):
        """Run inside the same transaction that activates the staged generation."""
        if (not self.finished or len(self.entries) != count
                or excluded_paths(db, self.root) != self.exclusions):
            raise ValueError("inventory coverage incomplete or exclusions changed")
        candidates = {row[0]: (row[1], row[2]) for row in db.execute("""
            SELECT f.key, f.id, n.value FROM candidate_file f
            JOIN candidate_raw n ON n.file=f.id
            WHERE n.field='Name' AND n.source='inventory' AND n.kind='text'
        """)}
        if len(candidates) != count or candidates.keys() != set(self.entries.values()):
            raise ValueError("incomplete inventory identity mapping")
        previous = {row["continuity"]: row for row in db.execute(
            "SELECT * FROM transfer_identity WHERE source=?", (self.source,))}
        db.execute("""
            INSERT INTO transfer_coverage VALUES(?,?,1,?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET generation=generation+1,
                completed=excluded.completed,revision=excluded.revision,records=excluded.records,
                exclusions=excluded.exclusions
        """, (self.source, "s-" + opaque(), completed, opaque(), count,
              json.dumps(sorted(self.exclusions))))
        db.execute("DELETE FROM transfer_identity WHERE source=?", (self.source,))

        def identities():
            for key, local in self.entries.items():
                file_id, name = candidates[local]
                old = previous.get(key)
                yield (self.source, key, file_id,
                       old["record_id"] if old else opaque(),
                       old["evidence_id"] if old else opaque(),
                       old["revision"] if old and old["name"] == name else opaque(), name)

        db.executemany("INSERT INTO transfer_identity VALUES(?,?,?,?,?,?,?)", identities())
        # Check before the refresh commits so a partial generation rolls back
        # together with its observations and identity mappings.
        _check_inventory(db, self.source, count)


class Unavailable(ValueError):
    """Do not distinguish a denied scope from an unknown source."""


def require(condition):
    if not condition:
        raise Unavailable("unavailable")


def _check_inventory(db, source, expected):
    # Keep conflicting observations in the join. Filtering to valid values
    # first would hide a second, contradictory status or inventory name.
    rows, complete = db.execute("""
        SELECT count(*), count(CASE WHEN n.kind='text' AND n.value=i.name
                                    AND t.kind='text' AND t.value='inventory_only'
                               THEN 1 END)
        FROM files f
        LEFT JOIN transfer_identity i ON i.file=f.id AND i.source=?
        LEFT JOIN raw n ON n.file=f.id AND n.field='Name' AND n.source='inventory'
        LEFT JOIN raw t ON t.file=f.id AND t.field='Extraction status' AND t.source='inventory'
        WHERE f.root=? AND f.present=1
    """, (source, "source:" + source)).fetchone()
    require(rows == complete == expected)


def _coverage(db, source):
    row = db.execute("""
        SELECT c.*, s.config, s.observations FROM transfer_coverage c JOIN context_sources s ON s.id=c.source
        WHERE c.source=? AND s.strategy='folder' AND s.state='current'
          AND s.attempt IS NULL AND s.error IS NULL AND s.last_success=c.completed
          AND s.records=c.records AND c.generation>0
    """, (source,)).fetchone()
    require(row is not None and json.loads(row["config"]).get("body") is False)
    # Reconcile the complete inventory before applying the narrower owner grant.
    # An absent identity or extraction status is not an authorized removal.
    root = "source:" + source
    # Restoring a path pruned during traversal requires a new complete scan.
    require(set(map(tuple, json.loads(row["exclusions"]))) <= excluded_paths(db, root))
    total = db.execute("""SELECT count(*) FROM files f JOIN raw r ON r.file=f.id
                          WHERE f.root=? AND f.present=1""", (root,)).fetchone()[0]
    require(total == row["observations"])
    _check_inventory(db, source, row["records"])
    return row


def _visible(db, source, scope=None):
    # Never project paths, corrected names, raw content or unreviewed fields.
    rows = db.execute("""
        SELECT i.record_id, i.evidence_id, i.revision, n.value, r.revision AS reviewed
        FROM transfer_identity i JOIN active_observations n ON n.file_id=i.file
        LEFT JOIN transfer_review r ON r.scope=? AND r.record_id=i.record_id
        WHERE i.source=? AND n.root=? AND n.field='Name' AND n.source='inventory'
          AND n.kind='text' AND n.edited=0 AND (? IS NULL OR r.record_id IS NOT NULL)
        ORDER BY i.record_id
    """, (scope, source, "source:" + source, scope))
    result = {}
    for row in rows:
        key = row["record_id"]
        require(key not in result)
        if scope is not None:
            require(row["reviewed"] == row["revision"])
            _check_name(row["value"])
        result[key] = row
    return result


def _check_name(name):
    folded = unicodedata.normalize("NFKC", name)
    require(0 < len(name) <= 2048 and folded.strip() not in ("", ".", ".."))
    require(not any(c in "/\\:?#@%" or unicodedata.category(c).startswith("C") for c in folded))


def reviewable(db, source):
    """Private owner API. Return the generation token and names for explicit selection."""
    with db:
        db.execute("BEGIN")
        coverage = _coverage(db, source)
        return coverage["revision"], {k: v["value"] for k, v in _visible(db, source).items()}


def _review(db, source, scope, generation, names, *, renew=False):
    require(_coverage(db, source)["revision"] == generation)
    visible = _visible(db, source)
    for key, name in names.items():
        require(key in visible and name == visible[key]["value"])
        _check_name(name)
        revision = visible[key]["revision"]
        if renew:
            changed = db.execute("""
                UPDATE transfer_review SET revision=? WHERE scope=? AND record_id=?
            """, (revision, scope, key))
            require(changed.rowcount == 1)
        else:
            db.execute("INSERT INTO transfer_review VALUES(?,?,?)", (scope, key, revision))


def approve(db, source, generation, names, *, recipient, purpose, expires, page_size=100):
    """Explicit local owner action. The scope cannot grow. Revocation is immediate."""
    require(all(isinstance(v, str) and v.strip() for v in (recipient, purpose)))
    require(type(page_size) is int and 1 <= page_size <= 100)
    require(isinstance(expires, datetime) and expires.tzinfo is not None
            and expires > datetime.now(timezone.utc))
    scope = opaque()
    with db:
        db.execute("BEGIN IMMEDIATE")
        require(_coverage(db, source)["revision"] == generation)
        db.execute("""
            INSERT INTO transfer_grant VALUES(?,?,?,?,?,?,'inventory-name-v1',?,0)
        """, (scope, source, opaque(), recipient, purpose,
              expires.astimezone(timezone.utc).isoformat(), page_size))
        _review(db, source, scope, generation, names)
    return scope


def confirm_changes(db, scope, generation, names):
    """A renamed item needs another review. Adding records requires a new grant."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        grant = db.execute("SELECT * FROM transfer_grant WHERE scope=? AND revoked=0",
                           (scope,)).fetchone()
        require(grant and datetime.fromisoformat(grant["expires"]) > datetime.now(timezone.utc))
        _review(db, grant["source"], scope, generation, names, renew=True)


def revoke(db, scope):
    with db:
        db.execute("UPDATE transfer_grant SET revoked=1 WHERE scope=?", (scope,))


def authorized(db, scope, recipient, purpose):
    grant = db.execute("""
        SELECT * FROM transfer_grant WHERE scope=? AND recipient=? AND purpose=?
        AND revoked=0 AND profile='inventory-name-v1'
    """, (scope, recipient, purpose)).fetchone()
    require(grant and datetime.fromisoformat(grant["expires"]) > datetime.now(timezone.utc))
    return grant


def projection(db, scope, recipient, purpose):
    grant = authorized(db, scope, recipient, purpose)
    coverage = _coverage(db, grant["source"])
    return grant, coverage, list(_visible(db, grant["source"], scope).values())
