"""Metadata-only first pass for Spacefinder's e-book and document review."""
import argparse
import json
import os
import stat
import subprocess
import sys

from ebook_classify import pdf_reading_shelf, worker
import sqlite3
import session_store
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re

REGISTRY_VERSION = 1


@dataclass(frozen=True)
class ExtensionRule:
    extension: str
    broad_type: str
    format: str
    route: str
    reason: str


_RULES = (
    ExtensionRule('epub', 'ebook', 'EPUB', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('kepub', 'ebook', 'Kobo EPUB', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('mobi', 'ebook', 'Mobipocket', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('azw', 'ebook', 'Kindle AZW', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('azw3', 'ebook', 'Kindle Format 8', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('azw4', 'ebook', 'Kindle Print Replica wrapper', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('kfx', 'ebook', 'Kindle KFX', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('fb2', 'ebook', 'FictionBook', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('lrf', 'ebook', 'Sony BBeB', 'ebook_candidate', 'Dedicated e-book extension'),
    ExtensionRule('lit', 'ebook', 'Microsoft Reader', 'ebook_candidate', 'Dedicated e-book extension; confirm file readability separately'),
    ExtensionRule('pdb', 'shared', 'Palm database or program database', 'shared_format_review', 'Extension also used by debugger symbol files'),
    ExtensionRule('prc', 'shared', 'Palm resource container', 'shared_format_review', 'Could be a document or Palm application'),
    ExtensionRule('chm', 'shared', 'Compiled HTML Help', 'shared_format_review', 'Could be documentation or a book'),
    ExtensionRule('djvu', 'shared', 'DjVu', 'shared_format_review', 'Scanned pages can represent many document types'),
    ExtensionRule('djv', 'shared', 'DjVu', 'shared_format_review', 'Scanned pages can represent many document types'),
    ExtensionRule('cbz', 'shared', 'Comic book ZIP archive', 'shared_format_review', 'Collection intent is not established by an archive suffix'),
    ExtensionRule('cbr', 'shared', 'Comic book RAR archive', 'shared_format_review', 'Collection intent is not established by an archive suffix'),
    ExtensionRule('cb7', 'shared', 'Comic book 7-Zip archive', 'shared_format_review', 'Collection intent is not established by an archive suffix'),
    ExtensionRule('pdf', 'document', 'PDF', 'pdf_review', 'Content not evaluated; PDF alone does not establish e-book status'),
    ExtensionRule('txt', 'document', 'Plain text', 'other', 'Ordinary text is not an e-book candidate by suffix'),
    ExtensionRule('docx', 'document', 'WordprocessingML', 'other', 'Office document, not evaluated in this discovery pass'),
    ExtensionRule('xlsx', 'spreadsheet', 'SpreadsheetML', 'other', 'Spreadsheet, not evaluated in this discovery pass'),
    ExtensionRule('pptx', 'slides', 'PresentationML', 'other', 'Slides, not evaluated in this discovery pass'),
    ExtensionRule('png', 'image', 'PNG', 'other', 'Image, not evaluated in this discovery pass'),
    ExtensionRule('jpg', 'image', 'JPEG', 'other', 'Image, not evaluated in this discovery pass'),
    ExtensionRule('jpeg', 'image', 'JPEG', 'other', 'Image, not evaluated in this discovery pass'),
    ExtensionRule('mp4', 'video', 'MP4', 'other', 'Video, not evaluated in this discovery pass'),
    ExtensionRule('iso', 'disk_image', 'ISO', 'other', 'Disk image, not evaluated in this discovery pass'),
    ExtensionRule('zip', 'archive', 'ZIP', 'other', 'Archive, not evaluated in this discovery pass'),
)
REGISTRY = {entry.extension: entry for entry in _RULES}
VIEWS = {'ebook_candidate': 'ebook_candidates', 'shared_format_review': 'shared_format_review', 'pdf_review': 'pdf_review'}


def normalize_extension(value):
    """Normalize one suffix, not a filename. Reject compound or malformed suffix strings."""
    extension = str(value or '').strip().casefold()
    if extension.startswith('.'):
        extension = extension[1:]
    return extension if re.fullmatch(r'[a-z0-9]{1,16}', extension) else ''


def classify_filename(filename):
    """Use only the final suffix; for example, article.epub.tmp stays unsupported."""
    extension = normalize_extension(Path(filename).suffix)
    return REGISTRY.get(extension, ExtensionRule(
        extension, 'unknown', 'Unknown', 'unsupported', 'No entry in this registry version',
    ))


def _database_state(path):
    parts = (path, Path(str(path) + '-wal'), Path(str(path) + '-shm'))
    return [(p.name, stat.st_size, stat.st_mtime_ns) for p in parts
            if p.exists() for stat in (p.stat(),)]


def _path_identity(path):
    return os.path.normcase(os.path.normpath(str(path)))


def _verified_shelf_records(registry):
    """Optional local migration receipt. Never discover or open named files here."""
    try:
        if registry.is_symlink():
            return {}
        with registry.open("rb") as receipt:
            raw = receipt.read(4_000_001)
        if len(raw) > 4_000_000:
            return {}
        data = json.loads(raw)
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1 or not isinstance(data.get("items"), list):
        return {}
    result, seen = {}, set()
    for item in data["items"][:20000]:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or Path(path).suffix.casefold() != ".pdf":
            continue
        key = _path_identity(path)
        if key in seen:
            result.pop(key, None)
            continue
        seen.add(key)
        if (type(item.get("bytes")) is int and item["bytes"] > 0 and
                type(item.get("modified_ns")) is int and isinstance(item.get("sha256"), str) and
                re.fullmatch("[0-9a-fA-F]{64}", item["sha256"]) and item.get("kind") == "pdf"):
            result[key] = item
    return result


def _matches_verified_shelf(path, size, modified, records):
    item = records.get(_path_identity(path))
    if item is None or item["bytes"] != size:
        return False
    try:
        current = path.lstat()
    except OSError:
        return False
    return (stat.S_ISREG(current.st_mode) and current.st_size == size and
            current.st_mtime == modified and current.st_mtime_ns == item["modified_ns"])


def _page_metadata(jobs, libraries):
    if not jobs:
        return {}
    argv = worker("pdf_page_metadata", libraries)
    try:
        output = subprocess.run(argv, input=json.dumps(jobs).encode(), capture_output=True, timeout=30,
                                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).stdout
    except subprocess.TimeoutExpired as exc:
        output = exc.output or b""
    except OSError:
        return {}
    results = {}
    for line in output.splitlines():
        try:
            i, modified_ns, pages = json.loads(line)
            if type(i) is int and 0 <= i < len(jobs) and type(modified_ns) is int and type(pages) is int and 0 < pages <= 100000:
                results[jobs[i][0]] = (modified_ns, pages)
        except (ValueError, TypeError):
            continue
    return results


def _prior_review(path):
    if not path:
        return {}, {}
    try:
        if session_store.private(path):
            source = session_store.connect(path, mode="ro")
        else:
            path = Path(path).resolve(strict=True)
            if any(name.endswith("-wal") and size > 0 for name, size, _ in _database_state(path)):
                return {}, {}
            source = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        with closing(source) as db:
            rows = db.execute("SELECT d.path,c.bytes,c.modified,d.decision,d.reason,d.decided_at FROM owner_decisions d JOIN candidates c USING(path)")
            owners = {row[0]: row[1:] for row in rows}
            try:
                cache = {row[0]: row[1:] for row in db.execute("SELECT path,bytes,modified_ns,pages FROM pdf_page_metadata")}
            except sqlite3.OperationalError:
                cache = {}
            return owners, cache
    except (OSError, sqlite3.Error):
        return {}, {}


def create_review_index(stock, destination, *, previous_review=None, pdf_libraries=None, probe=True):
    """Project a completed stock index; optionally reuse decisions and metadata from a previous review."""
    owners, cache = _prior_review(previous_review)
    private = session_store.private(stock)
    if private != session_store.private(destination):
        raise ValueError("Review storage must stay in this session.")
    stock, destination = Path(stock), Path(destination)
    if not private:
        stock, destination = stock.resolve(strict=True), destination.resolve()
    verified = _verified_shelf_records(destination.with_name("reading-shelf-verified.json")) if probe and not private else {}
    filtered = sorted(ext for ext, rule in REGISTRY.items() if rule.route in VIEWS)
    counts = dict.fromkeys(VIEWS, 0)
    with closing(session_store.connect(stock, mode="ro")) as source:
        source.execute('PRAGMA query_only=1')
        source.execute('PRAGMA trusted_schema=OFF')
        source.execute('BEGIN')
        _, scanned = source.execute('SELECT root, scanned FROM meta').fetchone()
        cfg, skipped, links = source.execute('SELECT config, skipped, links FROM scan_info').fetchone()
        # Exclusive reservation: never overwrite a stock index or previous review decisions.
        if not private:
            destination.touch(exist_ok=False)
        try:
            with closing(session_store.connect(destination)) as db, db:
                db.execute('PRAGMA foreign_keys=ON')
                db.executescript("""
                    CREATE TABLE extension_registry(version INTEGER NOT NULL, extension TEXT PRIMARY KEY,
                        broad_type TEXT NOT NULL, format TEXT NOT NULL, decision_route TEXT NOT NULL, reason TEXT NOT NULL);
                    CREATE TABLE scan_receipt(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE candidates(path TEXT PRIMARY KEY, filename TEXT NOT NULL,
                        extension TEXT NOT NULL REFERENCES extension_registry(extension), bytes INTEGER, modified REAL,
                        decision_route TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL);
                    CREATE TABLE pdf_page_metadata(path TEXT PRIMARY KEY, bytes INTEGER NOT NULL, modified_ns INTEGER NOT NULL, pages INTEGER NOT NULL);
                    CREATE INDEX candidates_by_route_name ON candidates(decision_route,filename COLLATE NOCASE);
                    CREATE TABLE owner_decisions(path TEXT PRIMARY KEY REFERENCES candidates(path),
                        decision TEXT NOT NULL CHECK(decision IN ('likely_ebook','not_ebook','needs_review')),
                        reason TEXT NOT NULL, decided_at TEXT NOT NULL);
                    CREATE VIEW ebook_candidates AS SELECT * FROM candidates WHERE decision_route='ebook_candidate';
                    CREATE VIEW shared_format_review AS SELECT * FROM candidates WHERE decision_route='shared_format_review';
                    CREATE VIEW pdf_review AS SELECT c.* FROM candidates c LEFT JOIN owner_decisions d ON c.path=d.path
                      WHERE c.decision_route='pdf_review' AND (c.status!='verified_shelf' OR d.decision IN ('not_ebook','needs_review'));
                    CREATE VIEW reading_shelf_verified AS SELECT c.* FROM candidates c LEFT JOIN owner_decisions d ON c.path=d.path
                      WHERE c.status='verified_shelf' AND (d.decision IS NULL OR d.decision='likely_ebook');
                """)
                db.executemany('INSERT INTO extension_registry VALUES(?,?,?,?,?,?)', [
                    (REGISTRY_VERSION, r.extension, r.broad_type, r.format, r.route, r.reason) for r in _RULES
                ] + [(REGISTRY_VERSION, '*', 'unknown', 'Unknown', 'unsupported', 'Default for unmapped extensions')])
                for key, value in {'scanned_at_epoch': scanned, 'roots': json.loads(cfg)['roots'],
                                   'unreadable_entries': skipped, 'links_skipped': links,
                                   'source_read_policy': 'Local PDF page metadata' if probe else 'Index only'}.items():
                    db.execute('INSERT INTO scan_receipt VALUES(?,?)', (key, json.dumps(value)))
                slots = ','.join('?' for _ in filtered)
                rows = source.execute('SELECT dirs.path, files.name, files.size, files.mtime FROM files '
                                      'JOIN dirs ON files.dir=dirs.id WHERE lower(trim(files.ext, \'. \')) IN ('
                                      + slots + ')', filtered)
                jobs = []
                for folder, name, size, modified in rows:
                    rule = classify_filename(name)
                    if rule.route not in VIEWS:
                        continue
                    status = 'format_candidate' if rule.route == 'ebook_candidate' else 'needs_review'
                    path, reason = Path(folder) / name, rule.reason
                    if rule.route == 'pdf_review' and _matches_verified_shelf(path, size, modified, verified):
                        status, reason = 'verified_shelf', 'Exact destination and unchanged file identity from local verification.'
                    db.execute('INSERT INTO candidates VALUES(?,?,?,?,?,?,?,?)',
                               (str(path), name, rule.extension, size, modified, rule.route, status, reason))
                    old = owners.get(str(path))
                    if old and old[:2] == (size, modified):
                        db.execute('INSERT INTO owner_decisions VALUES(?,?,?,?)', (str(path), *old[2:]))
                    if probe and rule.route == 'pdf_review' and status != 'verified_shelf' and not (old and old[:2] == (size, modified)):
                        if type(size) is int and 0 < size <= 100_000_000:
                            jobs.append((str(path), size, modified))
                    count_key = 'reading_shelf_verified' if status == 'verified_shelf' and not (old and old[:2] == (size, modified) and old[2] != 'likely_ebook') else rule.route
                    counts[count_key] = counts.get(count_key, 0) + 1
                fresh, readings = [], {}
                for path, size, modified in jobs:
                    stored = cache.get(path)
                    if stored is None or stored[0] != size:
                        fresh.append((path, size, modified))
                        continue
                    try:
                        current = Path(path).lstat()
                        if not stat.S_ISREG(current.st_mode) or current.st_mtime != modified or current.st_size != size:
                            continue
                        if current.st_mtime_ns == stored[1]:
                            readings[path] = stored[1:]
                            continue
                    except OSError:
                        continue
                    fresh.append((path, size, modified))
                for offset in range(0, len(fresh) or 1, 1000):
                    readings.update(_page_metadata(fresh[offset:offset+1000], pdf_libraries or os.environ.get("SPACEFINDER_PDF_LIBRARIES")))
                for path, size, _ in jobs:
                    reading = readings.get(path)
                    if not reading:
                        continue
                    modified_ns, pages = reading
                    db.execute('INSERT INTO pdf_page_metadata VALUES(?,?,?,?)', (path, size, modified_ns, pages))
                    if pdf_reading_shelf(pages=pages).on_reading_shelf:
                        db.execute("UPDATE candidates SET status='verified_shelf',reason=? WHERE path=?",
                                   ("Reading shelf by local page count; document kind unconfirmed.", path))
                        counts['pdf_review'] -= 1
                        counts['reading_shelf_verified'] = counts.get('reading_shelf_verified', 0) + 1
                if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
                    raise RuntimeError('Review index integrity check failed')
        except Exception:
            if not private:
                destination.unlink(missing_ok=True)
            raise
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stock', type=Path, help='Completed native SQLite scan index')
    parser.add_argument('output', type=Path, help='New private SQLite review file')
    parser.add_argument('--previous-review', type=Path, help='Read-only reuse of decisions and page counts from prior review')
    parser.add_argument('--pdf-libraries', type=Path, help='Explicit optional local directory containing PyMuPDF')
    args = parser.parse_args()
    print(json.dumps(create_review_index(args.stock, args.output, previous_review=args.previous_review,
                                         pdf_libraries=args.pdf_libraries), sort_keys=True))


if __name__ == '__main__':
    main()
