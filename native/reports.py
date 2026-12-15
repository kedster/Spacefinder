"""Queries, exports and historical comparisons for Spacefinder indices."""
import csv
import html
import json
import os
import re
import sqlite3
import time
from collections import namedtuple
from contextlib import closing, contextmanager
from datetime import datetime
from tempfile import NamedTemporaryFile
from xml.sax.saxutils import escape

from scan_core import glob, is_current
from windows_disk import WINDOWS, volume_stats

FileRow = namedtuple("FileRow", "path name folder directory extension category size modified accessed system")
Change = namedtuple("Change", "path status old_size new_size")
JUNK = {
    "Temporary": ("*.tmp", "*.temp", "*/temp/*", "*/tmp/*"),
    "Cache": ("*/cache/*", "*/caches/*", "*/code cache/*", "*/__pycache__/*", "*.pyc"),
    "Logs": ("*.log", "*/logs/*"),
    "Installers": ("*.msi", "*.msp", "*/downloads/*setup*.exe", "*/downloads/*installer*.exe"),
    "Recycle Bin": ("*/$recycle.bin/*", "*/.trash/*", "*/.trashes/*"),
}
REPORTS = ("Largest files", "Old files", "Largest folders", "Empty folders", "Zero-byte files",
           "Cleanup candidates", "Uninstall remnants", "System files", "Volumes")
FILE_REPORTS = {"Largest files", "Old files", "Zero-byte files", "Cleanup candidates", "System files"}


def has_index(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
                and db.execute("SELECT 1 FROM meta").fetchone())


def scan_details(db):
    if is_current(db):
        config, skipped, links, backends = db.execute("SELECT * FROM scan_info").fetchone()
        return json.loads(config), skipped, links, json.loads(backends)
    root = db.execute("SELECT root FROM meta").fetchone()[0]
    return {"roots": [root], "filters": {}, "backend": "crawl"}, 0, 0, {root: "legacy"}


def _junk(name, path):
    for kind, patterns in JUNK.items():
        if any(glob(name, path, pattern) for pattern in patterns):
            return kind
    return ""


def search_regex(query):
    if not query.lower().startswith("re:"):
        return None
    try:
        return re.compile(query[3:], re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid search expression: {exc}") from exc


def file_type_where(file_types):
    """SQL union of explicit file-type chips; ISO is distinct from Archives."""
    if not file_types:
        return "", []
    clauses, values = [], []
    categories = tuple(dict.fromkeys(name for name in file_types if name != "ISO"))
    if categories:
        clauses.append("(f.cat IN (" + ",".join("?" for _ in categories) + ") AND COALESCE(f.ext,'')<>'iso')")
        values.extend(categories)
    if "ISO" in file_types:
        clauses.append("f.ext='iso'")
    return "(" + " OR ".join(clauses) + ")", values


def file_rows(db, *, query="", category="All", extension=None, filters=None, scope=None, report=None,
              older_days=365, age_by="modified", limit=None, order="size",
              file_types=(), min_size=0, max_mtime=None):
    """Yield indexed files; text, full paths, globs and re: patterns are supported."""
    modern = is_current(db)
    ctes = []
    params = []
    if not modern:
        ctes.append("""paths(id,path) AS (
            SELECT id,name FROM dirs WHERE parent=0
            UNION ALL SELECT d.id, p.path || CASE WHEN substr(p.path,-1)=? THEN '' ELSE ? END || d.name
            FROM dirs d JOIN paths p ON d.parent=p.id)""")
        params += [os.sep, os.sep]
    if scope is not None:
        ctes.append("scope(id) AS (SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN scope s ON d.parent=s.id)")
        params.append(scope)
    prefix = "WITH RECURSIVE " + ", ".join(ctes) + " " if ctes else ""
    folder = "d.path"
    path = f"({folder} || CASE WHEN substr({folder},-1)=? THEN '' ELSE ? END || f.name)"
    access, system = ("f.atime", "f.system") if modern else ("NULL", "0")
    fields = f"{path} AS full_path, f.name, {folder}, f.dir, f.ext, f.cat, f.size, f.mtime, {access}, {system}"
    params += [os.sep, os.sep]
    table = "dirs" if modern else "paths"
    sql = f"{prefix}SELECT {fields} FROM files f JOIN {table} d ON d.id=f.dir"
    terms, where_args = [], []
    if scope is not None:
        terms.append("f.dir IN (SELECT id FROM scope)")
    if category != "All":
        terms.append("f.cat=?")
        where_args.append(category)
    if extension is not None:
        terms.append("f.ext=?")
        where_args.append(extension.lower().lstrip("."))
    type_sql, type_params = file_type_where(file_types)
    if type_sql:
        terms.append(type_sql)
        where_args.extend(type_params)
    if min_size:
        terms.append("f.size>=?")
        where_args.append(min_size)
    if max_mtime is not None:
        terms.append("f.mtime<=?")
        where_args.append(max_mtime)
    age_column = access if age_by == "accessed" else "f.mtime"
    if report == "Old files":
        terms.append(f"{age_column}<=?")
        where_args.append(time.time() - older_days * 86400)
    elif report == "Zero-byte files":
        terms.append("f.size=0")
    elif report == "System files":
        terms.append(f"{system}=1")
    predicate = None
    query = query.strip()
    expression = search_regex(query)
    if expression is not None:
        predicate = lambda name, full: bool(expression.search(name) or expression.search(full))
    elif any(c in query for c in "*?["):
        path_query = query.replace("\\", "/").casefold()
        predicate = lambda name, full: (path_query in full.replace("\\", "/").casefold()
                                        or glob(name, full, query))
    elif query:
        words = query.replace("\\", "/").casefold().split() if not os.path.isabs(query) else [
            query.replace("\\", "/").casefold()
        ]
        predicate = lambda name, full: all(word in full.replace("\\", "/").casefold() for word in words)
    if predicate or filters or report == "Cleanup candidates":
        def matches(name, full, ext, size, mtime):
            return ((predicate is None or predicate(name, full))
                    and (filters is None or filters.matches(name, full, ext, size, mtime))
                    and (report != "Cleanup candidates" or bool(_junk(name, full))))
        db.create_function("spacefinder_filter", 5, matches)
        terms.append(f"spacefinder_filter(f.name,{path},f.ext,f.size,f.mtime)")
        where_args += [os.sep, os.sep]
    if terms:
        sql += " WHERE " + " AND ".join(terms)
    sql += " ORDER BY " + {"size": "f.size DESC", "path": "full_path COLLATE BINARY",
                            "oldest": f"{age_column} ASC, f.size DESC"}[order]
    if limit is not None:
        sql += " LIMIT ?"
        where_args.append(limit)
    for row in db.execute(sql, params + where_args):
        yield FileRow(*row)


def display_date(value):
    if not value:
        return ""
    try:
        return datetime.fromtimestamp(value).isoformat(sep=" ", timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return ""


def folder_rows(db, report, limit=500):
    modern = is_current(db)
    if not modern:
        from features import DirPaths
        paths = DirPaths(db)
        if report != "Largest folders":
            return
        for did, size in db.execute("SELECT id,size FROM dirs ORDER BY size DESC LIMIT ?", (limit,)):
            yield paths.path(did), size, None, None
        return
    if report == "Empty folders":
        yield from db.execute("SELECT path,size,file_count,mtime FROM dirs WHERE empty=1 ORDER BY path LIMIT ?", (limit,))
    elif report == "Uninstall remnants":
        yield from uninstall_candidates(db, limit)
    else:
        yield from db.execute("""SELECT path,size,file_count,mtime FROM dirs WHERE path IS NOT NULL
                                 ORDER BY size DESC LIMIT ?""", (limit,))


def uninstall_candidates(db, limit):
    """Old application directories without a matching uninstall registration, for review."""
    if not WINDOWS:
        return
    import winreg
    registered = set()
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
                                    0, winreg.KEY_READ | view) as key:
                    for index in range(winreg.QueryInfoKey(key)[0]):
                        try:
                            with winreg.OpenKey(key, winreg.EnumKey(key, index)) as sub:
                                for field in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                    try:
                                        value = winreg.QueryValueEx(sub, field)[0]
                                    except OSError:
                                        continue
                                    if not isinstance(value, str):
                                        continue
                                    path = os.path.expandvars(value.strip())
                                    if path.startswith('"'):
                                        path = path.split('"', 2)[1]
                                    else:
                                        exepos = path.lower().find(".exe")
                                        if exepos >= 0:
                                            path = path[:exepos + 4]
                                    if os.path.isabs(path):
                                        registered.add(os.path.normcase(os.path.normpath(path)))
                        except OSError:
                            continue
            except OSError:
                continue
    parents = {os.path.normcase(os.path.normpath(os.environ[key])) for key in
               ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432") if os.environ.get(key)}
    ignored = {"common files", "windowsapps", "modifiablewindowsapps", "windows defender",
               "internet explorer", "windows nt", "windows media player", "windows photo viewer"}
    cutoff = time.time() - 180 * 86400
    found = 0
    for path, size, count, mtime in db.execute("""SELECT path,size,file_count,mtime FROM dirs
                                                  WHERE path IS NOT NULL AND mtime>0 AND mtime<? AND file_count>0
                                                  ORDER BY size DESC""", (cutoff,)):
        normalized = os.path.normcase(path)
        if os.path.dirname(normalized) not in parents or os.path.basename(normalized) in ignored:
            continue
        if not any(p == normalized or p.startswith(normalized + os.sep) for p in registered):
            yield path, size, count, mtime
            found += 1
            if found == limit:
                break


def volumes(db):
    config, _, _, _ = scan_details(db)
    targets = config["roots"]
    if is_current(db):
        from windows_disk import volume_root
        indexed = {}
        for path, size in db.execute("SELECT path,size FROM dirs WHERE path IS NOT NULL AND depth<=1"):
            if path in targets:
                root = volume_root(path)
                indexed[root] = indexed.get(root, 0) + size
    else:
        from windows_disk import volume_root
        indexed = {volume_root(targets[0]): db.execute("SELECT size FROM dirs WHERE parent=0").fetchone()[0]}
    for root, total, used, free, recycled, items in volume_stats(targets):
        yield root, total, used, free, indexed.get(root, 0), recycled, items


def _export_values(row):
    return (row.path, row.name, row.folder, row.extension, row.category, row.size,
            display_date(row.modified), display_date(row.accessed), int(row.system))


@contextmanager
def destination(path, **options):
    """Publish a complete report or snapshot with an atomic replacement."""
    absolute = os.path.abspath(path)
    with NamedTemporaryFile(dir=os.path.dirname(absolute), prefix=".spacefinder-", delete=False, **options) as stream:
        temporary = stream.name
        try:
            yield stream
            stream.close()
            os.replace(temporary, absolute)
        finally:
            if os.path.exists(temporary):
                stream.close()
                os.unlink(temporary)


def check_destination(db, path):
    output = os.path.normcase(os.path.realpath(path))
    for _, _, filename in db.execute("PRAGMA database_list"):
        if filename:
            source = os.path.normcase(os.path.realpath(filename))
            if output in {source + suffix for suffix in ("", "-wal", "-shm", "-journal")}:
                raise ValueError("Choose a destination separate from the active index.")


def export(db, path, **query):
    check_destination(db, path)
    fmt = os.path.splitext(os.fspath(path))[1].lower()
    if fmt not in (".csv", ".html", ".xml"):
        raise ValueError("Choose a CSV, HTML, or XML output path.")
    keys = ("path", "name", "folder", "extension", "category", "bytes", "modified", "accessed", "system")
    with destination(path, mode="w", encoding="utf-8-sig" if fmt == ".csv" else "utf-8", errors="replace",
                     newline="") as stream:
        rows = (_export_values(row) for row in file_rows(db, **query))
        if fmt == ".csv":
            writer = csv.writer(stream)
            writer.writerow(keys)
            for row in rows:
                writer.writerow("'" + cell if isinstance(cell, str) and cell.lstrip().startswith(("=", "+", "-", "@"))
                                else cell for cell in row)
        elif fmt == ".html":
            stream.write('<!doctype html><meta charset="utf-8"><title>Spacefinder scan</title>'
                         '<style>body{font:15px system-ui;margin:2rem}td,th{padding:.35rem .6rem;text-align:left}'
                         'tbody tr:nth-child(odd){background:#eee}</style><h1>Spacefinder scan</h1>'
                         "<table><thead><tr>" + "".join(f"<th>{key}</th>" for key in keys) + "</tr></thead><tbody>\n")
            for row in rows:
                stream.write("<tr>" + "".join(f"<td>{html.escape(str(value))}</td>" for value in row) + "</tr>\n")
            stream.write("</tbody></table>\n")
        else:
            stream.write('<?xml version="1.0" encoding="utf-8"?>\n<spacefinder>\n')
            for row in rows:
                xml = (escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "\ufffd", str(value)))
                       for value in row)
                stream.write("  <file>" + "".join(f"<{key}>{val}</{key}>" for key, val in zip(keys, xml)) + "</file>\n")
            stream.write("</spacefinder>\n")


def save_snapshot(db, path):
    check_destination(db, path)
    if any(os.path.exists(os.fspath(path) + suffix) for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("Choose a snapshot destination without an active SQLite journal.")
    with destination(path, mode="wb") as output:
        output.close()
        with closing(sqlite3.connect(output.name)) as copy:
            db.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")


def read_snapshot(path):
    from pathlib import Path
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def changes(old_db, new_db):
    old = iter(file_rows(old_db, order="path"))
    new = iter(file_rows(new_db, order="path"))
    left, right = next(old, None), next(new, None)
    while left is not None or right is not None:
        if right is None or (left is not None and left.path < right.path):
            yield Change(left.path, "Removed", left.size, 0)
            left = next(old, None)
        elif left is None or right.path < left.path:
            yield Change(right.path, "Added", 0, right.size)
            right = next(new, None)
        else:
            if (left.size, left.modified) != (right.size, right.modified):
                yield Change(right.path, "Modified", left.size, right.size)
            left, right = next(old, None), next(new, None)
