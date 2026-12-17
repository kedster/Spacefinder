"""Local media review metadata, selection and durable migration receipts."""
from contextlib import closing, contextmanager
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sqlite3
import session_store
import time
import uuid

from extension_registry import classify_filename
from reports import FileRow, file_rows
from scan_core import CATEGORIES, index_artifacts, is_current


APP_ID = 0x53464D52
PAGE = 150
ROUTES = ("All types", "Music", "E-books", "Books & PDFs", *CATEGORIES, "Other")
DECISIONS = ("Unreviewed", "Keep", "Skip")


class ReviewError(ValueError):
    pass


def normalized(path):
    return os.path.normcase(os.path.normpath(os.fspath(path)))


def excluded(path):
    return str(path).replace("/", "\\").upper().removeprefix("\\\\?\\").startswith("H:")


def parse_tags(text):
    values = {}
    for value in text.split(","):
        value = value.strip()
        if value:
            if not value.isprintable() or len(value) > 80:
                raise ReviewError("Each tag needs 1–80 printable characters.")
            values.setdefault(value.casefold(), value)
    if len(values) > 32:
        raise ReviewError("Use up to 32 tags per file.")
    return ", ".join(values.values())


def library_path(index):
    return Path(str(index) + ".media.sqlite")


@contextmanager
def library(index):
    path = library_path(index).absolute()
    if not session_store.private(path) and (excluded(path) or path.is_symlink() or path.resolve() != path
            or (path.exists() and path.stat().st_nlink != 1)):
        raise ReviewError("The review store must be a regular, private database beside the index.")
    with closing(session_store.connect(path, timeout=3)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise ReviewError("The review store belongs to another application.")
            db.executescript(f"""
                BEGIN IMMEDIATE;
                CREATE TABLE review(path TEXT PRIMARY KEY, size INTEGER, modified REAL,
                    decision TEXT NOT NULL, tags TEXT NOT NULL, target TEXT, answers TEXT);
                CREATE TABLE journal(batch TEXT, source TEXT, destination TEXT, original TEXT,
                    phase TEXT, updated REAL, temporary TEXT, tags TEXT, PRIMARY KEY(batch,source));
                PRAGMA application_id={APP_ID};
                COMMIT;
            """)
        db.execute("""CREATE TABLE IF NOT EXISTS enriched(
            path TEXT PRIMARY KEY, size INTEGER, modified REAL, version INTEGER, route TEXT,
            lap INTEGER, state TEXT, tags TEXT, fields TEXT, cover BLOB)""")
        db.execute("""CREATE TABLE IF NOT EXISTS art_checks(
            path TEXT PRIMARY KEY, size INTEGER, modified REAL, query TEXT, due REAL)""")
        yield db


def enrichment(db, row):
    data = db.execute("""SELECT route,lap,state,tags,fields,cover FROM enriched
        WHERE path=? AND size=? AND modified=?""", (normalized(row.path), row.size, row.modified)).fetchone()
    if data:
        return dict(route=data[0], lap=data[1], state=data[2], tags=data[3],
                    fields=json.loads(data[4]), cover=data[5])


def details(db, row, *, automatic=True):
    data = db.execute("""SELECT decision,tags,target,answers FROM review
        WHERE path=? AND size=? AND modified=?""", (normalized(row.path), row.size, row.modified)).fetchone()
    state, labels, goal, answers = data or ("Unreviewed", "", "", "")
    if automatic:
        generated = db.execute("""SELECT tags FROM enriched WHERE path=? AND size=? AND modified=?""",
                               (normalized(row.path), row.size, row.modified)).fetchone()
        if generated and generated[0]:
            values = (labels + ", " + generated[0]).split(", ")
            merged = {}
            for value in values:
                if value:
                    merged.setdefault(value.casefold(), value)
            labels = ", ".join(merged.values())
    return state, labels, goal or "", json.loads(answers or "[]")


def save(db, row, *, decision=None, tags=None, target=None, answers=None):
    old, labels, goal, prior = details(db, row, automatic=False)
    if decision is not None and decision not in DECISIONS:
        raise ReviewError("Unknown decision.")
    db.execute("INSERT OR REPLACE INTO review VALUES(?,?,?,?,?,?,?)", (
        normalized(row.path), row.size, row.modified, decision or old,
        labels if tags is None else parse_tags(tags), target if target is not None else goal,
        json.dumps(prior if answers is None else answers, ensure_ascii=False)))


def stamp(db):
    if not is_current(db):
        raise ReviewError("Rescan this older index before reviewing files.")
    marker = db.execute("SELECT scanned FROM meta").fetchone()
    if not marker:
        raise ReviewError("Complete a scan before opening AI Review.")
    extra = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='inventory_receipt'").fetchone():
        extra = db.execute("SELECT generation,revision FROM inventory_receipt").fetchone()
    return marker[0], tuple(extra) if extra else None, db.execute("PRAGMA data_version").fetchone()[0]


@dataclass(frozen=True)
class Selection:
    index: str
    args: dict
    route: str = "All types"
    decision: str = "All decisions"
    tag: str = ""
    selected: tuple = ()
    completion: str = "Any depth"

    def rows(self, db, cancel):
        """Selection without the main window's 1,000-row rendering limit."""
        path = Path(self.index).absolute()
        protected = {normalized(p) for p in index_artifacts(path)}
        with closing(session_store.connect(path, mode="ro")) as source:
            source.execute("PRAGMA trusted_schema=OFF")
            source.execute("PRAGMA query_only=ON")
            source.set_progress_handler(cancel.is_set, 1000)
            source.execute("BEGIN")
            stamp(source)
            args = self.args.copy()
            category = "Audio" if self.route == "Music" else self.route
            if category in (*CATEGORIES, "Other"):
                if args.get("category", "All") not in ("All", category):
                    return
                args["category"] = category
            rows = self.selected or file_rows(source, **args)
            for row in rows:
                if cancel.is_set():
                    return
                if excluded(row.path) or normalized(row.path) in protected:
                    continue
                if self.route == "Music":
                    if row.category != "Audio":
                        continue
                elif self.route == "E-books":
                    if classify_filename(row.name).route != "ebook_candidate":
                        info = enrichment(db, row) if row.extension == "pdf" else None
                        if not info or info["fields"].get("kind") != "E-book":
                            continue
                elif self.route == "Books & PDFs":
                    if classify_filename(row.name).route not in {"ebook_candidate", "pdf_review", "shared_format_review"}:
                        continue
                elif self.route not in ("All types", row.category):
                    continue
                if self.completion in ("Measured MP3", "Music lookups"):
                    if self.completion == "Measured MP3" and row.extension != "mp3":
                        continue
                    marker = "duration_source" if self.completion == "Measured MP3" else "catalog_note"
                    measured = db.execute("SELECT fields FROM enriched WHERE path=? AND size=? AND modified=?",
                                          (normalized(row.path), row.size, row.modified)).fetchone()
                    if not measured or not json.loads(measured[0]).get(marker):
                        continue
                elif self.completion != "Any depth":
                    stage = db.execute("SELECT state FROM enriched WHERE path=? AND size=? AND modified=?",
                                       (normalized(row.path), row.size, row.modified)).fetchone()
                    if (stage[0] if stage else "Not processed") != self.completion:
                        continue
                if self.decision != "All decisions" or self.tag:
                    state, tags, _, _ = details(db, row)
                    if self.decision not in ("All decisions", state) or self.tag.casefold() not in tags.casefold():
                        continue
                yield row


def get_page(selection, offset, cancel):
    rows = []
    with library(selection.index) as db:
        for i, row in enumerate(selection.rows(db, cancel)):
            if i < offset:
                continue
            if len(rows) == PAGE:
                return rows, True
            rows.append((row, details(db, row)))
    return rows, False


def chosen(selection, db, cancel):
    if isinstance(selection, Selection):
        yield from selection.rows(db, cancel)
    else:
        for row in selection:
            if cancel.is_set():
                return
            yield row


def edit(index, selection, decision, tags, cancel, progress):
    count = 0
    with library(index) as db, db:
        for row in chosen(selection, db, cancel):
            save(db, row, decision=decision, tags=tags)
            count += 1
            if count % 500 == 0:
                progress(f"Updating {count:,} files…")
        if cancel.is_set():
            db.rollback()
            return "Canceled. No changes saved."
    return f"Updated {count:,} files in SpaceFinder."


@dataclass(frozen=True)
class ReviewProgress:
    saved: int
    total: int
    text: str


def analyze(index, selection, target, models, content, cancel, progress):
    from media_models import review_file
    count = failed = 0
    votes = {"match": 0, "no_match": 0, "uncertain": 0}
    # Freeze the selection before inference. Release the main index read transaction
    # instead of holding it open while local models work through a large search.
    with library(index) as db, closing(sqlite3.connect(":memory:" if session_store.private(index) else "")) as work:
        work.execute("CREATE TABLE batch(item TEXT)")
        for i, row in enumerate(chosen(selection, db, cancel), 1):
            work.execute("INSERT INTO batch VALUES (?)", (json.dumps(row),))
            if i % 1000 == 0:
                progress(ReviewProgress(0, 0, f"Counting selected files · {i:,}"))
        total = work.execute("SELECT count(*) FROM batch").fetchone()[0]

        def report(position, name):
            progress(ReviewProgress(count, total, f"File {count+1:,}/{total:,} · Model "
                                    f"{position}/{len(models)} · {name} · {count:,} saved"))

        for (raw,) in work.execute("SELECT item FROM batch ORDER BY rowid"):
            if cancel.is_set():
                break
            row = FileRow(*json.loads(raw))
            meta = enrichment(db, row)
            report(1, models[0])
            try:
                answers = review_file(row, target, models, include_content=content, cancel=cancel,
                                      excluded=index_artifacts(index), on_model=report,
                                      metadata=meta["fields"] if meta else None)
            except CancelledError:
                break
            if cancel.is_set():
                break
            with db:
                save(db, row, target=target, answers=answers)
            count += 1
            for answer in answers:
                if answer["evidence"] == "unavailable":
                    failed += 1
                else:
                    votes[answer["verdict"]] += 1
            progress(ReviewProgress(count, total, f"Saved {count:,}/{total:,} files"))
    state = "Stopped" if cancel.is_set() else "Finished"
    return (f"{state} · {count:,}/{total:,} files · Model answers · {votes['match']:,} match · "
            f"{votes['no_match']:,} no match · {votes['uncertain']:,} uncertain · {failed:,} unavailable")


def app_component(path):
    root = Path(__file__).absolute().parent
    if root.suffix.casefold() == ".pyz":
        if Path(path) == root:
            return True
        root = root.parent
        if root.name.casefold() == "dist":
            root = root.parent
        if not (root / "spacefinder.py").is_file():
            return False
    return root != root.parent and root in Path(path).parents


def duplicate_preview(index, rows, plan, cancel, progress):
    """Merge indexed candidates, prior migrations and direct destination collisions."""
    from collections import defaultdict
    from media_move import compare_digest
    from ntpath import splitdrive
    if not plan or cancel.is_set():
        return ()
    sizes, names, songs = defaultdict(dict), defaultdict(dict), defaultdict(dict)
    wanted_sizes = {r.size for r in rows}
    wanted_names = {r.name.casefold() for r in rows}
    selected = {normalized(r.path): r for r in rows}
    identities = {}
    protected = set(map(normalized, index_artifacts(index)))

    def add(path, size, modified, song=None):
        key = normalized(path)
        if excluded(path) or key in protected or app_component(path):
            return
        item = path, size, modified
        name = os.path.basename(key).casefold()
        if size in wanted_sizes:
            sizes[size][key] = item
        if name in wanted_names:
            names[name][key] = item
        if song:
            songs[song][key] = item

    progress("Finding same-size files, matching names and song credits…")
    with library(index) as db, closing(session_store.connect(index, mode="ro")) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.set_progress_handler(cancel.is_set, 10000)
        source.execute("CREATE TEMP TABLE wanted(size INTEGER, name TEXT)")
        source.executemany("INSERT INTO wanted VALUES(?,?)", ((r.size, r.name.lower()) for r in rows))
        for folder, name, size, modified in source.execute("""
            SELECT d.path,f.name,f.size,f.mtime FROM files f JOIN dirs d ON f.dir=d.id
            WHERE f.system=0 AND (f.size IN (SELECT size FROM wanted) OR f.lname IN (SELECT name FROM wanted))
            AND d.path NOT LIKE 'h:%'"""):
            if cancel.is_set():
                return ()
            add(os.path.join(folder, name), size, modified)
        # Also include previous destinations outside the current scan roots.
        for dest, raw in db.execute("SELECT destination,original FROM journal WHERE phase IN ('indexed','moved','copied','duplicated','copy indexed')"):
            if cancel.is_set():
                return ()
            original = json.loads(raw)
            add(dest, original[5], original[10] if len(original) > 10 else original[6])
        if any(r.category == "Audio" for r in rows):
            for path, size, modified, raw in db.execute(
                    "SELECT path,size,modified,fields FROM enriched WHERE route='Music' AND path NOT LIKE 'h:%'"):
                if cancel.is_set():
                    return ()
                fields = json.loads(raw)
                credit = tuple(" ".join(fields.get(k, "").casefold().split()) for k in ("artist", "title"))
                if all(credit):
                    if path in selected and (size, modified) == (selected[path].size, selected[path].modified):
                        identities[path] = credit
                    add(path, size, modified, credit)

    digests = {}
    def digest(path, size, modified):
        k = normalized(path), size, modified
        if k not in digests:
            digests[k] = compare_digest(path, size, modified, cancel)
        return digests[k]

    checked = []
    for i, item in enumerate(plan, 1):
        if cancel.is_set():
            return ()
        if item.reason:
            checked.append(item)
            continue
        progress(f"Comparing possible copies · {i:,}/{len(plan):,}")
        key = normalized(item.source)
        row = selected[key]
        same_name = names[row.name.casefold()]
        same_song = songs.get(identities.get(key), {})
        candidates = {**sizes[item.size], **same_name, **same_song}
        for path in item.occupied:
            candidates.setdefault(normalized(path), (path, item.size, None))
        warnings = list(item.warnings)
        for other, (path, size, modified) in candidates.items():
            if cancel.is_set():
                return ()
            if other == key:
                continue
            label = ""
            if item.size == size:
                a, b = digest(item.source, row.size, row.modified), digest(path, size, modified)
                if a is None or b is None:
                    label = "Possible copy · could not verify"
                elif a == b:
                    label = "Exact copy · SHA-256"
            if not label:
                if other in same_song:
                    label = "Same artist and title · possible different edition"
                elif other in same_name or path in item.occupied:
                    label = "Same name · different content"
                else:
                    continue
            location = ("destination folder" if normalized(os.path.dirname(path)) == normalized(os.path.dirname(item.destination))
                        else "destination drive" if splitdrive(other)[0] == splitdrive(normalized(item.destination))[0]
                        else "other location")
            warnings.append(f"{label} · {location} · {path}")
        checked.append(replace(item, warnings=tuple(warnings)))
    return tuple(checked)


def prepare(index, selection, folder, cancel, progress, *, retain=False):
    from media_move import plan_moves
    rows = []
    ignored = 0
    with library(index) as db:
        for row in chosen(selection, db, cancel):
            if details(db, row)[0] == "Keep":
                rows.append(row)
            else:
                ignored += 1
            if (len(rows)+ignored) % 500 == 0:
                progress(f"Checking decisions · {len(rows):,} marked Keep…")
    if cancel.is_set():
        return (), (), 0
    if not rows:
        raise ReviewError("Mark the files you want to move Keep, then select them.")
    plan = plan_moves(rows, folder, cancel=cancel, keep_both=True, retain=retain)
    plan = tuple(replace(item, reason="SpaceFinder application folder.")
                       if app_component(item.source) or app_component(item.destination) else item
                       for item in plan)
    return rows, duplicate_preview(index, rows, plan, cancel, progress), ignored


def pending(db):
    return db.execute("""SELECT batch,source,destination,original,phase FROM journal
                         WHERE phase IN ('planned','copied','moved','duplicated') ORDER BY updated""").fetchall()


def history(index, offset):
    with library(index) as db:
        return db.execute("""SELECT phase,source,destination,tags,temporary FROM journal
                             ORDER BY updated DESC LIMIT ? OFFSET ?""", (PAGE+1, offset)).fetchall()


def repair(index):
    """Only replay confirmed moves. Never infer or retry a filesystem action."""
    if session_store.private(index):
        return None
    from media_reindex import reindex_moves
    with library(index) as db:
        rows = pending(db)
        moved = []
        for _, _, new, raw, phase in rows:
            if phase in ("moved", "duplicated"):
                values = json.loads(raw)
                n = len(FileRow._fields)
                moved.append((FileRow(*values[:n]), new, values[n] if len(values)>n else None, phase=="duplicated"))
        if not moved:
            return None
        result = reindex_moves(index, moved)
        if result["state"] == "ready":
            with db:
                db.executemany("UPDATE journal SET phase='indexed' WHERE batch=? AND source=? AND phase='moved'",
                               [(batch, src) for batch, src, _, _, phase in rows if phase == "moved"])
                db.executemany("UPDATE journal SET phase='copy indexed' WHERE batch=? AND source=? AND phase='duplicated'",
                               [(batch, src) for batch, src, _, _, phase in rows if phase == "duplicated"])
        return result


def migrate(index, rows, plan, cancel, progress):
    from media_move import execute_moves
    by_path = {normalized(r.path): r for r in rows}
    batch = uuid.uuid4().hex
    total = sum(not item.reason for item in plan)
    done = 0
    with library(index) as db:
        def record(item, phase):
            nonlocal done
            row = by_path[normalized(item.source)]
            state, tags, goal, answers = details(db, row)
            if phase == "planned" and (state != "Keep" or row.system or app_component(row.path)
                                       or app_component(item.destination)):
                raise ReviewError("Decision changed. Preview again.")
            with db:
                original = list(row)
                if item.modified is not None:
                    original.append(item.modified)
                db.execute("INSERT OR REPLACE INTO journal VALUES(?,?,?,?,?,?,?,?)",
                           (batch, row.path, str(item.destination), json.dumps(original), phase,
                            time.time(), item.temporary, tags))
                if phase in ("moved", "duplicated"):
                    dest = Path(item.destination)
                    replacement = row._replace(path=str(dest), folder=str(dest.parent), name=dest.name)
                    if item.modified is not None:
                        replacement = replacement._replace(modified=item.modified)
                    manual = details(db, row, automatic=False)[1]
                    save(db, replacement, decision=state, tags=manual, target=goal, answers=answers)
                    db.execute("DELETE FROM enriched WHERE path=?", (normalized(dest),))
                    db.execute("DELETE FROM art_checks WHERE path=?", (normalized(dest),))
                    params = normalized(dest), replacement.modified, normalized(row.path), row.size, row.modified
                    if item.retain:
                        db.execute("""INSERT INTO enriched SELECT ?,size,?,version,route,lap,state,tags,fields,cover
                                      FROM enriched WHERE path=? AND size=? AND modified=?""", params)
                    else:
                        db.execute("UPDATE art_checks SET path=?,modified=? WHERE path=? AND size=? AND modified=?", params)
                        db.execute("UPDATE enriched SET path=?,modified=? WHERE path=? AND size=? AND modified=?", params)
                        db.execute("DELETE FROM review WHERE path=?", (normalized(row.path),))
            if phase in ("moved", "duplicated"):
                done += 1
                progress(f"Verified {done:,} of {total:,} · Stop finishes the current file.")

        results = execute_moves(plan, record=record, cancel=cancel)
        with db:
            for result in results:
                if result.status in ("skipped", "failed"):
                    db.execute("UPDATE journal SET phase=? WHERE batch=? AND source=? AND phase='planned'",
                               (result.status, batch, str(result.item.source)))
    if session_store.private(index):
        progress("Updating this private window only…")
        try:
            return results, session_store.apply_transfers(index, results, by_path)
        except sqlite3.Error:
            return results, dict(state="private_stale")
    progress("Updating the affected folders and index totals…")
    return results, repair(index)
