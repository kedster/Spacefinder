"""SQLite connection routing for disposable, process-local SpaceFinder windows."""
from pathlib import Path
from contextlib import closing
import os
import re
import sqlite3
import threading
from uuid import uuid4


_lock = threading.RLock()
_sessions = {}
_PREFIX = re.compile(r"\.spacefinder-private-[0-9a-f]{32}", re.I)


def _folder(path):
    return Path(os.path.abspath(path)).parent


def private(path):
    # Recognize even a *closed* session so a late worker can never fall back to disk.
    return path is not None and bool(_PREFIX.fullmatch(_folder(path).name))


def begin():
    # This path is an opaque key shared by existing readers. Never create it.
    folder = Path.home() / (".spacefinder-private-" + uuid4().hex)
    with _lock:
        _sessions[folder] = {}
    return str(folder / "index.db")


def end(index):
    with _lock:
        for anchor in _sessions.pop(_folder(index), {}).values():
            anchor.close()


def exists(path):
    if not private(path):
        return os.path.exists(path)
    with _lock:
        return Path(path).name in _sessions.get(_folder(path), {})


def connect(path, *, mode=None, timeout=5):
    if not private(path):
        if mode:
            return sqlite3.connect(Path(path).absolute().as_uri()+"?mode="+mode, uri=True, timeout=timeout)
        return sqlite3.connect(path, timeout=timeout)
    folder = _folder(path)
    name = Path(path).name
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
        raise sqlite3.OperationalError("Invalid private database key.")
    uri = f"file:{folder.name}-{name}?mode=memory&cache=shared"
    with _lock:
        stores = _sessions.get(folder)
        if stores is None:
            raise sqlite3.OperationalError("Private session closed.")
        if name not in stores:
            if mode in ("ro", "rw"):
                raise sqlite3.OperationalError("Private data unavailable.")
            # Keep each store alive between worker connections, until window close.
            stores[name] = sqlite3.connect(uri, uri=True, check_same_thread=False)
        db = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        return db
    except Exception:
        db.close()
        raise


def _adjust(db, folder, size, count):
    db.execute("""UPDATE dirs SET own_size=own_size+?, own_count=own_count+?,
                  empty=0 WHERE id=?""", (size, count, folder))
    db.execute("""WITH RECURSIVE chain(id) AS (
                  SELECT ? UNION SELECT d.parent FROM dirs d JOIN chain c ON d.id=c.id WHERE d.parent>0)
                  UPDATE dirs SET size=size+?, file_count=file_count+? WHERE id IN chain""", (folder, size, count))


def _remove(db, folder, name):
    found = db.execute("SELECT size FROM files WHERE dir=? AND name=?", (folder, name)).fetchone()
    if found:
        db.execute("DELETE FROM files WHERE dir=? AND name=?", (folder, name))
        db.execute("DELETE FROM inventory_keys WHERE dir=? AND name=?", (folder, name))
        _adjust(db, folder, -found[0], -1)


def apply_transfers(index, results, by_path):
    """Reflect confirmed operations in the current view without reading any directory."""
    if not private(index):
        raise ValueError("A private window is required.")
    receipt = dict(state="private", indexed=0, outside=0)
    with closing(connect(index, mode="rw")) as db, db:
        for result in results:
            if result.status not in ("moved", "duplicated"):
                continue
            item = result.item
            row = by_path[os.path.normcase(os.path.normpath(item.source))]
            if result.status == "moved":
                _remove(db, row.directory, row.name)
            folder, name = os.path.split(item.destination)
            known = db.execute("SELECT id FROM dirs WHERE path=? COLLATE NOCASE", (folder,)).fetchone()
            if not known:
                receipt["outside"] += 1
                continue
            _remove(db, known[0], name)
            db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)",
                       (known[0], name, name.lower(), row.extension, row.category, row.size,
                        row.modified if item.modified is None else item.modified, row.accessed, row.system))
            _adjust(db, known[0], row.size, 1)
            receipt["indexed"] += 1
        db.execute("UPDATE inventory_receipt SET revision=randomblob(16)")
    return receipt


def forget_recycled(index, paths):
    if not private(index):
        raise ValueError("A private window is required.")
    with closing(connect(index, mode="rw")) as db, db:
        for path in paths:
            tree = db.execute("""WITH RECURSIVE tree(id) AS (
                SELECT id FROM dirs WHERE path=? COLLATE NOCASE UNION
                SELECT d.id FROM dirs d JOIN tree t ON d.parent=t.id)
                SELECT id FROM tree""", (path,)).fetchall()
            if tree:
                for (did,) in tree:
                    for (name,) in db.execute("SELECT name FROM files WHERE dir=?", (did,)).fetchall():
                        _remove(db, did, name)
                db.executemany("DELETE FROM dirs WHERE id=?", tree)
            else:
                folder, name = os.path.split(path)
                found = db.execute("SELECT id FROM dirs WHERE path=? COLLATE NOCASE", (folder,)).fetchone()
                if found:
                    _remove(db, found[0], name)
        db.execute("UPDATE inventory_receipt SET revision=randomblob(16)")
