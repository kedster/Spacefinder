"""Configured refresh of one explicitly chosen completed SpaceFinder index."""
import json
import os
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
    value = _settings(Path(review).parent).get('stock')
    return Path(value) if isinstance(value, str) and Path(value).is_absolute() else None


def latest_review(review):
    review = Path(review)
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


def analyze_review(review, *, stock=None, pdf_libraries=None):
    """Create a new sibling review; carry forward the latest approved review state."""
    review = Path(review).resolve(strict=True)
    folder = review.parent
    previous = latest_review(review)
    source = Path(stock or approved_stock(review) or '')
    if not source.is_absolute() or not source.is_file():
        raise ValueError('Choose the completed SpaceFinder scan to analyze.')
    toolkit = pdf_toolkit_settings().get('pdf_libraries')
    destination = folder / ('analysis-review-' + uuid4().hex + '.sqlite')
    create_review_index(source, destination, previous_review=previous,
                        pdf_libraries=pdf_libraries or toolkit)
    pending = folder / ('.analysis-settings-' + uuid4().hex + '.tmp')
    try:
        with pending.open('x', encoding='utf-8') as out:
            json.dump(dict(version=1, stock=str(source.resolve()), latest=destination.name), out)
        pending.replace(folder / CONFIG)
    finally:
        pending.unlink(missing_ok=True)
    return destination
