"""Child process: bounded job input, local page count only, no OCR or model."""
import json
import os
import stat
import sys


def main():
    if len(sys.argv) > 1:
        sys.path.insert(0, sys.argv[1])
    try:
        import pymupdf
    except ImportError:
        return
    for i, (path, size, modified) in enumerate(json.load(sys.stdin)):
        try:
            before = os.lstat(path)
            if not stat.S_ISREG(before.st_mode) or before.st_size != size or before.st_mtime != modified:
                continue
            with pymupdf.open(path, filetype="pdf") as doc:
                pages = doc.page_count if not doc.needs_pass and doc.is_pdf and not doc.is_repaired else 0
            after = os.lstat(path)
            if 0 < pages <= 100000 and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
                print(json.dumps([i, after.st_mtime_ns, pages]), flush=True)
        except (OSError, RuntimeError, ValueError):
            continue


if __name__ == '__main__':
    main()
