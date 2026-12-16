"""Opt-in, local query history. Never copy observations into the test store."""
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

from context_sources import digest


APP_ID = 0x53465154
INPUT = 256
LIMIT = 100
EXCERPT = 600
SETTINGS = dict(mode="literal-insensitive-trim-v1", input=INPUT, matches=LIMIT, excerpt=EXCERPT)


@dataclass(frozen=True)
class Receipt:
    finished: str
    refresh: str
    count: int
    reason: str
    evidence: str

    @classmethod
    def capture(cls, refresh, hits, more):
        return cls(datetime.now(timezone.utc).isoformat(timespec="microseconds"), refresh,
                   len(hits), "match limit" if more else "complete" if hits else "no matches",
                   digest(sorted(hit.comparison for hit in hits)))

    def summary(self):
        count = f"{self.count}+" if self.reason == "match limit" else str(self.count)
        return f"{self.finished[:19].replace('T', ' ')} UTC · {count} matches · {self.reason}"


@dataclass(frozen=True)
class Saved:
    key: str
    question: str
    settings: dict
    latest: Receipt
    previous: Receipt = None

    def description(self):
        text = "Latest  " + self.latest.summary()
        if self.previous:
            changed = self.previous.evidence != self.latest.evidence
            text += "\nPrevious  " + self.previous.summary()
            text += " · Shown evidence changed" if changed else " · Same shown evidence"
        return text


class Tests:
    def __init__(self, path, alias, strategy, config, location):
        path = Path(path).absolute()
        self.path = path.with_name(path.name + ".queries.sqlite")
        self.scope = digest([alias, strategy, config, location])

    def connect(self, create=False):
        if self.path.resolve() != self.path or self.path.is_symlink():
            raise ValueError("Unexpected store location")
        uri = self.path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
        db = sqlite3.connect(uri, uri=True, timeout=0.2)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                if not create or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise ValueError("Unexpected test store")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE tests(scope TEXT, key TEXT, question TEXT, settings TEXT,
                           latest TEXT, previous TEXT, PRIMARY KEY(scope,key))""")
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.commit()
            return db
        except Exception:
            db.close()
            raise

    def load(self):
        if not self.path.exists():
            return []
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT key,question,settings,latest,previous FROM tests
                                  WHERE scope=? ORDER BY rowid DESC""", (self.scope,))
            return [Saved(key, question, json.loads(settings), Receipt(**json.loads(latest)),
                          Receipt(**json.loads(previous)) if previous else None)
                    for key, question, settings, latest, previous in rows]

    def save(self, question, receipt):
        key = digest([self.scope, question, SETTINGS])
        with closing(self.connect(create=True)) as db, db:
            db.execute("""INSERT INTO tests VALUES(?,?,?,?,?,NULL)
                ON CONFLICT(scope,key) DO UPDATE SET previous=latest,latest=excluded.latest
                WHERE tests.latest != excluded.latest""",
                       (self.scope, key, question, json.dumps(SETTINGS), json.dumps(asdict(receipt))))
        return key

    def delete(self, key):
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM tests WHERE scope=? AND key=?", (self.scope, key))
