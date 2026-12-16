"""Local search history and named result filters."""
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Optional

from scan_core import SEARCH_STORE_SUFFIX, ScanFilter

HISTORY_LIMIT = 20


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
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS recent (id INTEGER PRIMARY KEY, criteria TEXT NOT NULL UNIQUE)")
            db.execute("CREATE TABLE IF NOT EXISTS saved (key TEXT PRIMARY KEY, name TEXT NOT NULL, criteria TEXT NOT NULL)")
            yield db

    def recent(self):
        if not os.path.exists(self.path):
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
        if os.path.exists(self.path):
            with self._connection() as db:
                db.execute("DELETE FROM recent")

    def saved(self):
        if not os.path.exists(self.path):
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
        if os.path.exists(self.path):
            with self._connection() as db:
                db.execute("DELETE FROM saved WHERE key=?", (name.casefold(),))
