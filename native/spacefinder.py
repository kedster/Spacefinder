"""Spacefinder: fast disk usage treemap + file search with a SQLite index cache.

Run: python spacefinder.py   (Python 3.9+; optional: Pillow for thumbnails/similar images, ffmpeg for video)
"""
import colorsys
import gc
import zlib
import os
import queue
import sqlite3
import session_store
import subprocess
import sys
import threading
import time
import tkinter as tk
from contextlib import closing
from tkinter import filedialog, messagebox, ttk

import features
from features import human
from scan_core import CATEGORIES, DB_PATH, ScanFilter, Scanner, connect, is_current
from commands import cli, portable_directory
from desktop_tools import DesktopTools
from reports import display_date, file_rows, file_type_where, has_index, save_snapshot, scan_details
from searches import RESULT_LIMIT, SearchCriteria, SearchStore, SearchWorker
from windows_disk import io_path, shell_action

MAX_FILE_TILES = 300
SYNC_SEARCH_LIMIT = 256

CAT_COLOR = {
    "Pictures": "#e8833a", "Videos": "#d64545", "Audio": "#9b59b6",
    "Documents": "#3a8fe8", "Archives": "#c9a227", "Code": "#2fa36b",
    "Programs": "#7f8c8d", "Other": "#5d6d7e",
}
COLOR_MODES = ["Type", "Age", "Owner"]
SIZE_FILTERS = {"Any size": 0, "> 1 MB": 1 << 20, "> 10 MB": 10 << 20, "> 100 MB": 100 << 20, "> 1 GB": 1 << 30}
AGE_FILTERS = {"Any age": 0, "> 30 days": 30, "> 180 days": 180, "> 1 year": 365, "> 3 years": 1095}
AGE_COLORS = [(30, "#2fa36b"), (180, "#8bc34a"), (365, "#e5c100"), (1095, "#e8833a"), (None, "#d64545")]
AGE_LABELS = ["< 30 days", "< 180 days", "< 1 year", "< 3 years", "older"]


def age_color(mtime):
    days = (time.time() - mtime) / 86400
    for limit, color in AGE_COLORS:
        if limit is None or days < limit:
            return color


def owner_color(owner):
    r, g, b = colorsys.hsv_to_rgb((zlib.crc32(owner.encode("utf-8", "replace")) % 360) / 360, 0.6, 0.75)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


def squarify(items, x, y, w, h):
    """items: [(size, payload)] sorted desc. Returns [(payload, x, y, w, h)]."""
    total = sum(s for s, _ in items)
    if total <= 0 or w <= 0 or h <= 0:
        return []
    scale = w * h / total
    areas = [(s * scale, p) for s, p in items]
    out, i = [], 0
    while i < len(areas):
        side = min(w, h)
        row, best = [], float("inf")
        j = i
        while j < len(areas):
            cand = row + [areas[j]]
            s = sum(a for a, _ in cand)
            worst = max(max(side * side * a / (s * s), s * s / (side * side * a)) for a, _ in cand)
            if worst > best and row:
                break
            row, best = cand, worst
            j += 1
        s = sum(a for a, _ in row)
        if w >= h:
            rw = s / h
            cy = y
            for a, p in row:
                rh = a / rw
                out.append((p, x, cy, rw, rh))
                cy += rh
            x, w = x + rw, w - rw
        else:
            rh = s / w
            cx = x
            for a, p in row:
                rw = a / rh
                out.append((p, cx, y, rw, rh))
                cx += rw
            y, h = y + rh, h - rh
        i = j
    return out


class App(DesktopTools, tk.Tk):
    def __init__(self, db_path=None, *, private=False):
        # On a second launch in this interpreter, collect destroyed Tk
        # widgets on their owning thread before starting background work.
        gc.collect()
        super().__init__()
        self.private = private
        self.title("SpaceFinder · PRIVATE · Memory only" if private else "Spacefinder")
        self.geometry("1300x860")
        self.db_path = session_store.begin() if private else (db_path or DB_PATH)
        self.db = connect(self.db_path)
        self.search_store = SearchStore(self.db_path)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.dark = tk.BooleanVar(value=False)
        self.backend = tk.StringVar(value="auto")
        self.base_theme = ttk.Style(self).theme_use()
        self.scan_filters = ScanFilter()
        self.result_filters = ScanFilter()
        self.schedule_minutes = 0
        self.schedule_job = None
        self.follow_journal = tk.BooleanVar(value=False)
        self.journal_job = None
        self._folder_values = {}
        self._folder_sort = ("size", True)
        self._result_rows = {}
        self._extension = None
        self._type_scope = False
        self._category_totals = {}
        self.scanner = None
        self.enricher = self._enrich_timer = None
        self._stale_source = ""
        self.stack = []  # (dir_id, name) breadcrumb
        self.tiles = {}
        self.thumbs = features.Thumbs(self)
        self._paths = None
        self._cc = {}  # children cache for the treemap
        self._owners = set()
        self._legend_state = None
        self._gen = 0
        self._press = None
        self._vw = self._vh = 1
        self.zoom, self.ox, self.oy = 1.0, 0.0, 0.0
        self._search_job = None
        self._search_worker = None
        self._redraw_job = None
        self._pv_path = None
        self._build()
        self.build_menus()
        self.load_preferences()
        self.canvas.bind("<Configure>", lambda e: self._debounce_redraw())
        self.load_index()

    def _build(self):
        if self.private:
            banner = tk.Frame(self, background="#152f46")
            banner.pack(fill="x")
            tk.Label(banner, bg="#152f46", fg="#80e6d5", font=("Segoe UI", 10, "bold"),
                     text="PRIVATE   /   MEMORY ONLY", padx=10, pady=8).pack(side="left")
            ttk.Button(banner, text="End private session", command=self.close).pack(side="right", padx=8)
            tk.Label(banner, bg="#152f46", fg="white", justify="left", text=(
                "Closing clears results, searches, tags and transfer history. File changes and explicit exports remain.\n"
                "External apps, online services and other scans can still see files you share or place in their scope."
            )).pack(side="left")
        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=4)
        self.root_var = tk.StringVar(value="" if self.private else "C:\\" if sys.platform == "win32" else "/")
        if not self.private:
            self.private_button = ttk.Button(top, text="New private window", command=self.open_private)
            self.private_button.pack(side="right", padx=4)
        ttk.Entry(top, textvariable=self.root_var, width=12).pack(side="left", fill="x", expand=True)
        ttk.Button(top, text="Targets…", command=self.pick_targets).pack(side="left", padx=2)
        self.scan_btn = ttk.Button(top, text="Scan / Rescan", command=self.start_scan)
        if self.private:
            self.scan_btn.configure(text="Scan privately")
        self.scan_btn.pack(side="left", padx=4)
        self.pause_btn = ttk.Button(top, text="Pause", command=self.pause_scan, state="disabled")
        self.pause_btn.pack(side="left", padx=2)
        self.cancel_btn = ttk.Button(top, text="Cancel", command=self.cancel_scan, state="disabled")
        self.cancel_btn.pack(side="left")
        ttk.Button(top, text="Up", command=self.up).pack(side="left")
        self.status = tk.StringVar(value="Choose Targets to start a private search. Your saved index stays separate."
                                   if self.private else "No index. Pick a folder or drive and press Scan.")
        status_line = ttk.Label(self, textvariable=self.status, anchor="w")
        status_line.pack(fill="x", padx=8)
        status_line.bind("<Configure>", lambda event: status_line.configure(wraplength=max(1, event.width - 4)))

        metadata = ttk.Frame(self)
        metadata.pack(fill="x", padx=6, pady=2)
        self.enrich_btn = ttk.Button(metadata, text="Enrich index", command=self.enrich_index)
        if self.private:
            self.enrich_btn.configure(text="Enrich session")
        self.enrich_btn.pack(side="left")
        ttk.Button(metadata, text="Music…", command=lambda: self.open_media_review(music=True)).pack(
            side="left", padx=4)
        self.enrich_status = tk.StringVar(value="Scans automatically read media tags and covers. See AI Review for details.")
        ttk.Label(metadata, textvariable=self.enrich_status).pack(side="left", padx=8)

        search = ttk.Frame(self)
        search.pack(fill="x", padx=6)
        ttk.Button(search, text="Search", command=self.run_search).pack(side="left")
        ttk.Button(search, text="AI Review…", command=self.open_media_review).pack(side="left", padx=3)
        self.q = tk.StringVar()
        self.q.trace_add("write", self._schedule_search)
        entry = ttk.Entry(search, textvariable=self.q, width=10)
        entry.pack(side="left", padx=4, fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.run_search())
        entry.bind("<Escape>", self.stop_current_search)
        self.stop_search = ttk.Button(search, text="Stop search", state="disabled", command=self.stop_current_search)
        self.stop_search.pack(side="left", padx=2)
        self.cat = tk.StringVar(value="All")
        cb = ttk.Combobox(search, textvariable=self.cat, state="readonly", width=12,
                          values=["All"] + list(CATEGORIES) + ["Other"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self.search())
        self.crumb = tk.StringVar()
        ttk.Label(self, textvariable=self.crumb, anchor="w").pack(fill="x", padx=8)
        self.hover = tk.StringVar()
        ttk.Label(self, textvariable=self.hover, anchor="w").pack(fill="x", padx=8)

        opts = self.filter_bar = ttk.Frame(self)
        opts.pack(fill="x", padx=6, pady=2)
        groups = []
        self.color_mode = tk.StringVar(value="Type")
        self.min_size = tk.StringVar(value="Any size")
        self.min_age = tk.StringVar(value="Any age")
        for label, var, vals, w in (("Color by", self.color_mode, COLOR_MODES, 7),
                                    ("Files", self.min_size, list(SIZE_FILTERS), 10),
                                    ("Older than", self.min_age, list(AGE_FILTERS), 10)):
            group = ttk.Frame(opts)
            groups.append(group)
            ttk.Label(group, text=label).pack(side="left", padx=(6, 2))
            box = ttk.Combobox(group, textvariable=var, values=vals, state="readonly", width=w)
            box.pack(side="left")
            box.bind("<<ComboboxSelected>>", self.on_filter_change)
        for label, command in (("Reset view", self.reset_view), ("Find duplicates", self.find_dupes),
                               ("Similar images", self.find_similar)):
            groups.append(ttk.Button(opts, text=label, command=command))
        groups.append(ttk.Button(opts, text="E-book Review", command=self.ebook_review))
        opts.bind("<Configure>", lambda e: self._wrap_filters(groups, e.width))
        type_filters = self.type_filters = ttk.Frame(self)
        type_filters.pack(fill="x", padx=6, pady=2)
        type_colors = {**CAT_COLOR, "ISO": "#6f68c3"}
        self.cat_vars = {name: tk.BooleanVar(value=False) for name in type_colors}
        self.type_buttons = {
            name: tk.Checkbutton(type_filters, text=name, variable=self.cat_vars[name],
                                 indicatoron=False, takefocus=True, bg="#444444", fg="white",
                                 selectcolor=color, activebackground=color, activeforeground="white",
                                 padx=6, command=self._toggle_file_type)
            for name, color in type_colors.items()
        }
        self.iso_btn = self.type_buttons["ISO"]
        chip_row = [*self.type_buttons.values()]
        type_filters.bind("<Configure>", lambda e: self._wrap_filters(chip_row, e.width))
        self._wrap_filters(chip_row, type_filters.winfo_reqwidth())
        self.legend = ttk.Frame(self)
        self.legend.pack(fill="x", padx=6, pady=2)
        self._build_legend()

        pane = ttk.PanedWindow(self, orient="vertical")
        pane.pack(fill="both", expand=True, padx=6, pady=4)
        self.canvas = tk.Canvas(pane, bg="#1e1e1e", highlightthickness=0)
        pane.add(self.canvas, weight=3)
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Double-Button-1>", self.on_double)
        self.canvas.bind("<Button-3>", self.tile_context)
        self.canvas.bind("<Motion>", self.on_hover)
        self.canvas.bind("<MouseWheel>", self.on_wheel)

        bottom = ttk.PanedWindow(pane, orient="horizontal")
        pane.add(bottom, weight=2)
        self.tabs = ttk.Notebook(bottom)
        bottom.add(self.tabs, weight=3)

        ttk.Style(self).configure("Thumb.Treeview", rowheight=44)
        cols = ("size", "type", "path")
        self.results_tab = ttk.Frame(self.tabs)
        self.tree = ttk.Treeview(self.results_tab, columns=cols, show="tree headings", style="Thumb.Treeview")
        self.tree.heading("#0", text="Name")
        self.tree.heading("size", text="Size")
        self.tree.heading("type", text="Type")
        self.tree.heading("path", text="Folder")
        self.tree.column("#0", width=300)
        self.tree.column("size", width=90, anchor="e")
        self.tree.column("type", width=90)
        self.tree.column("path", width=500)
        self.tree.bind("<Double-1>", self.open_result)
        self.tree.bind("<<TreeviewSelect>>", self.on_result_select)
        self.tree.bind("<Button-3>", self.result_context)
        self.tree.bind("<Escape>", self.stop_current_search)
        self.tree.bind("<Delete>", lambda _: self.recycle_selected([self._result_rows[iid].path
                       for iid in self.tree.selection() if iid in self._result_rows])
                       if sys.platform == "win32" and self.tree.selection() else None)
        self._add_tree_tab(self.results_tab, self.tree, "Results")

        folder_tab = ttk.Frame(self.tabs)
        self.ftree = ttk.Treeview(folder_tab, columns=("size", "pct", "count", "modified", "bar"), show="tree headings")
        for col, text, width, anchor in (("#0", "Folder", 300, "w"), ("size", "Size", 90, "e"),
                                         ("pct", "% of parent", 80, "e"), ("count", "Files", 70, "e"),
                                         ("modified", "Last modified", 146, "w"), ("bar", "Usage", 140, "w")):
            self.ftree.heading(col, text=text, command=lambda key=col: self.sort_folders(key))
            self.ftree.column(col, width=width, anchor=anchor)
        self.ftree.bind("<<TreeviewOpen>>", self.open_folder_node)
        self.ftree.bind("<Double-1>", self.goto_folder)
        self.ftree.bind("<Button-3>", self.folder_context)
        self._add_tree_tab(folder_tab, self.ftree, "Folders")

        types_tab = ttk.Frame(self.tabs)
        self.ttree = ttk.Treeview(types_tab, columns=("cat", "count", "size", "pct"), show="tree headings")
        for col, text, width, anchor in (("#0", "Extension", 120, "w"), ("cat", "Category", 100, "w"),
                                         ("count", "Files", 90, "e"), ("size", "Size", 100, "e"),
                                         ("pct", "%", 70, "e")):
            self.ttree.heading(col, text=text)
            self.ttree.column(col, width=width, anchor=anchor)
        self.ttree.bind("<Double-1>", self.pick_type)
        self._add_tree_tab(types_tab, self.ttree, "Types")
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self.refresh_types())

        pv = ttk.Frame(bottom, width=320)
        bottom.add(pv, weight=1)
        self.pv_img = ttk.Label(pv, anchor="center")
        self.pv_img.pack(fill="x", pady=4)
        self.pv_info = ttk.Label(pv, wraplength=300, justify="left")
        self.pv_info.pack(fill="x", padx=4)
        self.pv_text = tk.Text(pv, height=8, width=36, wrap="word", state="disabled", font=("Consolas", 9))
        self.pv_text.pack(fill="both", expand=True, padx=4, pady=4)

    @staticmethod
    def _wrap_filters(groups, width):
        row = col = used = 0
        for group in groups:
            needed = group.winfo_reqwidth() + 8
            if col and used + needed > width:
                row, col, used = row + 1, 0, 0
            if group.grid_info().get("row") != row or group.grid_info().get("column") != col:
                group.grid(row=row, column=col, sticky="w", padx=4, pady=2)
            col, used = col + 1, used + needed

    def _add_tree_tab(self, frame, tree, title):
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        vertical = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tabs.add(frame, text=title)

    # ---- index / scan ----
    def load_index(self, *, restore_settings=True, focus_path=None, preserve_zoom=False, operation=None):
        if not has_index(self.db):
            return
        row = self.db.execute("SELECT root, scanned FROM meta").fetchone()
        top = self.db.execute("SELECT id, name FROM dirs WHERE parent=0").fetchone()
        if not top:
            return
        config, skipped, links, backends = scan_details(self.db)
        if restore_settings:
            self.set_targets(config["roots"])
            self.scan_filters = ScanFilter(**config["filters"])
            self.backend.set(config["backend"])
        self.stack = [top]
        if focus_path and is_current(self.db):
            focus = self.db.execute("SELECT id FROM dirs WHERE path=?", (focus_path,)).fetchone()
            if focus:
                self.stack = self._stack_for(focus[0])
            else:
                preserve_zoom = False
        self._paths = None
        self._cc.clear()
        self._owners.clear()
        if is_current(self.db):
            n = self.db.execute("SELECT file_count FROM dirs WHERE id=?", (top[0],)).fetchone()[0]
        else:
            n = self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        self._search_file_count = n
        summary = self._index_stamp(row[1], skipped) + f" • {n:,} files"
        if self._stale_source:
            summary = f"{self._stale_source} • {summary}"
        if operation:
            summary = f"{operation} • {summary}"
        if operation or skipped or links:
            summary += f" • {skipped:,} unreadable, {links:,} links skipped"
        if backends:
            summary += " • " + ", ".join(sorted(set(backends.values())))
        self.status.set(summary)
        self.fill_folders()
        self.reset_view(preserve_zoom=preserve_zoom)
        self.search()

    def stop_enrichment(self):
        if self.enricher:
            self.enricher.cancel()
        if self._enrich_timer:
            self.after_cancel(self._enrich_timer)
            self._enrich_timer = None

    def enrich_index(self, *, music_only=False, selection=None, queries=None, repeat_art=False):
        if self.enricher and self.enricher.is_alive():
            self.enricher.cancel()
            self.enrich_status.set("Stopping metadata work…")
            return
        if not self.stack or not is_current(self.db):
            self.enrich_status.set("Scan a folder first.")
            return
        if self.scanner or getattr(self, "_moving_media", False):
            self.enrich_status.set("Wait for the current scan or move to finish.")
            return
        from enrichment import Enricher
        self.enricher = Enricher(self.db_path, music_only=music_only, selection=selection,
                                 queries=queries, repeat_art=repeat_art)
        self.enricher.start()
        self._watch_enrichment()

    def _watch_enrichment(self):
        self._enrich_timer = None
        worker = self.enricher
        self.enrich_status.set(worker.status)
        if worker.is_alive():
            self.enrich_btn.configure(text="Stop metadata")
            self._enrich_timer = self.after(300, self._watch_enrichment)
        else:
            self.enrich_btn.configure(text="Enrich session" if self.private else "Enrich index")
            pane = getattr(self, "_media_review", None)
            if pane and pane.winfo_exists():
                if not pane.idle or pane.grab_current():
                    self._enrich_timer = self.after(400, self._watch_enrichment)
                else:
                    pane.enrichment_finished(worker.status)

    def start_scan(self, incremental=True, *, changed=(), config=None, scheduled=False, journal_only=False):
        if self.private and (scheduled or journal_only):
            return
        if getattr(self, "_moving_media", False):
            self.status.set("Finish the current move before scanning.")
            self.arm_schedule()
            return
        if self.scanner:
            return
        if journal_only and self.enricher and self.enricher.is_alive():
            self.arm_journal()
            return
        try:
            targets = config["roots"] if config is not None else self.read_targets()
            filters = ScanFilter(**config["filters"]) if config is not None else self.scan_filters
            backend = config["backend"] if config is not None else self.backend.get()
            scanner = Scanner(targets, db_path=self.db_path, filters=filters, incremental=incremental,
                              changed=changed, backend=backend, journal_only=journal_only, enrich="background")
        except ValueError as exc:
            if journal_only:
                self.follow_journal.set(False)
            messagebox.showerror("Spacefinder", str(exc))
            self.arm_schedule()
            return
        self.stop_enrichment()
        self.enrich_btn.configure(text="Enrich index", state="disabled")
        self.scanner = scanner
        self._scan_label = ("Live NTFS update" if journal_only else "Scheduled scan" if scheduled else
                            "Folder refresh" if changed else "Rescan" if incremental and self.stack else "Full scan")
        self._scan_scheduled = scheduled
        self._scan_index = self._retained_index()
        self.scan_btn.state(["disabled"])
        self.pause_btn.configure(text="Pause", state="normal")
        self.cancel_btn.state(["!disabled"])
        focus = self._dir_path(self.stack[-1][0]) if (changed or journal_only) and self.stack else None
        before = os.path.abspath(self.db_path) + ".scheduled" if scheduled and has_index(self.db) else None

        def work():
            if before:
                try:
                    with closing(connect(self.db_path)) as db:
                        save_snapshot(db, before)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    scanner.error = exc
                    scanner.done = True
                    return
            scanner.run()

        threading.Thread(target=work, daemon=True).start()
        self._t0 = time.time()
        self._poll(focus, before)

    @staticmethod
    def _index_stamp(scanned, skipped):
        label = "Partial index" if skipped else "Last refresh"
        return f"{label}: {display_date(scanned)}"

    def _retained_index(self):
        if not has_index(self.db):
            return "No previous index"
        scanned = self.db.execute("SELECT scanned FROM meta").fetchone()[0]
        stamp = self._index_stamp(scanned, scan_details(self.db)[1])
        return f"{self._stale_source} • {stamp}" if self._stale_source else stamp

    def _scan_summary(self, s):
        return (f"{self._scan_label} • {s.files:,} files • {s.dirs:,} folders • "
                f"{s.skipped:,} unreadable • {s.links:,} links skipped")

    def _show_progress(self, s):
        if s.cancel:
            state = "Canceling"
        elif s.paused:
            state = "Paused" if s.waiting.is_set() else "Pausing"
        else:
            state = "Updating" if s.journal_only else "Scanning"
        self.status.set(f"{state} • {self._scan_summary(s)} • {time.time() - self._t0:.0f}s • {self._scan_index}")

    def _poll(self, focus=None, before=None):
        s = self.scanner
        if not s.done:
            if s.enricher and not s.journal_only:
                self.enrich_status.set(s.enricher.status)
            if not s.journal_only or s.dirs or s.paused or s.cancel:
                self._show_progress(s)
            self.after(200, self._poll, focus, before)
            return
        self.scanner = None
        self.enrich_btn.state(["!disabled"])
        self.scan_btn.state(["!disabled"])
        self.pause_btn.configure(text="Pause", state="disabled")
        self.cancel_btn.state(["disabled"])
        if s.error:
            label = "Live NTFS updates stopped" if s.journal_only else "Scan failed"
            if s.journal_only:
                self.follow_journal.set(False)
            if s.skipped and self.stack:
                self._stale_source = (f"Stale • target unavailable or changed: {s.unavailable_root}"
                                      if s.unavailable_root else "Stale • incomplete scan")
            self.status.set(f"{label} • {self._scan_summary(s)} • {self._retained_index()}")
            if not self._scan_scheduled:
                messagebox.showerror("Live NTFS updates" if s.journal_only else "Spacefinder", str(s.error), parent=self)
        elif s.cancelled:
            label = "Live NTFS updates stopped" if s.journal_only else "Scan canceled"
            self.status.set(f"{label} • {self._scan_summary(s)} • {self._retained_index()}")
        elif s.journal_only:
            if s.dirs:
                current_focus = self._dir_path(self.stack[-1][0]) if self.stack else None
                self.load_index(restore_settings=False, focus_path=current_focus,
                                preserve_zoom=bool(current_focus) or not focus, operation=self._scan_label)
            elif self.status.get().startswith(("Pausing", "Paused", "Updating")):
                self.status.set("Live NTFS updates idle • " + self._retained_index())
        else:
            if not s.changed:
                self._stale_source = ""
            self.load_index(focus_path=focus, operation=self._scan_label)
            if s.warnings and s.backend == "mft":
                messagebox.showinfo("Spacefinder", "Used the directory crawler.\n\n"
                                    + "\n".join(f"{path}  {error}" for path, error in s.warnings.items()))
            if before:
                self.compare_with(before)
        if s.enricher and not s.error and not s.cancelled and (s.dirs or not s.journal_only):
            self.enricher = s.enricher
            self._watch_enrichment()
        elif not s.journal_only:
            self.enrich_status.set("Metadata stopped. Previous results retained.")
        self.arm_schedule()
        self.arm_journal()

    def pause_scan(self):
        if self.scanner and not self.scanner.done:
            if self.scanner.paused:
                self.scanner.resume()
            else:
                self.scanner.pause()
            self.pause_btn.configure(text="Resume" if self.scanner.paused else "Pause")
            self._show_progress(self.scanner)

    def cancel_scan(self):
        if self.scanner and not self.scanner.done:
            if self.scanner.journal_only:
                self.follow_journal.set(False)
            self.scanner.stop()
            self.pause_btn.state(["disabled"])
            self.cancel_btn.state(["disabled"])
            self._show_progress(self.scanner)

    def open_private(self):
        # A separate interpreter isolates workers, Tk callbacks, caches and the
        # lifetime of the in-memory database. Do not pass a path or search term.
        args = [sys.executable]
        if not getattr(sys, "frozen", False):
            entry = getattr(__loader__, "archive", __file__)
            args.extend(["-B", os.path.abspath(entry)])
        try:
            subprocess.Popen([*args, "--private"], close_fds=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:
            messagebox.showerror("Private window", "Could not open a private window.", parent=self)

    def close(self):
        if getattr(self, "_moving_media", False):
            self.status.set("A move is in progress. Use Stop in AI Review, then wait for the index update.")
            return
        self.cancel_scan()
        self.stop_enrichment()
        if self.scanner and self.scanner.enricher:
            self.scanner.enricher.cancel()
        self.cancel_search()
        self.thumbs.close()
        self.db.close()
        if self.private:
            session_store.end(self.db_path)
        self.destroy()

    # ---- treemap ----
    def reset_view(self, *, preserve_zoom=False):
        if not preserve_zoom:
            self.zoom, self.ox, self.oy = 1.0, 0.0, 0.0
        self.update_category_totals()
        self.redraw()
        self.after(30, self.refresh_types)

    def up(self):
        if len(self.stack) > 1:
            self.stack.pop()
            self.reset_view()
            if self._type_scope:
                self.search()

    def _debounce_redraw(self):
        if self._redraw_job:
            self.after_cancel(self._redraw_job)
        self._redraw_job = self.after(120, self.redraw)

    def _build_legend(self):
        for w in self.legend.winfo_children():
            w.destroy()
        mode = self.color_mode.get()
        self._legend_state = (mode, len(self._owners))
        if mode == "Type":
            return  # File-type buttons remain visible in all color modes.
        if mode == "Age":
            for (_, color), text in zip(AGE_COLORS, AGE_LABELS):
                tk.Label(self.legend, text=text, bg=color, fg="white", padx=6).pack(side="left", padx=1)
        else:
            for owner in sorted(self._owners):
                tk.Label(self.legend, text=owner, bg=owner_color(owner), fg="white", padx=6).pack(side="left", padx=1)

    def update_category_totals(self):
        if not self.stack:
            return
        self._category_totals = dict(self.db.execute(
            "WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN sub ON d.parent=sub.id) "
            "SELECT cat, SUM(size) FROM files WHERE dir IN (SELECT id FROM sub) GROUP BY cat",
            (self.stack[-1][0],)))
        if self.color_mode.get() == "Type":
            self._build_legend()

    def on_filter_change(self, *_):
        self._cc.clear()
        if self._legend_state[0] != self.color_mode.get():
            self._build_legend()
        self.redraw()
        if self._type_scope:
            self.search()

    def redraw(self):
        c = self.canvas
        c.delete("all")
        self.tiles.clear()
        self._gen += 1
        if not self.stack:
            return
        self.crumb.set(" > ".join(n for _, n in self.stack))
        self._vw, self._vh = max(c.winfo_width(), 50), max(c.winfo_height(), 50)
        self._layout(self.stack[-1], self.ox, self.oy, self._vw * self.zoom, self._vh * self.zoom, 0)
        if self.color_mode.get() == "Owner" and self._legend_state != ("Owner", len(self._owners)):
            self._build_legend()

    def _children(self, did, nfiles):
        key = (did, nfiles)
        items = self._cc.get(key)
        if items is not None:
            return items
        days = AGE_FILTERS[self.min_age.get()]
        sql = "SELECT name, cat, size, mtime FROM files f WHERE dir=? AND size>0 AND size>=? AND mtime<=?"
        args = [did, SIZE_FILTERS[self.min_size.get()], time.time() - days * 86400 if days else 1e18]
        type_sql, type_args = file_type_where(self.selected_types())
        if type_sql:
            sql += " AND " + type_sql
            args += type_args
        sql += " ORDER BY size DESC LIMIT ?"
        args.append(nfiles)
        items = [(s, ("dir", d, n)) for d, n, s in
                 self.db.execute("SELECT id, name, size FROM dirs WHERE parent=? AND size>0", (did,))]
        items += [(s, ("file", cat, n, m)) for n, cat, s, m in self.db.execute(sql, args)]
        items.sort(key=lambda t: -t[0])
        self._cc[key] = items
        return items

    def _file_color(self, p, parent, mode):
        if mode == "Age":
            return age_color(p[3])
        if mode == "Owner":
            owner = features.get_owner(os.path.join(self._dir_path(parent[0]), p[2]))
            self._owners.add(owner)
            return owner_color(owner)
        return CAT_COLOR.get(p[1], CAT_COLOR["Other"])

    def _tile_thumb(self, parent, p, rx, ry, rw, rh):
        side = min(rw, rh) - 4
        bucket = max(b for b in (64, 128, 256, 512) if b <= max(side, 64))
        path = os.path.join(self._dir_path(parent[0]), p[2])
        gen, cx, cy = self._gen, rx + rw / 2, ry + rh / 2

        def put(img):
            if gen == self._gen:
                self.canvas.create_image(cx, cy, image=img)

        img = self.thumbs.get(path, bucket, put)
        if img:
            put(img)

    def _layout(self, parent, x, y, w, h, depth):
        c = self.canvas
        items = self._children(parent[0], MAX_FILE_TILES if depth == 0 else 40)
        sizes = {id(p): s for s, p in items}
        maxdepth = 1 if self.zoom < 2 else 3
        mode = self.color_mode.get()
        for p, rx, ry, rw, rh in squarify(items, x, y, w, h):
            if rx > self._vw or ry > self._vh or rx + rw < 0 or ry + rh < 0 or rw * rh < 6:
                continue
            size = sizes[id(p)]
            if p[0] == "dir":
                hue = (zlib.crc32(p[2].encode("utf-8", "replace")) % 360) / 360
                r, g, b = colorsys.hsv_to_rgb(hue, 0.35, 0.45 if depth == 0 else 0.6)
                fill = "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))
            else:
                fill = self._file_color(p, parent, mode)
            tid = c.create_rectangle(rx, ry, rx + rw, ry + rh, fill=fill, outline="#1e1e1e")
            self.tiles[tid] = (p, size, parent)
            if p[0] == "dir" and depth < maxdepth and rw > 80 and rh > 50:
                c.create_text(rx + 4, ry + 2, text=f"{p[2]}  {human(size)}", anchor="nw",
                              fill="white", width=rw - 8, font=("Segoe UI", 8, "bold"))
                self._layout((p[1], p[2]), rx + 2, ry + 18, rw - 4, rh - 20, depth + 1)
            elif rw > 60 and rh > 24:
                if p[0] == "file" and p[1] in ("Pictures", "Videos") and min(rw, rh) >= 68:
                    self._tile_thumb(parent, p, rx, ry, rw, rh)
                c.create_text(rx + 4, ry + 3, text=f"{p[2]}\n{human(size)}", anchor="nw",
                              fill="white", width=rw - 8, font=("Segoe UI", 8))

    def _tile_at(self, e):
        for it in reversed(self.canvas.find_overlapping(e.x, e.y, e.x, e.y)):
            if it in self.tiles:
                return self.tiles[it]
        return None

    def on_hover(self, e):
        t = self._tile_at(e)
        if t:
            p, s, parent = t
            self.hover.set(f"{os.path.join(self._dir_path(parent[0]), p[2])}   ({human(s)})")

    def on_press(self, e):
        self._press = (e.x, e.y, e.x, e.y, False)

    def on_drag(self, e):
        if not self._press:
            return
        sx, sy, lx, ly, moved = self._press
        if not moved and abs(e.x - sx) + abs(e.y - sy) < 5:
            return
        if self.zoom > 1:
            self.canvas.move("all", e.x - lx, e.y - ly)
            self.ox += e.x - lx
            self.oy += e.y - ly
        self._press = (sx, sy, e.x, e.y, True)

    def on_release(self, e):
        press, self._press = self._press, None
        if not press:
            return
        if press[4]:
            if self.zoom > 1:
                self._clamp()
                self.redraw()
        else:
            self.on_click(e)

    def _clamp(self):
        self.ox = min(0.0, max(self._vw - self._vw * self.zoom, self.ox))
        self.oy = min(0.0, max(self._vh - self._vh * self.zoom, self.oy))

    def on_wheel(self, e):
        nz = min(64.0, max(1.0, self.zoom * (1.25 if e.delta > 0 else 0.8)))
        if nz == self.zoom:
            return
        u = (e.x - self.ox) / (self._vw * self.zoom)
        v = (e.y - self.oy) / (self._vh * self.zoom)
        self.zoom = nz
        self.ox = e.x - u * self._vw * nz
        self.oy = e.y - v * self._vh * nz
        self._clamp()
        self.redraw()

    def on_click(self, e):
        t = self._tile_at(e)
        if not t:
            return
        p, _, parent = t
        if p[0] == "dir":
            self.jump(p[1])
        else:
            self.show_preview(os.path.join(self._dir_path(parent[0]), p[2]), p[1])

    def on_double(self, e):
        t = self._tile_at(e)
        if t and t[0][0] == "file":
            self.reveal(self._dir_path(t[2][0]), t[0][2])

    def _dir_path(self, did):
        if self._paths is None:
            self._paths = features.DirPaths(self.db)
        return self._paths.path(did)

    def _stack_for(self, did):
        chain = []
        while did > 0:
            row = self.db.execute("SELECT parent, name FROM dirs WHERE id=?", (did,)).fetchone()
            if not row:
                break
            chain.append((did, row[1]))
            did = row[0]
        return chain[::-1]

    # ---- folders / types tabs ----
    def fill_folders(self):
        self.ftree.delete(*self.ftree.get_children())
        self._folder_values.clear()
        if self.stack:
            did, name = self.stack[0]
            fields = "size,file_count,mtime" if is_current(self.db) else "size,0,0"
            size, count, mtime = self.db.execute(f"SELECT {fields} FROM dirs WHERE id=?", (did,)).fetchone()
            iid = self._add_folder_row("", did, name, size, size, count, mtime)
            self.ftree.item(iid, open=True)
            self.open_folder_node(None, iid)

    def _add_folder_row(self, parent, did, name, size, psize, count, mtime):
        pct = size * 100 / psize if psize else 0
        iid = self.ftree.insert(parent, "end", iid=str(did), text=name, values=(
            human(size), f"{pct:.1f}%", f"{count:,}" if is_current(self.db) else "",
            display_date(mtime), "█" * max(1, int(pct / 4)) if size else ""
        ))
        self._folder_values[iid] = {"#0": name.casefold(), "size": size, "pct": pct, "count": count,
                                    "modified": mtime, "bar": pct}
        if self.db.execute("SELECT 1 FROM dirs WHERE parent=? LIMIT 1", (did,)).fetchone():
            self.ftree.insert(iid, "end", iid=f"{did}.x", text="")
        return iid

    def open_folder_node(self, _, iid=None):
        iid = iid or self.ftree.focus()
        kids = self.ftree.get_children(iid)
        if len(kids) == 1 and kids[0].endswith(".x"):
            self.ftree.delete(kids[0])
            psize = self._folder_values[iid]["size"]
            fields = "file_count,mtime" if is_current(self.db) else "0,0"
            for d, n, size, count, mtime in self.db.execute(
                    f"SELECT id,name,size,{fields} FROM dirs WHERE parent=? ORDER BY size DESC", (int(iid),)):
                self._add_folder_row(iid, d, n, size, psize, count, mtime)
            self.sort_folder_children(iid)

    def sort_folders(self, key):
        previous, desc = self._folder_sort
        self._folder_sort = key, not desc if key == previous else key != "#0"
        self.sort_folder_children("")

    def sort_folder_children(self, parent):
        children = self.ftree.get_children(parent)
        if not children or children[0].endswith(".x"):
            return
        key, reverse = self._folder_sort
        children = sorted(children, key=lambda iid: self._folder_values[iid][key], reverse=reverse)
        self.ftree.set_children(parent, *children)
        for iid in children:
            self.sort_folder_children(iid)

    def goto_folder(self, e):
        iid = self.ftree.identify_row(e.y)
        if iid and not iid.endswith(".x"):
            self.jump(int(iid))

    def jump(self, did):
        chain = self._stack_for(did)
        if chain:
            self.stack = chain
            self.reset_view()
            if self._type_scope:
                self.search()

    def folder_context(self, e):
        iid = self.ftree.identify_row(e.y)
        command = (lambda: self.jump(int(iid))) if iid and not iid.endswith(".x") else None
        self.tree_context(e, self.ftree, lambda item: "" if item.endswith(".x") else self._dir_path(int(item)),
                          command)

    def result_context(self, e):
        iid = self.tree.identify_row(e.y)
        row = self._result_rows.get(iid)
        if row:
            self.tree_context(e, self.tree, lambda item: self._result_rows[item].path,
                              lambda: self.jump(row.directory))

    def tile_context(self, e):
        tile = self._tile_at(e)
        if not tile:
            return
        payload, _, parent = tile
        if payload[0] == "dir":
            path = self._dir_path(payload[1])
            self.context_menu(e, [path], lambda: self.jump(payload[1]))
        else:
            path = os.path.join(self._dir_path(parent[0]), payload[2])
            self.context_menu(e, [path], lambda: self.jump(parent[0]))

    def refresh_types(self):
        if not self.stack or self.tabs.index("current") != 2:
            return
        self.ttree.delete(*self.ttree.get_children())
        rows = self.db.execute(
            "WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN sub ON d.parent=sub.id) "
            "SELECT ext, cat, COUNT(*), SUM(size) FROM files WHERE dir IN (SELECT id FROM sub) "
            "GROUP BY ext ORDER BY 4 DESC LIMIT 300", (self.stack[-1][0],)).fetchall()
        total = sum(self._category_totals.values()) or 1
        for ext, cat, count, size in rows:
            self.ttree.insert("", "end", text=f".{ext}" if ext else "(none)",
                              values=(cat, f"{count:,}", human(size), f"{size * 100 / total:.1f}%"))

    def pick_type(self, e):
        iid = self.ttree.identify_row(e.y)
        text = self.ttree.item(iid)["text"] if iid else ""
        if text.startswith(".") or text == "(none)":
            self._clear_file_types()
            self.q.set("")
            self._extension = text[1:] if text.startswith(".") else ""
            self.cat.set("All")
            self.search()
            self.tabs.select(self.results_tab)

    # ---- preview ----
    def on_result_select(self, _):
        sel = self.tree.selection()
        if sel:
            row = self._result_rows.get(sel[0])
            if row:
                self.show_preview(row.path, row.category)

    def show_preview(self, path, cat):
        self._pv_path = path
        self.pv_img.config(image="")
        self.pv_img.image = None
        try:
            st = os.stat(io_path(path))
        except OSError:
            self.pv_info.config(text=f"{path}\n(file not found; rescan to refresh)")
            self._set_text("")
            return
        info = (f"{os.path.basename(path)}\n{human(st.st_size)}  |  "
                f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(st.st_mtime))}\n{os.path.dirname(path)}")
        if cat == "Videos":
            dur = features.video_duration(path)
            info += f"\nDuration: {dur}" if dur else "" if features.FFPROBE else "\n(install ffmpeg for video info and thumbnails)"
        elif cat == "Pictures" and features.Image is None:
            info += "\n(pip install pillow for image previews)"
        self.pv_info.config(text=info)
        self._set_text(features.read_text(path) or "")
        if cat in ("Pictures", "Videos"):
            img = self.thumbs.get(path, 256, lambda im, p=path: self._set_pv_image(p, im))
            if img:
                self._set_pv_image(path, img)

    def _set_pv_image(self, path, img):
        if path == self._pv_path:
            self.pv_img.config(image=img)
            self.pv_img.image = img

    def _set_text(self, text):
        self.pv_text.config(state="normal")
        self.pv_text.delete("1.0", "end")
        self.pv_text.insert("1.0", text)
        self.pv_text.config(state="disabled")

    # ---- finders ----
    def find_dupes(self):
        if not self.stack:
            messagebox.showinfo("Spacefinder", "Scan a drive first.")
            return
        features.FinderWindow(self, "Duplicate files",
                              lambda prog, cancel: features.find_duplicates(lambda: connect(self.db_path), prog, cancel), self.reveal)

    def find_similar(self):
        if features.Image is None:
            messagebox.showinfo("Spacefinder", "Similar-image search needs Pillow:  pip install pillow")
            return
        if not self.stack:
            messagebox.showinfo("Spacefinder", "Scan a drive first.")
            return
        features.FinderWindow(self, "Similar images",
                              lambda prog, cancel: features.find_similar_images(lambda: connect(self.db_path), prog, cancel),
                              self.reveal, thumbs=self.thumbs)

    # ---- search ----
    def open_media_review(self, *, music=False):
        if self.scanner:
            self.status.set("Wait for the scan to finish before opening AI Review.")
            return
        pane = getattr(self, "_media_review", None)
        if pane is not None and pane.winfo_exists():
            pane.deiconify()
            pane.lift()
            if pane.idle:
                pane.use_search(music=music)
            return
        if not self.stack or not is_current(self.db):
            messagebox.showinfo("AI Review", "Complete an index scan before reviewing results.", parent=self)
            return
        from review_panel import ReviewPanel
        self._media_review = ReviewPanel(self, music=music)

    def _schedule_search(self, *_):
        self._extension = None
        self.cancel_search()
        self._search_job = self.after(150, self.search)

    def stop_current_search(self, event=None):
        if self._search_worker or self._search_job:
            self.cancel_search()
            self.stop_search.configure(text="Stopped")

    def cancel_search(self):
        if self._search_job:
            self.after_cancel(self._search_job)
            self._search_job = None
        if self._search_worker:
            self._search_worker.cancelled.set()
            self._search_worker = None
            self.stop_search.state(["disabled"])

    def search_criteria(self):
        if self._type_scope and self.stack:
            # Directory IDs can be reassigned by a rebuild. The virtual root
            # of a multi-target scan has no path, so remember its exact roots.
            path = self._dir_path(self.stack[-1][0])
            folders = (path,) if path else tuple(sorted(scan_details(self.db)[0]["roots"]))
            return SearchCriteria(self.q.get(), self.cat.get(), self._extension, self.result_filters,
                                  folders, self.selected_types(), self.min_size.get(), self.min_age.get())
        return SearchCriteria(self.q.get(), self.cat.get(), self._extension, self.result_filters)

    def selected_types(self):
        return tuple(name for name, var in self.cat_vars.items() if var.get())

    def _clear_file_types(self):
        self._type_scope = False
        for var in self.cat_vars.values():
            var.set(False)
        self._cc.clear()
        self.redraw()

    def search_args(self):
        args = self.search_criteria().search_args()
        if self._type_scope and self.stack:
            days = AGE_FILTERS[self.min_age.get()]
            args.update(file_types=self.selected_types(), scope=self.stack[-1][0],
                        min_size=SIZE_FILTERS[self.min_size.get()],
                        max_mtime=time.time() - days * 86400 if days else None)
        return args

    def _toggle_file_type(self):
        if not self._type_scope:
            # Starting with the shared chips clears a saved single-type constraint.
            self.cat.set("All")
            self._extension = None
        self._type_scope = True
        self.tabs.select(self.results_tab)
        self.on_filter_change()

    def run_search(self):
        # Preserve the existing global search when no type buttons are active.
        if not self.selected_types():
            self._type_scope = False
        self.search(remember=True)
        self.tabs.select(self.results_tab)

    def restore_search(self, criteria):
        chain = []
        if criteria.folders and self.stack and is_current(self.db):
            if len(criteria.folders) == 1:
                row = self.db.execute("SELECT id FROM dirs WHERE path=?", criteria.folders).fetchone()
                if row:
                    chain = self._stack_for(row[0])
            elif tuple(sorted(scan_details(self.db)[0]["roots"])) == criteria.folders:
                chain = self.stack[:1]
        if criteria.folders and (not chain or not set(criteria.file_types) <= self.cat_vars.keys()
                                 or criteria.size_label not in SIZE_FILTERS or criteria.age_label not in AGE_FILTERS):
            messagebox.showwarning("Saved search", "The saved folder or filters are unavailable in this index. "
                                   "Your current search is unchanged.", parent=self)
            return
        if chain:
            self.stack = chain
            self._type_scope = True
            for name, var in self.cat_vars.items():
                var.set(name in criteria.file_types)
            self.min_size.set(criteria.size_label)
            self.min_age.set(criteria.age_label)
            self._cc.clear()
            self.reset_view()
        else:
            self._clear_file_types()
        self.q.set(criteria.query)
        self.cat.set(criteria.category)
        self._extension = criteria.extension
        self.result_filters = criteria.filters
        self.search(remember=True)
        self.tabs.select(self.results_tab)

    def search(self, *, remember=False):
        self.cancel_search()
        self.stop_search.configure(text="Stop search")
        if not self.stack:
            return
        selected = {self._result_rows[i].path for i in self.tree.selection() if i in self._result_rows}
        focus = self._result_rows.get(self.tree.focus())
        scroll_y, scroll_x = self.tree.yview()[0], self.tree.xview()[0]
        self.tree.delete(*self.tree.get_children())
        self._result_rows.clear()
        retained = []
        thumbs = 0
        criteria = self.search_criteria()
        args = self.search_args()

        def insert(row):
            nonlocal thumbs
            iid = self.tree.insert("", "end", text=row.name, values=(human(row.size), row.category, row.folder))
            self._result_rows[iid] = row
            if row.path in selected:
                retained.append(iid)
            if focus and focus.path == row.path and not self.tree.selection():
                self.tree.focus(iid)
            if row.category in ("Pictures", "Videos") and thumbs < 150:
                thumbs += 1
                img = self.thumbs.get(row.path, 40, lambda im, i=iid: self._set_row_image(i, im))
                if img:
                    self.tree.item(iid, image=img)

        def finish():
            # Let user interaction during a streamed search take precedence.
            if not self.tree.selection():
                self.tree.selection_set(retained)
                if not self.tree.yview()[0]:
                    self.tree.yview_moveto(scroll_y)
                self.tree.xview_moveto(scroll_x)
                if not retained and self._pv_path:
                    self._pv_path = None
                    self.pv_img.configure(image="")
                    self.pv_img.image = None
                    self.pv_info.configure(text="")
                    self._set_text("")
            if remember and not criteria.folders:
                try:
                    self.search_store.remember(criteria)
                except sqlite3.Error as exc:
                    self.status.set(f"Could not remember this search: {exc}")

        # Avoid thread startup and polling overhead for tiny indexes.
        if self._search_file_count <= SYNC_SEARCH_LIMIT:
            try:
                for row in file_rows(self.db, limit=RESULT_LIMIT, **args):
                    insert(row)
            except (ValueError, sqlite3.Error) as exc:
                self.status.set(str(exc))
                return
            finish()
            return
        worker = self._search_worker = SearchWorker(self.db_path, args)
        self.stop_search.state(["!disabled"])
        worker.start()
        self._search_job = self.after_idle(self._pump_search, worker, insert, finish)

    def _pump_search(self, worker, insert, finish):
        if self._search_worker is not worker:
            return
        self._search_job = None
        deadline = time.perf_counter() + 0.006
        while time.perf_counter() < deadline:
            try:
                row = worker.rows.get_nowait()
            except queue.Empty:
                self._search_job = self.after(2, self._pump_search, worker, insert, finish)
                return
            if row is None or isinstance(row, Exception):
                self._search_worker = None
                self.stop_search.state(["disabled"])
                if row is None:
                    finish()
                else:
                    self.status.set(str(row))
                return
            insert(row)
        self._search_job = self.after_idle(self._pump_search, worker, insert, finish)

    def _set_row_image(self, iid, img):
        if self.tree.exists(iid):
            self.tree.item(iid, image=img)

    def open_result(self, _):
        selected = self.tree.selection()
        if selected and selected[0] in self._result_rows:
            self.file_action("reveal", [self._result_rows[selected[0]].path])

    @staticmethod
    def reveal(folder, name):
        shell_action(os.path.join(folder, name), "reveal")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args == ["--private"]:
        App(private=True).mainloop()
    elif args == ["--portable"]:
        App(os.path.join(portable_directory(), "spacefinder.db")).mainloop()
    elif args in (["--ai-review"], ["--music"]):
        app = App()
        app.after(350, lambda: app.open_media_review(music=args == ["--music"]))
        app.mainloop()
    elif args:
        return cli(args)
    else:
        App().mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
