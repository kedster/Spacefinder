"""Configured refresh of one explicitly chosen completed SpaceFinder index."""
import json
import os
import sqlite3
import session_store
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from extension_registry import create_review_index

CONFIG = 'spacefinder-analysis-source.json'

def pdf_toolkit_settings():
    settings = {}
    for key, env in (('pdf_libraries', 'SPACEFINDER_PDF_LIBRARIES'), ('ocr_data', 'SPACEFINDER_TESSDATA')):
        value = os.environ.get(env)
        if value and Path(value).is_absolute() and Path(value).is_dir():
            settings[key] = Path(value)
    from features import _readers
    if _readers.is_dir():
        settings.setdefault("pdf_libraries", _readers)
    return settings


def _settings(folder):
    path = folder / CONFIG
    if path.is_symlink():
        return {}
    try:
        with path.open('rb') as source:
            raw = source.read(8193)
        value = json.loads(raw) if len(raw) <= 8192 else None
        return value if isinstance(value, dict) and value.get('version') == 1 else {}
    except (OSError, ValueError):
        return {}


def approved_stock(review):
    if session_store.private(review):
        return Path(review).with_name("index.db")
    value = _settings(Path(review).parent).get('stock')
    return Path(value) if isinstance(value, str) and Path(value).is_absolute() else None


def latest_review(review):
    review = Path(review)
    if session_store.private(review):
        return review
    folder = review.parent
    latest = _settings(folder).get('latest')
    if isinstance(latest, str) and latest.startswith('analysis-review-') and Path(latest).name == latest and latest.endswith('.sqlite'):
        candidate = folder / latest
        try:
            if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_mtime_ns >= review.stat().st_mtime_ns:
                return candidate
        except OSError:
            pass
    return review


def analysis_is_due(review):
    stock = approved_stock(review)
    try:
        return stock is not None and stock.stat().st_mtime_ns > Path(review).stat().st_mtime_ns
    except OSError:
        return False


def current_review(stock):
    """Open the current completed generation without opening any originals."""
    if session_store.private(stock):
        return _private_review(Path(stock), probe=False)
    stock = Path(stock).resolve(strict=True)
    folder = stock.with_name(stock.name + ".books")
    folder.mkdir(exist_ok=True)
    initial = folder / "review.sqlite"
    if initial.exists():
        previous = latest_review(initial)
        with closing(sqlite3.connect(stock.as_uri() + "?mode=ro", uri=True)) as index, \
             closing(sqlite3.connect(previous.as_uri() + "?mode=ro", uri=True)) as review:
            scanned = index.execute("SELECT scanned FROM meta").fetchone()[0]
            receipt = dict(review.execute("SELECT key,value FROM scan_receipt"))
            if json.loads(receipt["scanned_at_epoch"]) == scanned:
                return previous
        return analyze_review(previous, stock=stock, probe=False)
    create_review_index(stock, initial, probe=False)
    (folder / CONFIG).write_text(json.dumps(dict(version=1, stock=str(stock))), encoding="utf8")
    return initial


def _private_review(stock, **options):
    with closing(session_store.connect(stock.with_name("books.db"))) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS latest(name TEXT)")
        saved = db.execute("SELECT name FROM latest").fetchone()
        previous = stock.with_name(saved[0]) if saved else None
        review = stock.with_name(uuid4().hex + ".sqlite")
        create_review_index(stock, review, previous_review=previous, **options)
        db.execute("DELETE FROM latest")
        db.execute("INSERT INTO latest VALUES(?)", (review.name,))
        return review


def analyze_review(review, *, stock=None, pdf_libraries=None, probe=True):
    """Create a new sibling review; carry forward the latest approved review state."""
    if session_store.private(review):
        return _private_review(approved_stock(review), pdf_libraries=pdf_libraries, probe=probe)
    review = Path(review).resolve(strict=True)
    folder = review.parent
    previous = latest_review(review)
    source = Path(stock or approved_stock(review) or '')
    if not source.is_absolute() or not source.is_file():
        raise ValueError('Choose the completed SpaceFinder scan to analyze.')
    toolkit = pdf_toolkit_settings().get('pdf_libraries')
    destination = folder / ('analysis-review-' + uuid4().hex + '.sqlite')
    create_review_index(source, destination, previous_review=previous,
                        pdf_libraries=pdf_libraries or toolkit, probe=probe)
    pending = folder / ('.analysis-settings-' + uuid4().hex + '.tmp')
    try:
        with pending.open('x', encoding='utf-8') as out:
            json.dump(dict(version=1, stock=str(source.resolve()), latest=destination.name), out)
        pending.replace(folder / CONFIG)
    finally:
        pending.unlink(missing_ok=True)
    return destination
