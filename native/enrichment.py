"""Scan-time enrichment. Files are read locally. Only the review database is written."""
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading

import av_enrichment
import book_enrichment
import media_library as lib
import media_models
import visual_enrichment as visual
from extension_registry import REGISTRY
from reports import FileRow
from scan_core import CATEGORIES, index_artifacts
from windows_disk import io_path

VERSION = 1
MIB = 1024 * 1024
BOOKS = {k for k, v in REGISTRY.items() if v.route != "other"}
ROUTES = {ext: name for name, exts in (
    ("Pictures", visual.IMAGE_EXTENSIONS | set(CATEGORIES["Pictures"].split())),
    ("Documents", visual.OFFICE_EXTENSIONS | visual.TEXT_EXTENSIONS | set(CATEGORIES["Documents"].split())),
    ("Archives", visual.ARCHIVE_EXTENSIONS | set(CATEGORIES["Archives"].split())),
    ("Books", BOOKS), ("Video", CATEGORIES["Videos"].split()), ("Music", CATEGORIES["Audio"].split())
) for ext in exts}
ROUTES.pop("ts", None)  # ambiguous TypeScript / MPEG transport streams
REQUIRED = {
    "Music": "title artist album track genre date duration cover description tags",
    "Books": "title author language identifier publisher date cover description tags",
    "Video": "title codec width height duration cover description tags",
    "Pictures": "format width height date cover description tags",
    "Documents": "title author description tags",
    "Archives": "format file_count description tags",
}


def missing(route, fields, tags, cover):
    values = dict(fields, tags=tags, cover=cover)
    return [name for name in REQUIRED[route].split() if not values.get(name) and
            not (name == "file_count" and values.get(name) == 0)]


def labels(fields):
    result = {}
    candidates = [*fields.get("tags", []), *(fields.get(k) for k in (
        "genre", "artist", "album_artist", "album", "title", "composer", "author", "language",
        "publisher", "identifier", "subject", "camera", "kind", "codec", "format"))]
    year = re.match(r"(?:D:)?(\d{4})", str(fields.get("date", "")))
    if year:
        candidates.append(year[1])
    for item in candidates:
        if not item:
            continue
        for value in str(item).split(","):
            value = " ".join(value.split())[:80].strip()
            if value and value.isprintable():
                result.setdefault(value.casefold(), value)
    return ", ".join(list(result.values())[:32])


def _movie_header(stream, size, raw):
    """For large MP4/M4A, seek over media bytes to the trailing metadata box."""
    offset = 0
    for _ in range(128):
        stream.seek(offset)
        header = stream.read(16)
        if len(header) < 8:
            break
        length = int.from_bytes(header[:4], "big")
        if length == 1:
            length = int.from_bytes(header[8:], "big")
        if length < 8 or offset + length > size:
            break
        if header[4:8] == b"moov":
            if offset + length > len(raw) and length < 8*MIB - 16:
                stream.seek(offset)
                return b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00" + stream.read(length)
            break
        offset += length
    return raw


def read(row, route, deep, protected):
    """Bound input and check indexed identity before and after the read."""
    ext = row.extension
    if row.system or lib.excluded(row.path):
        return {"note": "Excluded file."}
    if route in ("Music", "Video"):
        reader, limit = av_enrichment, (8*MIB if deep else MIB//2)
    elif route == "Books" or ext in visual.EXTENSIONS:
        reader = book_enrichment if route == "Books" else visual
        limit = 65536 if ext in visual.TEXT_EXTENSIONS else 32*MIB
        if row.size > limit and limit == 32*MIB:
            return {"note": "File exceeds the 32 MiB reader limit."}
    else:
        return {"note": "No local reader for this format."}
    try:
        initial = media_models._source(row, protected)
        with open(io_path(row.path), "rb") as stream:
            if not os.path.samestat(initial, os.fstat(stream.fileno())):
                raise ValueError
            raw = stream.read(min(limit, row.size))
            if deep and raw[4:8] == b"ftyp" and row.size > limit:
                raw = _movie_header(stream, row.size, raw)
            tail = b""
            if deep and ext == "mp3" and row.size >= 128:
                stream.seek(-128, 2)
                tail = stream.read(128)
        fields = reader.extract(row, raw, deep)
        if tail.startswith(b"TAG"):
            for key, start, end in (("title", 3, 33), ("artist", 33, 63), ("album", 63, 93), ("date", 93, 97)):
                value = tail[start:end].split(b"\0")[0].decode("latin1").strip()
                if value and value.isprintable():
                    fields.setdefault(key, value)
            if tail[125] == 0 and tail[126]:
                fields.setdefault("track", str(tail[126]))
        final = media_models._source(row, protected)
        if not os.path.samestat(initial, final) or initial.st_mtime_ns != final.st_mtime_ns:
            raise ValueError
        return fields
    except Exception:
        return {"note": "Changed, unavailable or protected file. Rescan to retry."}


def finish_music(fields):
    """Describe only observed facts and label the summary separately from embedded comments."""
    if not fields.get("description") and fields.get("artist") and fields.get("title"):
        parts = [f"{fields['title']} by {fields['artist']}"]
        if fields.get("album"):
            parts.append(fields["album"])
        if fields.get("track"):
            parts.append("Track " + str(fields["track"]))
        parts.extend(str(fields[k]) for k in ("date", "genre") if fields.get(k))
        fields.update(description=" · ".join(parts), description_source="Summary of embedded fields")


def record(row, route, lap, fields):
    fields = fields.copy()
    cover = fields.pop("cover", None)
    if route == "Music" and lap >= 2:
        finish_music(fields)
    tags = labels(fields)
    lacks = missing(route, fields, tags, cover)
    if not lacks:
        state = "Full"
    elif not fields.keys() - {"note"}:
        state = "Unavailable"
    else:
        state = "Partial"
    return (lib.normalized(row.path), row.size, row.modified, VERSION, route, lap, state, tags,
            json.dumps(fields, ensure_ascii=False), cover)


def rows(source, extensions, selected=False):
    marks = ",".join("?" for _ in extensions)
    selection = ("picked p CROSS JOIN files f ON f.dir=p.dir AND f.name=p.name"
                 if selected else "files f")
    sql = f"""SELECT d.path,f.name,f.dir,f.ext,f.cat,f.size,f.mtime,f.atime,f.system
              FROM {selection} JOIN dirs d ON d.id=f.dir WHERE f.system=0 AND f.ext IN ({marks})"""
    for folder, name, *rest in source.execute(sql, tuple(extensions)):
        if folder and not lib.excluded(folder):
            yield FileRow(os.path.join(folder, name), name, folder, *rest)


class Enricher(threading.Thread):
    """Warm up on incoming scan records. Commit only after successful inventory commit."""
    def __init__(self, index, scanner=None, *, music_only=False, selection=None):
        super().__init__(daemon=True)
        self.index = str(Path(index).absolute())
        self.scanner = scanner
        self.music_only = music_only
        self.selection = selection
        self.folder_art = {}
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.preview = queue.Queue(maxsize=128)
        self.allow_preview = scanner is not None
        self.protected = index_artifacts(index)
        self.status = "Reading metadata"
        self.error = False
        self.saved = self.full = self.partial = self.unavailable = self.cached = 0
        self.lap = 0
        if scanner is None:
            self.ready.set()

    def offer(self, path, data):
        if not self.allow_preview or data[3] not in ROUTES or data[-1] or lib.excluded(path):
            return
        try:
            self.preview.put_nowait(FileRow(path, data[1], os.path.dirname(path), data[0], *data[3:]))
        except queue.Full:
            self.allow_preview = False  # remaining items stream from the committed inventory

    def cancel(self):
        self.stop.set()
        self.ready.set()

    def run(self):
        try:
            self._work()
        except Exception:
            if not self.stop.is_set():
                self.error = True
                self.status = "Metadata interrupted. Check the local index and retry."
        if self.stop.is_set():
            self.status = "Metadata stopped. Resume with Enrich index."

    def _prefetch(self, db):
        warm = {}
        for _ in range(128):
            if self.ready.is_set():
                break
            try:
                row = self.preview.get(timeout=.08)
            except queue.Empty:
                continue
            if self.scanner.paused or self.scanner.cancel:
                continue
            if db and db.execute("""SELECT 1 FROM enriched
                    WHERE path=? AND size=? AND modified=? AND version=?""",
                    (lib.normalized(row.path), row.size, row.modified, VERSION)).fetchone():
                continue
            if row.size <= 8*MIB and row.extension in ROUTES:
                warm[row] = read(row, ROUTES[row.extension], False, self.protected)
                self.status = f"Reading embedded fields · {len(warm):,} sampled"
        self.allow_preview = False
        return warm

    def _work(self):
        exists = lib.library_path(self.index).is_file()
        with lib.library(self.index) if exists else nullcontext() as old:
            warm = self._prefetch(old)
        self.ready.wait()
        if self.stop.is_set():
            return
        uri = Path(self.index).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as source, lib.library(self.index) as db:
            source.execute("PRAGMA trusted_schema=OFF")
            source.set_progress_handler(self.stop.is_set, 1000)
            source.execute("BEGIN")
            lib.stamp(source)
            if self.selection is not None:
                # Freeze the membership before new tags can change the active filter.
                source.execute("CREATE TEMP TABLE picked(dir INTEGER,name TEXT,PRIMARY KEY(dir,name)) WITHOUT ROWID")
                source.executemany("INSERT OR IGNORE INTO picked VALUES (?,?)",
                                   ((r.directory, r.name) for r in lib.chosen(self.selection, db, self.stop)))
            # Finish music before larger image or document collections.
            for group in (("Music",), ("Books",), ("Pictures", "Video", "Documents", "Archives")):
                if self.music_only and group != ("Music",):
                    break
                formats = [ext for ext, route in ROUTES.items() if route in group]
                for lap in range(1, 4 if group == ("Music",) else 3):
                    self.group = group[0] if len(group) == 1 else "Other media"
                    self.lap = lap
                    self.status = self.summary()
                    pending = []
                    for row in rows(source, formats, self.selection is not None):
                        if self.stop.is_set():
                            return
                        entry = self.process(row, db, source, warm)
                        if entry:
                            pending.append(entry)
                        if len(pending) >= 32:
                            self.flush(db, pending)
                    self.flush(db, pending)
            self.status = self.summary(done=True)

    def summary(self, done=False):
        phase = ["", "1 · Embedded fields", "2 · Details and covers", "3 · Album art"][self.lap]
        step = "Metadata" if done else f"{self.group} · {phase}"
        return (f"{step}   {self.full:,} full · {self.partial:,} partial · "
                f"{self.unavailable:,} unavailable · {self.cached:,} already full")

    def flush(self, db, pending):
        if not pending or self.stop.is_set():
            return
        with db:
            db.executemany("INSERT OR REPLACE INTO enriched VALUES(?,?,?,?,?,?,?,?,?,?)", pending)
        self.saved += len(pending)
        pending.clear()
        self.status = self.summary()

    def process(self, row, db, source, warm):
        key = (lib.normalized(row.path), row.size, row.modified, VERSION)
        previous = db.execute("""SELECT state,lap,cover IS NOT NULL FROM enriched
                               WHERE path=? AND size=? AND modified=? AND version=?""", key).fetchone()
        route = ROUTES[row.extension]
        if previous and previous[0] == "Full":
            if self.lap == 1:
                self.cached += 1
            return
        if self.lap == 1:
            if previous:
                return
            fields = warm.pop(row, None)
            if fields is None:
                fields = read(row, route, False, self.protected)
        elif self.lap == 2:
            fields = read(row, route, True, self.protected)
            if previous:
                old = lib.enrichment(db, row)
                # A transient reader failure must not discard previously recovered fields.
                existing = dict(old["fields"])
                existing.pop("note", None)
                if old["cover"]:
                    existing["cover"] = old["cover"]
                fields = {**existing, **fields}
        else:
            if not previous or previous[2] or previous[0] == "Unavailable":
                return
            fields = lib.enrichment(db, row)["fields"]
            if not self.album_cover(source, row, fields):
                return
            self.partial -= 1
        entry = record(row, route, self.lap, fields)
        if entry[6] == "Full":
            self.full += 1
        elif self.lap >= 2:
            if entry[6] == "Unavailable":
                self.unavailable += 1
            else:
                self.partial += 1
        return entry

    def album_cover(self, source, track, fields):
        # Respect scan filters. Never list the folder or open unindexed companions.
        if track.directory not in self.folder_art:
            if len(self.folder_art) >= 64:
                self.folder_art.clear()
            self.folder_art[track.directory] = self._art(source, track)
        art = self.folder_art[track.directory]
        if art:
            fields.update(cover=art, cover_source="Indexed folder artwork")
            return True
        return False

    def _art(self, source, track):
        items = source.execute("""SELECT name,ext,cat,size,mtime,atime,system FROM files
             WHERE dir=? AND system=0 AND lname IN ('cover.jpg','cover.jpeg','cover.png',
             'folder.jpg','folder.jpeg','folder.png','front.jpg','front.jpeg','front.png')
             ORDER BY lname LIMIT 9""", (track.directory,))
        for item in items:
            picture = FileRow(os.path.join(track.folder, item[0]), item[0], track.folder,
                              track.directory, *item[1:])
            result = read(picture, "Pictures", True, self.protected)
            if result.get("cover"):
                return result["cover"]
