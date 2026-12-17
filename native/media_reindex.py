"""Reconcile verified, completed file moves without rescanning a volume.

Only the changed paths are observed. 'ready' covers those changes, never an
entire scan. The original scan time, filter configuration and gaps survive.
"""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat

from file_operations import _absolute
from scan_core import (EXT_CAT, Scanner, ScanFilter, contains, file_identity,
                       index_artifacts, is_current, skip_link)
from windows_disk import io_path


class _Gap(Exception):
    pass


def _path(value):
    if re.search(r"(?i)(?:^|[\\/])h:", os.fspath(value)):
        raise _Gap("excluded_volume")
    return _absolute(value)


def _directory(folder):
    info = os.lstat(io_path(folder))
    if skip_link(info) or not stat.S_ISDIR(info.st_mode):
        raise _Gap("unsafe_directory")
    return info


def _check_parents(path):
    for folder in reversed(Path(path).parents):
        _directory(folder)


def _gone(source):
    try:
        os.lstat(io_path(source))
    except FileNotFoundError:
        return
    raise _Gap("source_still_present")


class _Refresh:
    def __init__(self, db, path):
        self.db = db
        self.path = path
        if not is_current(db):
            raise _Gap("unsupported_index")
        (raw, self.skipped), = db.execute("SELECT config,skipped FROM scan_info")
        config = json.loads(raw)
        self.roots = [_path(root) for root in config["roots"]]
        self.filters = ScanFilter(**config["filters"])
        self.protected = {os.path.normcase(p) for p in index_artifacts(path)}
        self.tables = {t for t, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        self.keys = "inventory_keys" in self.tables
        self.generation = None
        if "inventory_receipt" in self.tables:
            (self.generation, stamp), = db.execute("SELECT generation,scanned FROM inventory_receipt")
            (scanned,), = db.execute("SELECT scanned FROM meta")
            if not self.keys or not self.generation or not scanned or stamp != scanned:
                raise _Gap("stale_inventory_receipt")
        self.volumes = set()
        self.touched = {}
        self.created = {}
        self.counts = dict(removed=0, indexed=0, excluded=0, outside=0, replayed=0)

    def folder(self, root, path, *, create):
        """Walk only the enrolled path, stopping before an excluded directory."""
        _check_parents(root)
        _directory(root)
        row = self.db.execute("SELECT id,depth FROM dirs WHERE path=?", (root,)).fetchone()
        if not row:
            raise _Gap("root_not_indexed")
        did, depth = row
        current = root
        self.volumes.add(root)
        for part in Path(os.path.relpath(path, root)).parts:
            if did in self.created:
                self.created[did].add(part)
            child = os.path.join(current, part)
            if self.filters.excludes_directory(part, os.path.relpath(child, root)):
                self.touched[did] = current
                return None
            info = _directory(child)
            depth += 1
            found = self.db.execute("SELECT id FROM dirs WHERE path=? AND parent=?", (child, did)).fetchone()
            if not found and os.name == "nt":
                found = self.db.execute("SELECT id,path FROM dirs WHERE parent=? AND name=? COLLATE NOCASE",
                                        (did, part)).fetchone()
                if found:
                    child = found[1]
            if found:
                did = found[0]
            elif create:
                self.touched[did] = current
                did = self.db.execute("""INSERT INTO dirs(parent,name,path,mtime,depth,seen)
                                        VALUES(?,?,?,?,?,?)""",
                                      (did, part, child, info.st_mtime, depth, self.generation or 0)).lastrowid
                self.created[did] = set()
            else:
                raise _Gap("source_not_indexed")
            current = child
        self.touched[did] = current
        return did

    def destination(self, old, target, replay, retain=False):
        root = next((r for r in self.roots if contains(r, target)), None)
        if root is None:
            return "outside"
        if os.path.normcase(root) == os.path.normcase(target):
            raise _Gap("invalid_destination")
        name = os.path.basename(target)
        ext = os.path.splitext(name)[1][1:].lower()
        relative = os.path.relpath(target, root)
        did = self.folder(root, os.path.dirname(target), create=not replay)
        if did is None:
            return "excluded"
        if did in self.created:
            self.created[did].add(name)
        prior = self.db.execute("SELECT size,mtime FROM files WHERE dir=? AND name=?", (did, name)).fetchone()
        if prior and retain:
            replay = True
        if prior and not replay:
            raise _Gap("destination_conflict")
        if (os.path.normcase(target) in self.protected or
                not self.filters.matches(name, relative, ext, old.size, old.modified)):
            if prior:
                raise _Gap("destination_conflict")
            return "excluded"
        info = os.lstat(io_path(target))
        # The move executor preserves last-write time, including on verified
        # cross-volume copies. Raw MFT timestamps can round by two microseconds.
        if (skip_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size != old.size
                or not math.isclose(info.st_mtime, old.modified, rel_tol=0, abs_tol=0.000002)):
            raise _Gap("destination_changed")
        if not self.filters.matches(name, relative, ext, info.st_size, info.st_mtime):
            if prior:
                raise _Gap("destination_conflict")
            return "excluded"
        if replay:
            if (not prior or prior[0] != info.st_size or
                    not math.isclose(prior[1], info.st_mtime, rel_tol=0, abs_tol=0.000002)):
                raise _Gap("destination_not_indexed")
            return "replayed"
        # Retain the verified timestamp's original precision for review keys.
        self.db.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)",
                        (did, name, name.lower(), ext, EXT_CAT.get(ext, "Other"), info.st_size,
                         old.modified, info.st_atime, bool(getattr(info, "st_file_attributes", 0) & 4)))
        if self.keys:
            # Same-volume moves rename the original handle. Preserve its key,
            # including keys minted by a different scanner backend.
            key = self.db.execute("SELECT identity FROM inventory_keys WHERE dir=? AND name=?",
                                  (old.directory, old.name)).fetchone()
            if not retain and key and key[0] and info.st_dev and info.st_dev == _directory(old.folder).st_dev:
                identity = key[0]
            else:
                if not info.st_ino:
                    raise _Gap("identity_unavailable")
                identity = file_identity(None, info, _directory(os.path.dirname(target)))
            self.db.execute("INSERT INTO inventory_keys VALUES(?,?,?)", (did, name, identity))
        return "indexed"

    def move(self, old, target, modified=None, retain=False):
        source = _path(old.path)
        root = next((r for r in self.roots if contains(r, source)), None)
        if (not root or os.path.split(source) != (old.folder, old.name)
                or os.path.normcase(source) in self.protected):
            raise _Gap("invalid_source")
        did = self.folder(root, old.folder, create=False)
        if did is None:
            raise _Gap("source_directory_changed")
        prior = self.db.execute("SELECT size,mtime FROM files WHERE dir=? AND name=?",
                                (did, old.name)).fetchone()
        # An intervening rescan may have renumbered all directories. Accept
        # that only on replay, after confirming the final indexed state.
        if prior and (did != old.directory or prior != (old.size, old.modified)):
            raise _Gap("source_row_changed")
        if not retain:
            _gone(source)
        elif not prior:
            raise _Gap("source_not_indexed")
        # Removable storage can round timestamps. Preserve the original key
        # for source validation and use the verified destination time for replay.
        final = old if modified is None else old._replace(modified=modified)
        result = self.destination(final, _path(target), replay=not prior, retain=retain)
        if retain:
            self.counts[result] += 1
            return
        if not prior:
            self.counts["replayed"] += 1
            return
        self.db.execute("DELETE FROM files WHERE dir=? AND name=?", (did, old.name))
        if self.keys:
            self.db.execute("DELETE FROM inventory_keys WHERE dir=? AND name=?", (did, old.name))
        self.counts["removed"] += 1
        self.counts[result] += 1

    def finish(self):
        if self.counts["removed"] or self.counts["indexed"]:
            self.db.execute("CREATE TEMP TABLE rollup_scope(id INTEGER PRIMARY KEY)")
            for did, folder in self.touched.items():
                info = _directory(folder)
                with os.scandir(io_path(folder)) as entries:
                    if did in self.created:
                        # A newly seen folder may predate this move. Never infer
                        # the rest of its inventory from the supplied filenames.
                        expected = self.created[did].copy()
                        for entry in entries:
                            if entry.name not in expected:
                                raise _Gap("destination_coverage_unknown")
                            expected.remove(entry.name)
                        if expected:
                            raise _Gap("destination_changed")
                        empty = False
                    else:
                        empty = next(entries, None) is None
                self.db.execute("""UPDATE dirs SET mtime=?, empty=?, (own_size,own_count)=
                                   (SELECT coalesce(sum(size),0),count(*) FROM files WHERE dir=?)
                                   WHERE id=?""", (info.st_mtime, empty, did, did))
                self.db.execute("""WITH RECURSIVE ancestors(id) AS (
                    SELECT ? UNION SELECT parent FROM dirs JOIN ancestors USING(id) WHERE parent>0
                ) INSERT OR IGNORE INTO rollup_scope SELECT id FROM ancestors""", (did,))
            Scanner(self.roots, db_path=self.path)._rollup(self.db)
            if "ntfs_checkpoints" in self.tables:
                self.db.executemany("DELETE FROM ntfs_checkpoints WHERE volume=?", [(r,) for r in self.volumes])
            if self.generation is not None:
                self.db.execute("UPDATE inventory_receipt SET generation=generation+1,revision=randomblob(16)")
                self.generation += 1
        return dict(state="ready", gaps=[], generation=self.generation, skipped=self.skipped, **self.counts)


def reindex_moves(db_path, moves):
    """Apply (old row, final path[, final timestamp, retain source]) in one transaction."""
    try:
        path = _path(db_path)
        _check_parents(path)
        info = os.lstat(io_path(path))
        if skip_link(info) or not stat.S_ISREG(info.st_mode):
            raise _Gap("invalid_index")
        with closing(sqlite3.connect(Path(path).as_uri()+"?mode=rw", uri=True, timeout=5)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            refresh = _Refresh(db, path)
            for move in moves:
                refresh.move(*move)
            return refresh.finish()
    except _Gap as error:
        gap = str(error)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        gap = "index_or_path_unavailable"
    return dict(state="rescan_required", gaps=[gap], generation=None, skipped=None, removed=0,
                indexed=0, excluded=0, outside=0, replayed=0)
