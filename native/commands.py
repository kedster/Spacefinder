"""Spacefinder command-line scans, reports, snapshots and monitoring."""
import argparse
import json
import os
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing, redirect_stdout
from datetime import datetime

from reports import (FILE_REPORTS, REPORTS, changes, check_destination, export, file_rows, folder_rows, has_index,
                     read_snapshot, save_snapshot, scan_details, volumes)
from scan_core import DB_PATH, ScanFilter, Scanner, connect
from windows_disk import available_drives, elevate, is_admin


def size_arg(value):
    value = value.strip().lower()
    factors = {"b": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3, "tb": 1024**4}
    for suffix in ("kb", "mb", "gb", "tb", "b"):
        if value.endswith(suffix):
            try:
                return int(float(value[:-len(suffix)]) * factors[suffix])
            except OverflowError as exc:
                raise ValueError("File size is too large.") from exc
    return int(value)


def date_arg(value):
    return datetime.fromisoformat(value).timestamp()


def scan_options(parser):
    parser.add_argument("targets", nargs="*", help="Drive roots, folders, or UNC shares")
    parser.add_argument("--all", action="store_true", help="Include all available drives")
    parser.add_argument("--backend", choices=("auto", "crawl", "mft"), default="auto")
    parser.add_argument("--incremental", action="store_true", help="Reuse a matching index")
    parser.add_argument("--changed", action="append", default=[], metavar="FOLDER",
                        help="Refresh only this indexed folder; repeat for multiple folders")
    parser.add_argument("--exclude-dir", action="append", default=[], metavar="GLOB",
                        help="Skip matching child folders by name or path relative to a scan root; repeat as needed")
    filter_options(parser)


def filter_options(parser):
    for name in ("include-ext", "exclude-ext", "include-name", "exclude-name"):
        parser.add_argument(f"--{name}", action="append", default=[])
    parser.add_argument("--min-size", default=0, type=size_arg)
    parser.add_argument("--max-size", type=size_arg)
    parser.add_argument("--modified-after", type=date_arg, metavar="YYYY-MM-DD")
    parser.add_argument("--modified-before", type=date_arg, metavar="YYYY-MM-DD")


def parse_filters(args):
    return ScanFilter(**{key: value for key, value in vars(args).items() if key in ScanFilter.__dataclass_fields__})


def parser_for_cli():
    parser = argparse.ArgumentParser(description="Spacefinder disk usage analysis")
    parser.add_argument("--db", default=DB_PATH, metavar="FILE", help="Path to the scan index")
    parser.add_argument("--portable", action="store_true", help="Store the index alongside Spacefinder")
    parser.add_argument("--admin", action="store_true", help="Relaunch with Windows administrator permissions")
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan", help="Index drives or folders")
    scan_options(scan)
    monitor = commands.add_parser("watch", help="Run repeated scans and print the changes")
    scan_options(monitor)
    monitor.add_argument("--interval", type=float, required=True, metavar="SECONDS")
    monitor.add_argument("--runs", type=int, metavar="COUNT", help="Stop after this number of scans")
    monitor.add_argument("--log", metavar="FILE", help="Append JSON lines to a monitoring log")
    report = commands.add_parser("report", help="Write a report from the current index")
    report.add_argument("kind", choices=[name.lower().replace(" ", "-") for name in REPORTS])
    report.add_argument("--limit", type=int, default=100)
    report.add_argument("--older-days", type=int, default=365)
    report.add_argument("--age-by", choices=("modified", "accessed"), default="modified")
    filter_options(report)
    out = commands.add_parser("export", help="Export indexed files as CSV, HTML or XML")
    out.add_argument("output")
    out.add_argument("--query", default="", help="Path, text, glob or re:regular-expression")
    filter_options(out)
    snap = commands.add_parser("snapshot", help="Save a named SQLite snapshot")
    snap.add_argument("output")
    compare = commands.add_parser("compare", help="Compare two snapshots or a snapshot and the current index")
    compare.add_argument("before")
    compare.add_argument("after", nargs="?")
    schedule = commands.add_parser("schedule", help="Manage recurring Windows Task Scheduler scans")
    operation = schedule.add_subparsers(dest="operation", required=True)
    create = operation.add_parser("create")
    create.add_argument("name")
    create.add_argument("--every-minutes", type=int, required=True)
    create.add_argument("--elevated", action="store_true")
    create.add_argument("--replace", action="store_true")
    remove = operation.add_parser("remove")
    remove.add_argument("name")
    return parser


def portable_directory():
    if getattr(sys, "frozen", False):
        entry = sys.executable
    else:
        entry = sys.argv[0]
    return os.path.dirname(os.path.abspath(entry))


def print_json(values):
    print(json.dumps(values, ensure_ascii=True))


def run_scan(args, db_path, *, incremental=False):
    targets = args.targets + (available_drives() if args.all else [])
    filters = parse_filters(args)
    backend = args.backend
    if not targets and (incremental or args.incremental or args.changed):
        with closing(connect(db_path)) as db:
            if has_index(db):
                config, _, _, _ = scan_details(db)
                targets = config["roots"]
                if filters == ScanFilter():
                    filters = ScanFilter(**config["filters"])
                if backend == "auto":
                    backend = config["backend"]
    scanner = Scanner(targets, db_path=db_path, filters=filters,
                      incremental=incremental or args.incremental or bool(args.changed),
                      changed=args.changed, backend=backend, enrich=True)
    scanner.run()
    if scanner.error:
        raise scanner.error
    if scanner.cancelled:
        raise KeyboardInterrupt
    print_json({"files_scanned": scanner.files, "folders_scanned": scanner.dirs,
                "skipped": scanner.skipped, "links": scanner.links,
                "enrichment": scanner.enricher.status,
                "backends": scanner.backends, "warnings": scanner.warnings})


def compare_indices(before, after):
    totals = Counter()
    delta = 0
    for row in changes(before, after):
        totals[row.status] += 1
        delta += row.new_size - row.old_size
        print_json(row._asdict())
    print_json({"changes": dict(totals), "byte_change": delta})


def watch(args, db_path):
    import math
    if not math.isfinite(args.interval) or args.interval <= 0 or (args.runs is not None and args.runs < 1):
        raise ValueError("Watch interval and run count must be positive.")
    # Keep the baseline on disk, outside the index transaction.
    baseline = os.path.abspath(db_path) + ".previous"
    if os.path.exists(baseline):
        with closing(read_snapshot(baseline)) as previous:
            if not has_index(previous):
                raise ValueError(f"Invalid monitoring snapshot: {baseline}")
    count = 0
    while args.runs is None or count < args.runs:
        if not os.path.exists(baseline) and os.path.isfile(db_path):
            with closing(connect(db_path)) as db:
                if has_index(db):
                    save_snapshot(db, baseline)
        run_scan(args, db_path, incremental=True)
        with closing(connect(db_path)) as db:
            if os.path.exists(baseline):
                with closing(read_snapshot(baseline)) as previous:
                    compare_indices(previous, db)
            save_snapshot(db, baseline)
        count += 1
        if args.runs is None or count < args.runs:
            time.sleep(args.interval)


def cli(argv):
    parser = parser_for_cli()
    args = parser.parse_args(argv)
    db_path = (os.path.join(portable_directory(), "spacefinder.db")
               if args.portable and args.db == DB_PATH else args.db)
    try:
        if args.admin and not is_admin():
            if os.name != "nt":
                raise ValueError("Administrator relaunch requires Windows.")
            entry = [] if getattr(sys, "frozen", False) else [os.path.abspath(sys.argv[0])]
            elevate(entry + list(argv))
            return 0
        if args.command == "scan":
            run_scan(args, db_path)
        elif args.command == "watch":
            if args.log:
                with closing(connect(db_path)) as db:
                    check_destination(db, args.log)
                if os.path.normcase(os.path.abspath(args.log)) == os.path.normcase(os.path.abspath(db_path) + ".previous"):
                    raise ValueError("Choose a log separate from the monitoring snapshot.")
                with open(args.log, "a", encoding="utf-8", buffering=1) as log, redirect_stdout(log):
                    watch(args, db_path)
            else:
                watch(args, db_path)
        elif args.command == "schedule":
            from scheduling import task_scheduler
            if args.operation == "create":
                with closing(connect(db_path)) as db:
                    if not has_index(db):
                        raise ValueError("Run a scan first so the scheduled task has targets.")
                    config, _, _, _ = scan_details(db)
                task_scheduler(args.name, db_path, minutes=args.every_minutes, elevated=args.elevated,
                               replace=args.replace, config=config)
            else:
                task_scheduler(args.name, db_path)
        elif args.command == "compare" and args.after:
            with closing(read_snapshot(args.before)) as before, closing(read_snapshot(args.after)) as after:
                if not has_index(before) or not has_index(after):
                    raise ValueError("Supply two completed scan snapshots.")
                compare_indices(before, after)
        else:
            with closing(connect(db_path)) as db:
                if args.command == "compare":
                    with closing(read_snapshot(args.before)) as before:
                        if not has_index(before) or not has_index(db):
                            raise ValueError("Scan a target and supply a completed snapshot.")
                        compare_indices(before, db)
                elif not has_index(db):
                    raise ValueError("Scan a target before running this command.")
                elif args.command == "export":
                    export(db, args.output, query=args.query, filters=parse_filters(args))
                elif args.command == "snapshot":
                    save_snapshot(db, args.output)
                else:
                    kind = next(name for name in REPORTS if name.lower().replace(" ", "-") == args.kind)
                    if args.limit < 1 or args.older_days < 0:
                        raise ValueError("Report limit must be positive and age cannot be negative.")
                    if kind in FILE_REPORTS:
                        for row in file_rows(db, report=kind, filters=parse_filters(args),
                                             older_days=args.older_days, age_by=args.age_by, limit=args.limit,
                                             order="oldest" if kind == "Old files" else "size"):
                            print_json(row._asdict())
                    elif kind == "Volumes":
                        keys = ("volume", "total", "used", "free", "indexed", "recycled", "recycled_items")
                        for row in volumes(db):
                            result = dict(zip(keys, row))
                            result["used_percent"] = 100 * result["used"] / result["total"] if result["total"] else 0
                            result["free_percent"] = 100 * result["free"] / result["total"] if result["total"] else 0
                            print_json(result)
                    else:
                        for row in folder_rows(db, kind, args.limit):
                            print_json(dict(zip(("path", "bytes", "file_count", "modified"), row)))
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"Spacefinder: {exc}", file=sys.stderr)
        return 1
