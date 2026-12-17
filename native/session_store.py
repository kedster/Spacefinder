"""SQLite connection routing for disposable, process-local SpaceFinder windows."""
from pathlib import Path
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
