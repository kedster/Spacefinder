"""SQLite scan index shared by the desktop app and the command line."""
import fnmatch
import hashlib
import json
import os
import sqlite3
import session_store
import stat
import threading
import time
from contextlib import closing
from dataclasses import asdict, dataclass

from windows_disk import disk_entries, io_path, read_journal, signed_file_ref


DB_PATH = os.path.join(os.path.expanduser("~"), ".spacefinder", "index.db")
SEARCH_STORE_SUFFIX = ".searches.db"
CATEGORIES = {
    "Pictures": "jpg jpeg png gif bmp webp tif tiff heic heif raw cr2 nef arw dng svg ico psd",
    "Videos": "mp4 mkv avi mov wmv flv webm m4v mpg mpeg ts m2ts 3gp vob",
    "Audio": "mp3 wav flac aac ogg m4a wma opus aiff",
    "Documents": "pdf doc docx xls xlsx ppt pptx txt rtf odt csv md epub",
    "Archives": "zip rar 7z tar gz bz2 xz iso cab",
    "Code": "py js ts c cpp h cs java go rs html css json xml yml yaml sh bat ps1",
    "Programs": "exe dll msi sys",
}
EXT_CAT = {e: c for c, exts in CATEGORIES.items() for e in exts.split()}
REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
SCHEMA_VERSION = 2
SCHEMA = (
    "CREATE TABLE meta(root TEXT, scanned REAL)",
    "CREATE TABLE scan_info(config TEXT, skipped INTEGER, links INTEGER, backends TEXT)",
    """CREATE TABLE dirs(id INTEGER PRIMARY KEY, parent INTEGER NOT NULL, name TEXT NOT NULL,
           path TEXT UNIQUE, size INTEGER NOT NULL DEFAULT 0, file_count INTEGER NOT NULL DEFAULT 0,
           mtime REAL NOT NULL DEFAULT 0, own_size INTEGER NOT NULL DEFAULT 0,
           own_count INTEGER NOT NULL DEFAULT 0, empty INTEGER NOT NULL DEFAULT 0,
           depth INTEGER NOT NULL, seen INTEGER NOT NULL, skipped INTEGER NOT NULL DEFAULT 0,
           links INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE files(dir INTEGER NOT NULL, name TEXT NOT NULL, lname TEXT NOT NULL,
           ext TEXT NOT NULL, cat TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL,
           atime REAL NOT NULL, system INTEGER NOT NULL, PRIMARY KEY(dir, name)) WITHOUT ROWID""",
    "CREATE INDEX idx_dirs_parent ON dirs(parent, size DESC)",
    "CREATE INDEX idx_dirs_depth ON dirs(depth)",
    "CREATE INDEX idx_files_dir ON files(dir, size DESC)",
    "CREATE INDEX idx_files_size ON files(size DESC)",
    "CREATE INDEX idx_files_cat ON files(cat, size DESC)",
)


def connect(path=None):
    path = os.path.abspath(path or DB_PATH)
    if session_store.private(path):
        return session_store.connect(path, timeout=15)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        db.close()
        raise
    return db


def is_current(db):
    return db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def file_identity(entry, data, parent):
    """Private continuity key, independent of directory spelling or file name."""
    inode = getattr(data, "st_ino", None) or entry.reference
    if not inode and hasattr(entry, "entry"):
        try:
            inode = entry.entry.inode()
        except OSError:
            return None
    birth = getattr(data, "st_birthtime_ns", None)
    if birth is None and os.name == "nt":
        birth = getattr(data, "st_ctime_ns", None)
    if not inode:
        return None
    volume = getattr(data, "st_dev", None) or getattr(parent, "st_dev", None)
    return hashlib.blake2b(f"{volume}:{inode}:{birth}".encode(), digest_size=16).digest()


def has_journal_checkpoints(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ntfs_checkpoints'").fetchone()
                and db.execute("SELECT 1 FROM ntfs_checkpoints LIMIT 1").fetchone())


def validate_index(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == SCHEMA_VERSION:
        return
    objects = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )}
    legacy = {
        "dirs": ("id", "parent", "name", "size"),
        "files": ("dir", "name", "lname", "ext", "cat", "size", "mtime"),
        "meta": ("root", "scanned"),
    }
    if version == 0 and (not objects or (
            objects == legacy.keys()
            and all(tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})")) == columns
                    for table, columns in legacy.items())
    )):
        return
    raise ValueError("The selected database is not a supported Spacefinder index.")


@dataclass(frozen=True)
class ScanFilter:
    include_ext: tuple = ()
    exclude_ext: tuple = ()
    include_name: tuple = ()
    exclude_name: tuple = ()
    min_size: int = 0
    max_size: int = None
    modified_after: float = None
    modified_before: float = None
    exclude_dir: tuple = ()

    def __post_init__(self):
        for key in ("include_ext", "exclude_ext"):
            values = tuple(sorted({value.strip().lower().lstrip(".") for value in getattr(self, key)}))
            object.__setattr__(self, key, values)
        for key in ("include_name", "exclude_name", "exclude_dir"):
            object.__setattr__(self, key, tuple(sorted(set(getattr(self, key)))))
        if self.min_size < 0 or (self.max_size is not None and self.max_size < self.min_size):
            raise ValueError("Invalid file size range.")
        if (self.modified_after is not None and self.modified_before is not None
                and self.modified_after > self.modified_before):
            raise ValueError("Invalid modification date range.")

    def to_dict(self):
        values = asdict(self)
        if not self.exclude_dir:
            # Keep existing scan configurations and search records comparable.
            del values["exclude_dir"]
        return values

    def excludes_directory(self, name, relative):
        return any(glob(name, relative, pattern) for pattern in self.exclude_dir)

    def matches(self, name, relative, ext, size, mtime):
        return ((not self.include_ext or ext in self.include_ext)
                and ext not in self.exclude_ext
                and (not self.include_name or any(glob(name, relative, p) for p in self.include_name))
                and not any(glob(name, relative, p) for p in self.exclude_name)
                and size >= self.min_size and (self.max_size is None or size <= self.max_size)
                and (self.modified_after is None or mtime >= self.modified_after)
                and (self.modified_before is None or mtime <= self.modified_before))


def glob(name, path, pattern):
    return fnmatch.fnmatchcase(name.casefold(), pattern.casefold()) or fnmatch.fnmatchcase(
        path.replace("\\", "/").casefold(), pattern.replace("\\", "/").casefold()
    )


def normpath(path):
    path = os.path.expanduser(os.fspath(path))
    if os.name == "nt" and len(path) == 2 and path[1] == ":":
        path += os.sep
    return os.path.abspath(path)


def index_artifacts(path):
    path = normpath(path)
    if session_store.private(path):
        return index_artifacts(DB_PATH)
    suffixes = ("", "-wal", "-shm", "-journal", ".previous", ".scheduled", ".watch.jsonl", ".settings.json")
    search_suffixes = tuple(SEARCH_STORE_SUFFIX + suffix for suffix in ("", "-journal", "-wal", "-shm"))
    review_suffixes = tuple(".media.sqlite" + suffix for suffix in ("", "-journal", "-wal", "-shm"))
    return tuple(path + suffix for suffix in suffixes + search_suffixes + review_suffixes)


def contains(root, path):
    try:
        root, path = os.path.normcase(root), os.path.normcase(path)
        return os.path.commonpath((root, path)) == root
    except ValueError:
        return False


def normalize_targets(paths):
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    result = []
    for absolute in sorted({normpath(path) for path in paths}, key=lambda p: (len(p), os.path.normcase(p), p)):
        if not any(contains(other, absolute) for other in result):
            result.append(absolute)
    if not result:
        raise ValueError("Select at least one scan target.")
    return result


def skip_link(attributes):
    return bool(getattr(attributes, "st_file_attributes", 0) & REPARSE)


class ScanCancelled(Exception):
    pass


class Scanner:
    """Scan into one transaction so readers see the last completed scan."""

    def __init__(self, root, *, db_path=None, filters=None, incremental=False, changed=(), backend="auto",
                 journal_only=False, enrich=False):
        self.roots = normalize_targets(root)
        self.root = self.roots[0] if len(self.roots) == 1 else "Scan targets"
        self.db_path = normpath(db_path or DB_PATH)
        if session_store.private(self.db_path) and any(
                p.replace("/", "\\").upper().removeprefix("\\\\?\\").startswith("H:") for p in self.roots):
            raise ValueError("That volume is excluded.")
        self.filters = filters or ScanFilter()
        self.incremental = incremental or journal_only
        self.journal_only = journal_only
        self.enrich = enrich
        self.enricher = None
        self.changed = normalize_targets(changed) if changed else []
        self.backend = backend
        self.files = self.dirs = self.skipped = self.links = 0
        self.backends = {}
        self.warnings = {}
        self._root_ids = {}
        self.unavailable_root = None
        self.cancel = self.done = self.cancelled = False
        self.error = None
        self._gate = threading.Event()
        self._gate.set()
        self.waiting = threading.Event()

    @property
    def paused(self):
        return not self._gate.is_set()

    def pause(self):
        self._gate.clear()

    def resume(self):
        self._gate.set()

    def stop(self):
        self.cancel = True
        self.resume()

    def checkpoint(self):
        if not self._gate.is_set() and not self.cancel:
            self.waiting.set()
            try:
                while not self.cancel and not self._gate.wait(0.1):
                    pass
            finally:
                self.waiting.clear()
        # stop() also wakes a paused worker. Check again before permitting
        # the final checkpoint to return to the transaction's commit.
        if self.cancel:
            raise ScanCancelled

    def run(self):
        try:
            self.checkpoint()
            if self.enrich:
                from enrichment import Enricher
                self.enricher = Enricher(self.db_path, self)
                self.enricher.start()
            self._run()
        except ScanCancelled:
            self.cancelled = True
        except Exception as exc:
            self.error = exc
        finally:
            if self.enricher:
                if self.cancelled or self.error or (self.journal_only and not self.dirs):
                    self.enricher.cancel()
                else:
                    self.enricher.ready.set()
                if self.enrich != "background" and self.enricher.ident:
                    self.enricher.join()
            self.done = True

    def _validate_root(self, path):
        self.checkpoint()
        try:
            info = os.lstat(io_path(path))
            if not stat.S_ISDIR(info.st_mode) or skip_link(info):
                if path not in self._root_ids:
                    raise ValueError(f"Scan target must be a directory without a junction or symlink: {path}")
                raise OSError("Scan target changed during refresh.")
            identity = (info.st_dev, info.st_ino)
            if self._root_ids.setdefault(path, identity) != identity:
                raise OSError("Scan target changed during refresh.")
        except OSError as exc:
            self.unavailable_root = path
            self.skipped += 1
            raise OSError("Scan target unavailable or changed. Check the connection and retry.") from exc

    def _run(self):
        if not self.journal_only:
            for path in self.roots:
                self._validate_root(path)
        config = json.dumps({"roots": self.roots, "filters": self.filters.to_dict(), "backend": self.backend})
        with closing(connect(self.db_path)) as db, db:
            if not session_store.private(self.db_path):
                db.execute("PRAGMA temp_store=FILE")
            db.execute("BEGIN IMMEDIATE")
            validate_index(db)
            previous = db.execute("SELECT config, backends, skipped FROM scan_info").fetchone() if is_current(db) else None
            # A fresh rebuild drops the old tables inside this transaction.
            # Remember whether rollback can preserve a complete or legacy index.
            protect_index = previous[2] == 0 if previous else bool(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone())
            reuse = self.incremental and previous and previous[0] == config
            fresh_build = not reuse
            if self.changed and not reuse:
                raise ValueError("A targeted rescan requires a matching completed scan.")
            if self.journal_only and not reuse:
                raise ValueError("The scan configuration changed. Enable live NTFS updates again.")
            if not reuse:
                for table in ("files", "dirs", "meta", "scan_info"):
                    db.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in SCHEMA:
                    if statement.startswith("CREATE INDEX "):
                        continue
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            else:
                self.backends = json.loads(previous[1])
            db.execute("""CREATE TABLE IF NOT EXISTS inventory_keys(
                dir INTEGER, name TEXT, identity BLOB, PRIMARY KEY(dir,name)) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS inventory_receipt(
                source BLOB, generation INTEGER, revision BLOB, scanned REAL)""")
            if fresh_build:
                db.execute("DELETE FROM inventory_keys")
            db.execute("""CREATE TABLE IF NOT EXISTS ntfs_checkpoints(
                          volume TEXT PRIMARY KEY, identity TEXT NOT NULL, last_usn INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS ntfs_folders(
                          directory INTEGER PRIMARY KEY, volume TEXT NOT NULL, reference INTEGER NOT NULL,
                          UNIQUE(volume,reference))""")
            if not reuse:
                db.execute("DELETE FROM ntfs_checkpoints")
                db.execute("DELETE FROM ntfs_folders")

            excluded = {os.path.normcase(path) for path in index_artifacts(self.db_path)}
            if self.changed:
                scopes = [(self._cached_path(db, path), None, "selected") for path in self.changed]
            else:
                scopes = []
                markers = {}
                checkpoints = {volume: (identity, cursor) for volume, identity, cursor in db.execute(
                    "SELECT volume,identity,last_usn FROM ntfs_checkpoints")} if reuse else {}
                for root in self.roots:
                    previous_marker = checkpoints.get(root)
                    if self.journal_only:
                        if previous_marker is None:
                            continue
                        self._validate_root(root)
                    delta = self._journal_scope(db, root, previous_marker, excluded) if previous_marker else None
                    if delta is None:
                        scopes.append((root, root, "full"))
                    else:
                        marker, paths = delta
                        scopes.extend((path, root, "journal") for path in paths)
                        if marker != previous_marker:
                            markers[root] = marker
                        self.backends[root] = "MFT + USN"
                if self.journal_only and not scopes:
                    # Persist journal progress with index changes to avoid generating new index USN records while idle.
                    return
                for root, marker in markers.items():
                    self._save_checkpoint(db, root, marker)

            if not fresh_build:
                db.execute("CREATE TEMP TABLE seen_files AS SELECT * FROM files WHERE 0")
                db.execute("CREATE UNIQUE INDEX seen_names ON seen_files(name)")
            db.execute("CREATE TEMP TABLE rescan_scope(id INTEGER PRIMARY KEY)")
            db.execute("CREATE TEMP TABLE rollup_scope(id INTEGER PRIMARY KEY)")
            # Each transaction uses a new generation even if the wall clock moves backwards.
            generation = db.execute("SELECT COALESCE(MAX(seen),0)+1 FROM dirs").fetchone()[0]
            if len(self.roots) > 1:
                db.execute("INSERT OR IGNORE INTO dirs(id,parent,name,depth,seen) VALUES(1,0,?,0,?)",
                           (self.root, generation))
                db.execute("UPDATE dirs SET seen=? WHERE id=1", (generation,))
            for path, base, mode in scopes:
                if base is None:
                    base = next(root for root in self.roots if contains(root, path))
                cached = db.execute("SELECT id,parent,depth FROM dirs WHERE path=?", (path,)).fetchone()
                if cached:
                    did, parent, depth = cached
                    db.execute("""WITH RECURSIVE sub(id) AS (
                                      SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN sub ON d.parent=sub.id
                                  ) INSERT OR IGNORE INTO rescan_scope SELECT id FROM sub""", (did,))
                else:
                    parent = int(len(self.roots) > 1)
                    depth = parent
                if mode != "journal":
                    db.execute("DELETE FROM ntfs_checkpoints WHERE volume=?", (base,))
                if mode == "full":
                    db.execute("DELETE FROM ntfs_folders WHERE volume=?", (base,))
                marker = self._scan_scope(db, path, base, parent, depth, generation, excluded, mode,
                                          fresh_build=fresh_build)
                if marker:
                    self._save_checkpoint(db, base, marker)

            if self.skipped and protect_index:
                self.checkpoint()
                raise OSError(f"Scan incomplete. {self.skipped:,} unreadable entries. "
                              "The previous index was kept. Check access and retry.")
            if fresh_build:
                for statement in SCHEMA:
                    if statement.startswith("CREATE INDEX "):
                        db.execute(statement)
            else:
                stale = "seen<>? AND id IN (SELECT id FROM rescan_scope)"
                db.execute(f"DELETE FROM inventory_keys WHERE dir IN (SELECT id FROM dirs WHERE {stale})", (generation,))
                db.execute(f"DELETE FROM files WHERE dir IN (SELECT id FROM dirs WHERE {stale})", (generation,))
                db.execute(f"DELETE FROM ntfs_folders WHERE directory IN (SELECT id FROM dirs WHERE {stale})",
                           (generation,))
                db.execute(f"DELETE FROM dirs WHERE {stale}", (generation,))
            db.execute("""WITH RECURSIVE ancestors(id) AS (
                              SELECT id FROM dirs WHERE seen=?
                              UNION SELECT d.parent FROM dirs d JOIN ancestors a ON d.id=a.id WHERE d.parent>0
                          ) INSERT INTO rollup_scope SELECT id FROM ancestors""", (generation,))
            self._rollup(db)
            current = db.execute("SELECT COALESCE(SUM(skipped),0), COALESCE(SUM(links),0) FROM dirs").fetchone()
            db.execute("DELETE FROM meta")
            db.execute("INSERT INTO meta VALUES(?,?)", (self.root, time.time()))
            if db.execute("SELECT 1 FROM inventory_receipt").fetchone():
                db.execute("UPDATE inventory_receipt SET generation=generation+1, revision=randomblob(16), scanned=(SELECT scanned FROM meta)")
            else:
                db.execute("INSERT INTO inventory_receipt SELECT randomblob(16),1,randomblob(16),scanned FROM meta")
            db.execute("DELETE FROM scan_info")
            db.execute("INSERT INTO scan_info VALUES(?,?,?,?)", (config, *current, json.dumps(self.backends)))
            # A source can disappear or be replaced while the worker is paused
            # or rolling up totals. Only recheck roots this run actually used.
            for root in self._root_ids:
                self._validate_root(root)
            self.checkpoint()

    def _save_checkpoint(self, db, root, marker):
        db.execute("INSERT OR REPLACE INTO ntfs_checkpoints VALUES(?,?,?)", (root, *marker))

    def _journal_scope(self, db, root, previous, excluded):
        index_folder = os.path.dirname(self.db_path)
        ignored = {}
        if contains(root, index_folder):
            try:
                reference = os.stat(io_path(index_folder)).st_ino
            except OSError:
                reference = 0
            if reference:
                ignored = {"ignored_parent": signed_file_ref(reference),
                           "ignored_names": {os.path.basename(path) for path in excluded}}
        delta = read_journal(root, previous, self.checkpoint, **ignored)
        if delta is None:
            return None
        marker, references = delta
        paths = []
        for reference in references:
            row = db.execute("""SELECT d.path FROM ntfs_folders n JOIN dirs d ON d.id=n.directory
                                WHERE n.volume=? AND n.reference=?""", (root, reference)).fetchone()
            if not row or not row[0] or not contains(root, row[0]):
                return None
            paths.append(row[0])
        paths = normalize_targets(paths) if paths else []
        for path in paths:
            try:
                info = os.lstat(io_path(path))
                if not stat.S_ISDIR(info.st_mode) or skip_link(info):
                    return None
            except OSError:
                return None
        return marker, paths

    def _cached_path(self, db, path):
        found = db.execute("SELECT path FROM dirs WHERE path=?", (path,)).fetchone()
        if not found and os.name == "nt":
            resolved = os.path.normcase(path)
            db.create_function("native_path_key", 1, lambda value: os.path.normcase(value) if value else "")
            matches = db.execute("SELECT path FROM dirs WHERE native_path_key(path)=? LIMIT 2", (resolved,)).fetchall()
            if len(matches) == 1:
                found = matches[0]
        if not found:
            raise ValueError(f"Folder is outside the cached scan: {path}")
        return found[0]

    def _scan_scope(self, db, path, base, parent, depth, generation, excluded, mode, *, fresh_build=False):
        match_files = self.filters.matches
        f = self.filters
        needs_file_filter = bool(f.include_ext or f.exclude_ext or f.include_name or f.exclude_name
                                 or f.min_size or f.max_size is not None or f.modified_after is not None
                                 or f.modified_before is not None)
        match_names = bool(f.include_name or f.exclude_name)
        # A fresh, empty index has nothing to reconcile. The primary key still
        # enforces per-directory name uniqueness while loading rows directly.
        insert_batch = ("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)" if fresh_build
                        else "INSERT INTO seen_files VALUES(?,?,?,?,?,?,?,?,?)")
        with disk_entries(db, path, self.backend if mode == "full" else "crawl",
                          self.checkpoint) as (entries, backend, warning):
            journal = entries.journal if backend == "mft" else None
            if mode == "full":
                self.backends[path] = backend
            if warning:
                self.warnings[path] = warning
            root_ref = entries.root_ref if backend == "mft" else None
            pending = [(path, parent, depth, root_ref)]
            while pending:
                self.checkpoint()
                folder, parent, depth, reference = pending.pop()
                name = folder if os.path.normcase(folder) == os.path.normcase(base) else os.path.basename(folder)
                info = None
                try:
                    info = os.lstat(io_path(folder))
                except OSError:
                    pass
                if self.changed and folder == path and (info is None or not stat.S_ISDIR(info.st_mode) or skip_link(info)):
                    # Refresh the parent to record a removal, rename, or newly installed link.
                    raise ValueError(f"Folder changed or is inaccessible. Refresh its parent instead: {path}")
                db.execute("""INSERT INTO dirs(parent,name,path,depth,seen,mtime) VALUES(?,?,?,?,?,?)
                              ON CONFLICT(path) DO UPDATE SET parent=excluded.parent,name=excluded.name,
                              depth=excluded.depth,seen=excluded.seen,mtime=excluded.mtime""",
                           (parent, name, folder, depth, generation, info.st_mtime if info else 0))
                did = db.execute("SELECT id FROM dirs WHERE path=?", (folder,)).fetchone()[0]
                if journal and reference is not None:
                    db.execute("INSERT OR REPLACE INTO ntfs_folders VALUES(?,?,?)", (did, base, reference))
                elif mode == "journal" and info and info.st_ino:
                    file_ref = signed_file_ref(info.st_ino)
                    db.execute("INSERT OR REPLACE INTO ntfs_folders VALUES(?,?,?)", (did, base, file_ref))
                if not fresh_build:
                    db.execute("DELETE FROM seen_files")
                    db.execute("DELETE FROM inventory_keys WHERE dir=?", (did,))
                size = count = skipped = links = observed = 0
                batch = []
                identities = []
                try:
                    if info is None:
                        skipped += 1
                    elif not stat.S_ISDIR(info.st_mode) or skip_link(info):
                        links += 1
                    else:
                        for entry in entries(folder, reference):
                            self.checkpoint()
                            observed += 1
                            entry_path = os.path.join(folder, entry.name)
                            if os.path.normcase(entry_path) in excluded:
                                continue
                            try:
                                if entry.is_link():
                                    links += 1
                                elif entry.is_dir():
                                    if self.filters.exclude_dir and self.filters.excludes_directory(
                                            entry.name, os.path.relpath(entry_path, base)):
                                        continue
                                    pending.append((entry_path, did, depth + 1, entry.reference))
                                else:
                                    data = entry.info()
                                    if not stat.S_ISREG(data.st_mode):
                                        continue
                                    ext = os.path.splitext(entry.name)[1][1:].lower()
                                    relative = os.path.relpath(entry_path, base) if match_names else ""
                                    if not needs_file_filter or match_files(
                                            entry.name, relative, ext, data.st_size, data.st_mtime):
                                        attrs = getattr(data, "st_file_attributes", 0)
                                        system = bool(attrs & 4)
                                        batch.append((did, entry.name, entry.name.lower(), ext, EXT_CAT.get(ext, "Other"),
                                                      data.st_size, data.st_mtime, data.st_atime, system))
                                        if self.enricher:
                                            self.enricher.offer(entry_path, batch[-1])
                                        identities.append((did, entry.name, file_identity(entry, data, info)))
                                        size += data.st_size
                                        count += 1
                                        if len(batch) == 512:
                                            db.executemany(insert_batch, batch)
                                            db.executemany("INSERT INTO inventory_keys VALUES(?,?,?)", identities)
                                            identities.clear()
                                            batch.clear()
                            except OSError:
                                skipped += 1
                except OSError:
                    skipped += 1
                if batch:
                    db.executemany(insert_batch, batch)
                    db.executemany("INSERT INTO inventory_keys VALUES(?,?,?)", identities)
                if not fresh_build:
                    db.execute("""INSERT INTO files SELECT * FROM seen_files WHERE 1
                                  ON CONFLICT(dir,name) DO UPDATE SET size=excluded.size, mtime=excluded.mtime,
                                  atime=excluded.atime, system=excluded.system
                                  WHERE files.size<>excluded.size OR files.mtime<>excluded.mtime OR
                                        files.atime<>excluded.atime OR files.system<>excluded.system""")
                    db.execute("DELETE FROM files WHERE dir=? AND name NOT IN (SELECT name FROM seen_files)", (did,))
                db.execute("UPDATE dirs SET own_size=?,own_count=?,empty=?,skipped=?,links=? WHERE id=?",
                           (size, count, not (observed or skipped or links), skipped, links, did))
                self.files += count
                self.dirs += 1
                self.skipped += skipped
                self.links += links
            return journal

    def _rollup(self, db):
        deepest = db.execute("SELECT COALESCE(MAX(depth),0) FROM dirs").fetchone()[0]
        for depth in range(deepest, -1, -1):
            self.checkpoint()
            db.execute("""UPDATE dirs AS d SET (size, file_count) = (
                              SELECT d.own_size + COALESCE(SUM(c.size),0),
                                     d.own_count + COALESCE(SUM(c.file_count),0)
                              FROM dirs c WHERE c.parent=d.id
                          ) WHERE d.depth=? AND d.id IN (SELECT id FROM rollup_scope)""", (depth,))
