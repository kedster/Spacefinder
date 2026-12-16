"""Read-only evidence search within a single completed Context source."""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import json
import queue
import re
import sqlite3
import threading
import tkinter as tk
from tkinter import ttk

from context_catalog import APP_ID, pathkey
from context_sources import digest, NOTE_EXT


INVENTORY = {"Name", "Path", "Extension", "Size in bytes", "Modified time (ns since epoch)",
             "Extraction status"}
LIMIT = 100
EXCERPT = 600


class Unavailable(ValueError):
    pass


def reader(path):
    db = sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro",
                         uri=True, timeout=0.1)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise Unavailable()
        return db
    except Exception:
        db.close()
        raise


def current(db, alias):
    row = db.execute("""SELECT strategy,config,last_success FROM context_sources WHERE id=?
        AND state='current' AND last_success IS NOT NULL AND attempt IS NULL AND error IS NULL""",
                     (alias,)).fetchone()
    if not row or not row["last_success"]:
        raise Unavailable()
    strategy, raw, stamp = row
    config = json.loads(raw)
    if strategy not in {"folder", "vault", "relational", "mysql"} or not isinstance(config, dict):
        raise Unavailable()
    if strategy in {"folder", "vault"} and type(config.get("body")) is not bool:
        raise Unavailable()
    return strategy, config, stamp


def permitted(row, strategy, config):
    field, origin = row["field"], row["source"]
    if strategy in {"relational", "mysql"}:
        # Key columns, connection details and fields outside the selected view stay private.
        view = config["view"]
        return (field in config["columns"] and field not in config["pk"]
                and origin == f"view:{view}:{field}" and row["path"].startswith(f"rows/{view}/"))
    path, _ = pathkey(row["path"])
    if strategy == "vault":
        if (Path(path).suffix.lower() not in NOTE_EXT or any(p.startswith(".") for p in path.split("/"))
                or not any(path == x or path.startswith(x + "/") for x in config["include"])):
            return False
    if origin == "inventory":
        return field in INVENTORY
    if origin in {"provenance", "extractor status"} or row["kind"] in {"uri", "warning"}:
        return False
    return config.get("body") is True


def describe(row):
    if row["edited"]:
        return "Manual correction"
    if row["kind"].casefold() in {"derived", "inferred", "inference", "prediction"}:
        return "Inference or derived value"
    if row["source"] == "inventory":
        return "Inventory observation"
    if row["source"].startswith("view:"):
        return "Selected view observation"
    return "Extracted observation"


@dataclass(frozen=True)
class Hit:
    alias: str
    record: str
    field: str
    provenance: str
    sample: str
    fingerprint: str


def excerpt(value, query):
    match = re.search(re.escape(query), value, re.IGNORECASE)
    start = max(0, min(len(value)-EXCERPT, (match.start() if match else 0)-120))
    end = min(len(value), start + EXCERPT)
    return value[start:end], start, len(value)-end


def fingerprint(row, scope):
    return digest([scope, dict(row)])


def search(path, alias, query, cancel=None):
    query = query.strip()
    if not query or len(query) > 256:
        raise ValueError("Enter between 1 and 256 characters.")
    with closing(reader(path)) as db:
        if cancel is not None:
            db.set_progress_handler(cancel.is_set, 1000)
        db.execute("BEGIN")
        scope = current(db, alias)
        hits = []
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        for row in db.execute("SELECT * FROM active_observations WHERE root=?", ("source:"+alias,)):
            if cancel is not None and cancel.is_set():
                raise Unavailable()
            if not permitted(row, *scope[:2]):
                continue
            # Relative paths are shown only as supporting context, when both
            # the original Name and Path remain visible. Never match a hidden basename.
            if row["source"] == "inventory" and row["field"] == "Path":
                continue
            if not (pattern.search(row["field"]) or pattern.search(row["value"])):
                continue
            if len(hits) == LIMIT:
                return hits, True
            text, before, after = excerpt(row["value"], query)
            sample = ("…" if before else "") + " ".join(text.split())
            hits.append(Hit(alias, row["file_id"], row["field"], describe(row),
                            sample[:200]+("…" if after or len(sample)>200 else ""), fingerprint(row, scope)))
        return hits, False


def preview(path, hit, query):
    # Never use cached values for the evidence panel. An exclusion, correction or
    # source change between search and selection must invalidate the old match.
    with closing(reader(path)) as db:
        db.execute("BEGIN")
        scope = current(db, hit.alias)
        strategy, config, stamp = scope
        selected = None
        location = None
        name = None
        status = None
        for row in db.execute("""SELECT * FROM active_observations WHERE root=? AND file_id=?
                AND field IN (?, 'Path', 'Name', 'Extraction status')""",
                ("source:"+hit.alias, hit.record, hit.field)):
            if not permitted(row, strategy, config):
                continue
            if row["field"] == hit.field and fingerprint(row, scope) == hit.fingerprint:
                selected = row
            if row["source"] == "inventory" and not row["edited"]:
                if row["field"] == "Path" and row["path"] == row["value"]:
                    location = row["value"]
                if row["field"] == "Name":
                    name = row["value"]
                if row["field"] == "Extraction status":
                    status = row["value"]
        if selected is None:
            raise Unavailable()
        omitted = []
        if strategy in {"relational", "mysql"}:
            location = "View " + config["view"]
            omitted.append("Primary keys and unselected columns are hidden.")
        else:
            if not location or location.split("/")[-1] != name:
                location = "Relative path withheld"
            if config.get("body") is False or status == "inventory_only":
                omitted.append("File contents were not indexed.")
            elif status == "partial":
                omitted.append("Extraction was incomplete. Some content may be missing.")
            elif status != "extracted":
                omitted.append("Extraction coverage is unknown.")
        text, before, after = excerpt(selected["value"], query.strip())
        if before or after:
            omitted.append(f"Excerpt omits {before:,} characters before and {after:,} after.")
        if selected["edited"]:
            omitted.append("The original value is hidden by a correction.")
        return (f"Source • {hit.alias} ({strategy})\nRecord • {hit.record}\n"
                f"Location • {location}\nLast refresh • {stamp}\n"
                f"Field • {hit.field} ({selected['kind']})\n"
                f"Origin • {describe(selected)} · {selected['source']}\n\n"
                f"{text or '(empty value)'}\n\n" + "\n".join(omitted))


def run_search(path, alias, query, stop, events):
    # No Tk objects are passed to the worker.
    try:
        result = search(path, alias, query, stop)
    except Exception:
        result = None
    if not stop.is_set():
        events.put(result)


class EvidenceWindow(tk.Toplevel):
    def __init__(self, owner, path, alias):
        super().__init__(owner)
        self.path = Path(path)
        self.alias = alias
        self.watcher = self.job = self.stop = None
        self.hits = []
        self.title(f"Evidence · {alias}")
        self.geometry("850x580")
        self.minsize(540, 420)
        self.transient(owner)
        panel = ttk.Frame(self, padding=12)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"Search evidence in {alias}", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(panel, text="Search indexed fields and values. This view never opens the original files.",
                  wraplength=500).pack(anchor="w", pady=(3, 8))
        line = ttk.Frame(panel)
        line.pack(fill="x")
        self.submit = ttk.Button(line, text="Search", command=self.start)
        self.submit.pack(side="right", padx=(6, 0))
        self.entry = ttk.Entry(line)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", self.start)
        self.entry.focus_set()
        self.notice = ttk.Label(panel, text="Enter a word or phrase.", wraplength=500)
        self.notice.pack(fill="x", pady=6)
        panes = ttk.Panedwindow(panel, orient="vertical")
        panes.pack(fill="both", expand=True)
        top, bottom = ttk.Frame(panes), ttk.Frame(panes)
        panes.add(top, weight=2)
        panes.add(bottom, weight=3)
        self.results = ttk.Treeview(top, columns=("field", "sample", "origin"), show="headings",
                                    selectmode="browse", height=6)
        for col, label, width in (("field","Field",140), ("sample","Match",390), ("origin","Origin",205)):
            self.results.heading(col, text=label)
            self.results.column(col, width=width, minwidth=75)
        self.results.bind("<<TreeviewSelect>>", self.select)
        self.detail = tk.Text(bottom, height=10, wrap="word", font="TkDefaultFont",
                              padx=9, pady=8, state="disabled", exportselection=False)
        for parent, widget in ((top, self.results), (bottom, self.detail)):
            scroll = ttk.Scrollbar(parent, command=widget.yview)
            scroll.pack(side="right", fill="y")
            widget.configure(yscrollcommand=scroll.set)
            widget.pack(fill="both", expand=True)
        self.display("Select a match to inspect the observation.")

    def display(self, text):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")
        self.detail.yview_moveto(0)

    def reset(self, message):
        if self.stop:
            self.stop.set()
            self.stop = None
        if self.job:
            self.after_cancel(self.job)
            self.job = None
        if self.watcher is not None:
            self.watcher.close()
            self.watcher = None
        self.hits = []
        self.results.delete(*self.results.get_children())
        self.display("")
        self.submit.configure(text="Search")
        self.notice.configure(text=message)

    def destroy(self):
        self.reset("")
        super().destroy()

    def version(self):
        # SQLite data_version is comparable only on the same connection.
        info = self.path.stat()
        return info.st_dev, info.st_ino, self.watcher.execute("PRAGMA data_version").fetchone()[0]

    def valid(self):
        try:
            if self.watcher is not None and self.version() == self.baseline:
                return True
        except (OSError, sqlite3.Error):
            pass
        self.reset("The catalog changed or is unavailable. Search again.")
        return False

    def start(self, event=None):
        if self.stop:
            self.reset("Search canceled.")
            return
        self.reset("")
        self.query = self.entry.get().strip()
        if not 1 <= len(self.query) <= 256:
            self.notice.configure(text="Enter between 1 and 256 characters.")
            return
        try:
            self.watcher = reader(self.path)
            self.baseline = self.version()
        except (OSError, sqlite3.Error, ValueError):
            self.reset("The catalog is unavailable.")
            return
        self.submit.configure(text="Cancel")
        self.notice.configure(text="Searching the selected source…")
        self.events = queue.Queue()
        self.stop = threading.Event()
        threading.Thread(target=run_search, daemon=True,
                         args=(self.path, self.alias, self.query, self.stop, self.events)).start()
        self.job = self.after(40, self.poll)

    def poll(self):
        self.job = None
        if not self.valid():
            return
        if self.stop:
            try:
                result = self.events.get_nowait()
            except queue.Empty:
                self.job = self.after(60, self.poll)
                return
            self.submit.configure(text="Search")
            self.stop = None
            if result is None:
                self.reset("Evidence unavailable. Check the source and refresh it before searching again.")
                return
            self.hits, more = result
            for i, hit in enumerate(self.hits):
                self.results.insert("", "end", iid=str(i), values=(hit.field, hit.sample, hit.provenance))
            if not self.hits:
                self.reset("No matching observations in this source.")
                return
            summary = f"First {LIMIT} matches shown. Refine your search for more." if more else (
                f"{len(self.hits)} matching observation(s). Select a row to inspect it.")
            self.notice.configure(text=summary)
            self.results.selection_set("0")
            self.results.focus("0")
        self.job = self.after(400, self.poll)

    def select(self, event=None):
        selected = self.results.selection()
        if not selected or not self.valid():
            return
        try:
            text = preview(self.path, self.hits[int(selected[0])], self.query)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError):
            self.reset("This observation is unavailable. Search again.")
            return
        if self.valid():
            self.display(text)
