"""Cancellable index searches, local search history and named result filters."""
import json
import os
import queue
import sqlite3
import session_store
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from reports import file_rows
from scan_core import SEARCH_STORE_SUFFIX, ScanFilter

HISTORY_LIMIT = 20
RESULT_LIMIT = 1000


class SearchWorker(threading.Thread):
    """Read a single snapshot without touching Tk or its SQLite connection."""

    def __init__(self, index_path, args):
        super().__init__(daemon=True)
        self.index_path = index_path
        self.args = args
        self.cancelled = threading.Event()
        self.rows = queue.SimpleQueue()  # bounded by RESULT_LIMIT

    def run(self):
        try:
            with closing(session_store.connect(self.index_path, mode="ro", timeout=0.25)) as db:
                db.execute("PRAGMA query_only=ON")
                # Also interrupt queries that scan many rows before a match.
                db.set_progress_handler(self.cancelled.is_set, 500)
                db.execute("BEGIN")
                # Publish the first hit immediately, then group work to avoid
                # contending with Tk at every SQLite step and redraw.
                batch = []
                publish_at = 0
                for row in file_rows(db, limit=RESULT_LIMIT, **self.args):
                    if self.cancelled.is_set():
                        return
                    batch.append(row)
                    if len(batch) >= 256 or time.monotonic() >= publish_at:
                        for result in batch:
                            self.rows.put(result)
                        batch.clear()
                        publish_at = time.monotonic() + 0.025
                for result in batch:
                    self.rows.put(result)
        except (sqlite3.Error, ValueError, OSError) as exc:
            if not self.cancelled.is_set():
                self.rows.put(exc)
        finally:
            self.rows.put(None)


@dataclass(frozen=True)
class SearchCriteria:
    query: str = ""
    category: str = "All"
    extension: Optional[str] = None
    filters: ScanFilter = ScanFilter()
    folders: tuple = ()
    file_types: tuple = ()
    size_label: str = "Any size"
    age_label: str = "Any age"

    def __post_init__(self):
        object.__setattr__(self, "query", self.query.strip())

    def search_args(self):
        return {"query": self.query, "category": self.category, "extension": self.extension,
                "filters": self.filters if self.filters != ScanFilter() else None}

    def to_json(self):
        data = {"query": self.query, "category": self.category, "extension": self.extension,
                "filters": self.filters.to_dict()}
        if self.folders:
            data.update(folders=self.folders, file_types=self.file_types,
                        size_label=self.size_label, age_label=self.age_label)
        return json.dumps(data)

    @classmethod
    def from_json(cls, stored):
        criteria = json.loads(stored)
        return cls(criteria["query"], criteria["category"], criteria["extension"],
                   ScanFilter(**criteria["filters"]), tuple(criteria.get("folders", ())),
                   tuple(criteria.get("file_types", ())), criteria.get("size_label", "Any size"),
                   criteria.get("age_label", "Any age"))


class SearchStore:
    """Keep searches alongside their index, independently of scans and snapshots."""

    def __init__(self, index_path):
        self.path = os.path.abspath(index_path) + SEARCH_STORE_SUFFIX

    @contextmanager
    def _connection(self):
        with closing(session_store.connect(self.path, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS recent (id INTEGER PRIMARY KEY, criteria TEXT NOT NULL UNIQUE)")
            db.execute("CREATE TABLE IF NOT EXISTS saved (key TEXT PRIMARY KEY, name TEXT NOT NULL, criteria TEXT NOT NULL)")
            yield db

    def recent(self):
        if not session_store.exists(self.path):
            return []
        with self._connection() as db:
            return [SearchCriteria.from_json(criteria) for (criteria,) in
                    db.execute("SELECT criteria FROM recent ORDER BY id DESC")]

    def remember(self, criteria):
        if criteria == SearchCriteria():
            return
        with self._connection() as db:
            db.execute("INSERT OR REPLACE INTO recent(criteria) VALUES(?)", (criteria.to_json(),))
            db.execute("DELETE FROM recent WHERE id IN (SELECT id FROM recent ORDER BY id DESC LIMIT -1 OFFSET ?)",
                       (HISTORY_LIMIT,))

    def clear_history(self):
        if session_store.exists(self.path):
            with self._connection() as db:
                db.execute("DELETE FROM recent")

    def saved(self):
        if not session_store.exists(self.path):
            return []
        with self._connection() as db:
            return [(name, SearchCriteria.from_json(criteria)) for name, criteria in
                    db.execute("SELECT name, criteria FROM saved ORDER BY key")]

    def save(self, name, criteria, *, replace=False):
        name = name.strip()
        if not name:
            raise ValueError("Enter a name for this search.")
        conflict = "DO UPDATE SET name=excluded.name, criteria=excluded.criteria" if replace else "DO NOTHING"
        with self._connection() as db:
            result = db.execute(f"INSERT INTO saved(key, name, criteria) VALUES(?,?,?) ON CONFLICT(key) {conflict}",
                                (name.casefold(), name, criteria.to_json()))
            return result.rowcount == 1

    def remove(self, name):
        if session_store.exists(self.path):
            with self._connection() as db:
                db.execute("DELETE FROM saved WHERE key=?", (name.casefold(),))
