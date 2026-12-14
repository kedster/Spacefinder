"""Test native Spacefinder recovery using temporary synthetic files only."""
import argparse
import csv
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def digest(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def smoke(program, home):
    sources = home / "source"
    sources.mkdir()
    (sources / "matched.txt").write_bytes(b"synthetic document")
    (sources / "excluded.bin").write_bytes(b"synthetic binary")
    expected = digest(sources)
    active = home / "active.sqlite"
    snapshot = home / "snapshot.sqlite"
    restored = home / "restored.sqlite"
    timings = {}

    def call(name, db, *args):
        start = time.perf_counter()
        result = subprocess.run([sys.executable, str(program), "--db", str(db), *map(str,args)],
                                check=False, capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise RuntimeError(f"{name} failed with exit code {result.returncode}")
        timings[name] = round((time.perf_counter()-start)*1000)

    call("scan", active, "scan", sources, "--backend", "crawl")
    call("backup", active, "snapshot", snapshot)
    start = time.perf_counter()
    with sqlite3.connect(snapshot) as source, sqlite3.connect(restored) as target:
        source.backup(target)
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("restored SQLite failed integrity_check")
    timings["restore_and_integrity"] = round((time.perf_counter()-start)*1000)
    for name, db in [("original_query", active), ("restored_query", restored)]:
        output = home / (name+".csv")
        call(name, db, "export", output, "--query", "*.txt")
        with output.open(encoding="utf-8-sig", newline="") as csv_file:
            rows = list(csv.reader(csv_file))
        if len(rows) != 2 or "matched.txt" not in ",".join(rows[1]) or "excluded.bin" in ",".join(rows[1]):
            raise RuntimeError(f"{name} returned unexpected records")
    if (home / "original_query.csv").read_bytes() != (home / "restored_query.csv").read_bytes():
        raise RuntimeError("restored query differs from its baseline")
    if digest(sources) != expected:
        raise RuntimeError("source bytes changed")
    print(json.dumps({"fixture_only": True, "timings_ms": timings, "rows_matched": 1,
                      "query_equal": True, "source_sha256_unchanged": True,
                      "graph_restore": "untested: no release-bound graph adapter"}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("program", type=Path, help="Spacefinder Python entry point in an isolated source checkout")
    args = parser.parse_args()
    if not args.program.is_file():
        parser.error("entry point must be a file")
    with tempfile.TemporaryDirectory(prefix="spacefinder-recovery-scratch-") as scratch:
        smoke(args.program.resolve(), Path(scratch))
