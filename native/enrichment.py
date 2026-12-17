"""Scan-time enrichment. Files are read locally. Only the review database is written."""
from collections import Counter
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import threading
import time

import av_enrichment
import book_enrichment
import media_library as lib
import media_models
import music_catalog
import music_art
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
    if fields.get("cover_source") == music_art.GENERATED:
        cover = None
    values = dict(fields, tags=tags, cover=cover)
    return [name for name in REQUIRED[route].split() if not values.get(name) and
            not (name == "file_count" and values.get(name) == 0)]


def explain(selection, cancel, progress):
    """Aggregate matching records, without opening originals or loading artwork."""
    counts, gaps, notes = Counter(), Counter(), Counter()
    with lib.library(selection.index) as db:
        for i, row in enumerate(selection.rows(db, cancel), 1):
            if i % 500 == 0:
                progress(f"Checking saved metadata · {i:,} matches")
            saved = db.execute("""SELECT route,state,tags,fields,cover IS NOT NULL FROM enriched
                                WHERE path=? AND size=? AND modified=?""",
                               (lib.normalized(row.path), row.size, row.modified)).fetchone()
            if not saved:
                counts["Pending" if row.extension in ROUTES and not row.system else "Unsupported"] += 1
                continue
            route, state, tags, raw, cover = saved
            counts[state] += 1
            if state == "Full":
                continue
            fields = json.loads(raw)
            gaps.update(missing(route, fields, tags, cover))
            if fields.get("note"):
                notes[fields["note"]] += 1
            if fields.get("catalog_note"):
                notes[fields["catalog_note"]] += 1
    summary = (f"{sum(counts.values()):,} matches · Full {counts['Full']:,} · Partial {counts['Partial']:,} · "
               f"Unavailable {counts['Unavailable']:,} · Pending {counts['Pending']:,}")
    if counts["Unsupported"]:
        summary += f" · Unsupported {counts['Unsupported']:,}"
    lines = ["Missing fields across partial and unavailable files",
             "\n".join(f"{name.capitalize()} · {n:,}" for name, n in gaps.most_common()) or "No gaps recorded.",
             "Reader messages", "\n".join(f"{n:,} × {reason}" for reason, n in notes.most_common()) or
             "No reader errors recorded. Some files have no embedded descriptive tags.",
             "Filter by Partial or Unavailable and select a file to see its details. "
             "Enrichment can only fill fields it finds. Retrying the same unchanged files can leave counts unchanged.",
             "AI review gives separate opinions and tag suggestions. It does not fill missing source metadata."]
    if selection.route in ("Music", "Audio"):
        lines.append("Music needs " + ", ".join(REQUIRED["Music"].split()) + ". "
                     "For missing artwork, include cover.jpg or folder.png in the album scan. "
                     "Select public songs and use Look up songs to check catalog previews. "
                     "Recordings and sound effects may have no track or album information.")
    return summary, lines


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


def read(row, route, deep, protected, cancel=None):
    """Bound reader memory and check indexed identity before and after the read."""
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
            if (deep and ext == "mp3" and fields.get("codec") == "MP3"
                    and not fields.get("duration") and len(raw) < row.size):
                seconds = av_enrichment.measure_mp3(stream, raw, row.size, cancel)
                if seconds:
                    fields.update(duration=seconds, duration_source="Measured from complete MP3 frames")
                else:
                    fields.setdefault("note", "Could not verify a complete MP3 frame sequence. Duration unknown.")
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
    generated = fields.get("description_source") in ("Summary of embedded fields",
                                                    "Summary of indexed and catalog fields")
    if (generated or not fields.get("description")) and fields.get("artist") and fields.get("title"):
        parts = [f"{fields['title']} by {fields['artist']}"]
        if fields.get("album"):
            parts.append(fields["album"])
        if fields.get("track"):
            parts.append("Track " + str(fields["track"]))
        parts.extend(str(fields[k]) for k in ("date", "genre") if fields.get(k))
        source = "indexed and catalog" if fields.get("catalog_source") else "embedded"
        fields.update(description=" · ".join(parts), description_source=f"Summary of {source} fields")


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
    audio = "AND f.cat='Audio'" if all(ROUTES[e] == "Music" for e in extensions) else ""
    sql = f"""SELECT d.path,f.name,f.dir,f.ext,f.cat,f.size,f.mtime,f.atime,f.system
              FROM {selection} JOIN dirs d ON d.id=f.dir WHERE f.system=0 {audio} AND f.ext IN ({marks})"""
    for folder, name, *rest in source.execute(sql, tuple(extensions)):
        if folder and not lib.excluded(folder):
            yield FileRow(os.path.join(folder, name), name, folder, *rest)


class Enricher(threading.Thread):
    """Warm up on incoming scan records. Commit only after successful inventory commit."""
    def __init__(self, index, scanner=None, *, music_only=False, selection=None, queries=None, repeat_art=False):
        super().__init__(daemon=True)
        self.index = str(Path(index).absolute())
        self.scanner = scanner
        self.music_only = music_only
        self.selection = selection
        self.queries = dict(queries or {})
        self.repeat_art = repeat_art
        self.folder_art = {}
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.preview = queue.Queue(maxsize=128)
        self.allow_preview = scanner is not None
        self.protected = index_artifacts(index)
        self.scope = "Selection" if selection is not None else "Music" if music_only else "Index"
        self.started = time.monotonic()
        self.status = "Reading metadata"
        self.coverage = Counter()
        self.baseline = None
        self.pass_progress = (0, 0)
        self.total = 0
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
            self.status = f"Metadata stopped · {self.saved:,} updates saved. Run enrichment again to resume."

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
            # Freeze eligible membership and count the actual starting states once.
            # Subsequent passes scan this small work list instead of the whole index.
            self.status = f"{self.scope} · Counting eligible files…"
            source.execute("""CREATE TEMP TABLE jobs(
                bucket INTEGER,dir INTEGER,name TEXT,PRIMARY KEY(bucket,dir,name)) WITHOUT ROWID""")
            groups = (("Music",), ("Books",), ("Pictures", "Video", "Documents", "Archives"))
            formats = [e for e, route in ROUTES.items() if not self.music_only or route == "Music"]
            sizes = Counter()
            for row in rows(source, formats, self.selection is not None):
                if self.stop.is_set():
                    return
                route = ROUTES[row.extension]
                bucket = 0 if route == "Music" else 1 if route == "Books" else 2
                source.execute("INSERT INTO jobs VALUES(?,?,?)", (bucket, row.directory, row.name))
                old = db.execute("SELECT state FROM enriched WHERE path=? AND size=? AND modified=? AND version=?",
                                 (lib.normalized(row.path), row.size, row.modified, VERSION)).fetchone()
                self.coverage[old[0] if old else "Pending"] += 1
                sizes[bucket] += 1
                self.total += 1
                if not self.total % 250:
                    self.status = f"{self.scope} · Counting eligible files… {self.total:,}"
            self.baseline = self.coverage.copy()
            for bucket, group in enumerate(groups):
                if not sizes[bucket]:
                    continue
                for lap in range(1, 4 if group == ("Music",) else 3):
                    self.group = group[0] if len(group) == 1 else "Other media"
                    self.lap = lap
                    self.pass_progress = (0, sizes[bucket])
                    self.status = self.summary()
                    pending = []
                    jobs = source.execute("""SELECT d.path,f.name,f.dir,f.ext,f.cat,f.size,f.mtime,f.atime,f.system
                        FROM jobs j CROSS JOIN files f ON f.dir=j.dir AND f.name=j.name
                        JOIN dirs d ON d.id=f.dir WHERE j.bucket=?""", (bucket,))
                    last = time.monotonic()
                    for i, (folder, name, *rest) in enumerate(jobs, 1):
                        if self.stop.is_set():
                            return
                        row = FileRow(os.path.join(folder, name), name, folder, *rest)
                        entry = self.process(row, db, source, warm)
                        if entry:
                            pending.append(entry)
                        self.pass_progress = (i, sizes[bucket])
                        if len(pending) >= 32 or time.monotonic() - last > .25:
                            self.flush(db, pending)
                            self.status = self.summary()
                            last = time.monotonic()
                    self.flush(db, pending)
            self.pass_progress = (self.total, self.total)
            self.status = self.summary(done=True)

    def summary(self, done=False):
        phase = ["", "1 · Embedded fields", "2 · Details and covers", "3 · Album art"][self.lap]
        if self.lap == 3 and self.queries:
            phase = "3 · Checking public catalogs and local audio"
        current, total = self.pass_progress
        if done:
            if not self.total:
                return f"{self.scope} · No supported media in this selection."
            step = f"{self.scope} finished · {self.total:,} files"
        else:
            step = f"{self.group} · Pass {phase} · {current:,}/{total:,}"
        return step + " · " + self.counts()

    def counts(self):
        stats = self.coverage
        before = self.baseline
        change = f" (was {before['Partial']:,})" if before is not None else ""
        return (f"Full {stats['Full']:,} · Partial {stats['Partial']:,}{change} · "
                f"Unavailable {stats['Unavailable']:,} · Pending {stats['Pending']:,}")

    def flush(self, db, pending):
        if not pending or self.stop.is_set():
            return
        with db:
            db.executemany("INSERT OR REPLACE INTO enriched VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (entry for _, entry in pending))
        for old, entry in pending:
            self.coverage[old] -= 1
            self.coverage[entry[6]] += 1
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
            fields = read(row, route, True, self.protected, self.stop)
            if previous:
                old = lib.enrichment(db, row)
                # A transient reader failure must not discard previously recovered fields.
                existing = dict(old["fields"])
                existing.pop("note", None)
                if old["cover"]:
                    existing["cover"] = old["cover"]
                    if existing.get("cover_source") == music_art.MANUAL:
                        fields.pop("cover", None)
                        fields.pop("cover_source", None)
                if existing.get("embedded_artist") and all(
                        fields.get(k) == existing.get("embedded_" + k) for k in ("artist", "title")):
                    # Preserve verified corrections across local passes on the same indexed file.
                    for k in ("artist", "title"):
                        fields.pop(k)
                if fields.get("description"):
                    existing.pop("description_source", None)
                fields = {**existing, **fields}
        else:
            if not previous or previous[0] == "Unavailable":
                return
            old = lib.enrichment(db, row)
            fields = old["fields"]
            query = self.queries.get(row)
            repeat = self.repeat_art
            generated = fields.get("cover_source") == music_art.GENERATED
            if not query and (not old["cover"] or generated):
                query = music_art.due(db, row)
                repeat = bool(query)
            if old["cover"] and not generated:
                if not query:
                    return
                fields["cover"] = old["cover"]
            elif not self.album_cover(source, row, fields) and not query:
                return
            if query and missing(route, fields, old["tags"], fields.get("cover")):
                self.status = f"Checking approved music lookup · {self.pass_progress[0]+1}/{self.pass_progress[1]}"
                music_catalog.lookup(row, fields, query, self.protected, self.stop)
                if self.stop.is_set():
                    return
                music_art.fallback(fields)
            if query or generated:
                with db:
                    music_art.schedule(db, row, query, repeat, fields)
            self.partial -= 1
        entry = record(row, route, self.lap, fields)
        if entry[6] == "Full":
            self.full += 1
        elif self.lap >= 2:
            if entry[6] == "Unavailable":
                self.unavailable += 1
            else:
                self.partial += 1
        return (previous[0] if previous else "Pending"), entry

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
