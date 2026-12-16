"""Run with python -B tools/benchmark_search.py on a desktop with Tk.

Only generated files and a disposable crawl index are used. The synchronous
control runs the same file_rows query and Treeview rendering in one callback,
as before streaming. Cold means SQLite page cache released before the pair,
warm means immediate repeat. No OS cache flush or disk-cold claim.
"""
import argparse
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "native"))
import spacefinder


def corpus(base, count):
    root = base / "corpus"
    index = str(base / "benchmark.sqlite")
    folders = [root / f"group-{i}" for i in range(32)]
    for folder in folders:
        folder.mkdir(parents=True)
    for n in range(count):
        stem = "needle" if n % 17 == 0 else "entry"
        suffix = ("txt", "log", "csv", "dat")[n % 4]
        (folders[n % len(folders)] / f"{stem}-{n:06}.{suffix}").write_bytes(b"x" * (1 + n % 256))
    scanner = spacefinder.Scanner(str(root), db_path=index, backend="crawl")
    started = time.perf_counter()
    scanner.run()
    elapsed = time.perf_counter() - started
    if scanner.error or scanner.skipped:
        raise RuntimeError("Synthetic crawl failed or skipped entries")
    print(f"files={count} backend=crawl scan_s={elapsed:.3f} (excluded from query timings)")
    return index


def drain(app):
    deadline = time.perf_counter() + 60
    while app._search_job or app._search_worker:
        if time.perf_counter() > deadline:
            raise TimeoutError("Search did not finish")
        app.tk.dooneevent(0)
    app.update_idletasks()


def measure(app, query, extension, sync):
    app.q.set(query)
    app._extension = extension
    app.tree.delete(*app.tree.get_children())
    app._result_rows.clear()
    app.update_idletasks()
    insert = app.tree.insert
    first = []
    ticks = []
    timer = None

    def observe_insert(*args, **kwargs):
        iid = insert(*args, **kwargs)
        if len(app._result_rows) == 0:
            app.after_idle(lambda: first.append(time.perf_counter()))
        return iid

    def heartbeat():
        nonlocal timer
        ticks.append(time.perf_counter())
        timer = app.after(2, heartbeat)

    limit = sys.maxsize if sync else spacefinder.SYNC_SEARCH_LIMIT
    with patch.object(spacefinder, "SYNC_SEARCH_LIMIT", limit), patch.object(app.tree, "insert", observe_insert):
        heartbeat()
        try:
            # Time from explicit Search dispatch to first Tk idle with rows,
            # and to the completed list. Typing's 150 ms debounce is separate.
            app.search()
            drain(app)
            ticks.append(time.perf_counter())
        finally:
            app.after_cancel(timer)
    if not first:
        raise AssertionError("Expected a nonempty result")
    gap = max(b - a for a, b in zip(ticks, ticks[1:]))
    metrics = (first[0] - ticks[0], ticks[-1] - ticks[0], gap)
    return tuple(app._result_rows.values()), tuple(round(t * 1000, 2) for t in metrics)


def benchmark(app):
    drain(app)
    app.tabs.select(app.results_tab)
    print("layout filter cache rows sync_first/ready/gap_ms streamed_first/ready/gap_ms")
    for layout in ("520x760", "1300x860"):
        app.geometry(layout)
        app.update()
        # Keep debounced treemap redraws caused by resize out of timings.
        while app._redraw_job in app.tk.splitlist(app.tk.call("after", "info")):
            app.tk.dooneevent(0)
        for label, query, extension in (("text", "needle", None), ("glob", "needle-*.txt", None),
                                        ("extension", "", "txt")):
            results = {}
            for sync in (True, False):
                app.db.execute("PRAGMA shrink_memory")
                for cache in ("cold", "warm"):
                    results[sync, cache] = measure(app, query, extension, sync)
            reference = results[True, "cold"][0]
            if any(rows != reference for rows, _ in results.values()):
                raise AssertionError(f"Ordered rows differ for {layout} {label}")
            for cache in ("cold", "warm"):
                print(layout, label, cache, len(reference),
                      *("/".join(map(str, results[sync, cache][1])) for sync in (True, False)))
    print("All ordered FileRow values match the synchronous control.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=8192)
    args = parser.parse_args()
    if args.files <= spacefinder.SYNC_SEARCH_LIMIT:
        parser.error("Choose more files than the synchronous threshold.")
    with tempfile.TemporaryDirectory() as scratch:
        app = spacefinder.App(corpus(Path(scratch), args.files))
        try:
            benchmark(app)
        finally:
            app.close()
            app.thumbs.pool.shutdown(wait=True)


if __name__ == "__main__":
    main()
