"""Desktop controls for scan targets, reports and file actions."""
import json
import os
import queue
import sqlite3
import session_store
import sys
import threading
import time
import tkinter as tk
from collections import Counter
from contextlib import closing
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from commands import date_arg, size_arg
from features import human
from reports import (FILE_REPORTS, REPORTS, _junk, changes, destination, display_date, export, file_rows,
                     folder_rows, has_index, read_snapshot, save_snapshot, scan_details, search_regex, volumes)
from scan_core import ScanFilter, connect, contains, has_journal_checkpoints, is_current, normalize_targets
from windows_disk import WINDOWS, available_drives, elevate, is_admin, recycle, shell_action


def vortex_status(home, receiver):
    """Compare the producer receipt with Vortex's verified graph head."""
    try:
        if any((receiver / name).exists() for name in ("REVOKED", "spacefinder.REVOKED")):
            return "Connection withdrawn"
        if (home / "failure.json").is_file():
            failure = json.loads((home / "failure.json").read_bytes())
            reason = {
                "unsupported_profile": "Unsupported metadata profile",
                "unsupported_fields": "Unsupported metadata fields",
                "unsupported_field_revision": "Unsupported field revision",
                "registration_paused": "Publication paused",
                "registration_mismatch": "Registration changed",
                "missing_category_map": "Missing category registry",
                "missing_fields": "Missing registered fields",
                "missing_or_invalid_value": "Missing or invalid field value",
                "missing_or_unapproved_fields": "Field coverage mismatch",
                "receiver_event_limit": "Snapshot exceeds the receiver event limit",
                "receiver_byte_limit": "Snapshot exceeds the receiver byte limit",
            }.get(failure.get("reason"), "Incomplete inventory or delivery")
            return reason + " · No current verified export"
        indexed = (home / "indexes.json").is_file()
        if indexed and (home / "index-failure.json").is_file():
            return "Index refresh failed · Last verified graph may be out of date"
        status = json.loads((home / ("index-status.json" if indexed else "status.json")).read_bytes())
        head = json.loads((receiver / "spacefinder.head.json").read_bytes())
        if head["state"] != "ready":
            return "Waiting for Vortex to verify the inventory"
        if head["until"] <= time.time() * 1000:
            return "The last verified graph has expired"
        proof = head["receipt"]
        if (head.get("fileSnapshot", proof["snapshot_id"]) != status["snapshotId"] or head["count"] != status["eligible"]
                or proof["applied_revision"] != proof["observed_revision"]):
            return "Waiting for Vortex to apply the new inventory"
        if indexed:
            catalogs = status["catalogs"]
            if (proof["field_registry_version"] != "spacefinder-index-v3"
                    or head.get("fileDigest", proof["graph_digest"]) != status["digest"]
                    or head.get("fileRevision", proof["applied_revision"]) != status["revision"]
                    or head["catalogs"] != catalogs or not catalogs
                    or sum(c["files"] + c["folders"] for c in catalogs.values()) != head["count"]):
                return "Waiting for Vortex to verify the indexed records"
            rows = [f"Connected · {head['count']:,} indexed records"]
            for name, c in catalogs.items():
                rows.append(f"{name} · {c['files']:,} files · {c['folders']:,} folders · {c['scanned'][:10]}")
            gaps = sum(c["skipped"] for c in catalogs.values())
            rows.append(f"{gaps:,} skipped during scanning · Disk coverage unknown")
            windows = head.get("windows")
            if windows:
                counts = windows["counts"]
                rows.append(f"Windows · {counts.get('event',0):,} events · {counts.get('alert',0):,} alerts"
                            f" · {counts.get('process',0):,} process observations (24 h)")
                rows.extend(f"{name} · {row['state']} · {row.get('last_success','no successful refresh')}"
                            for name, row in windows["coverage"].items())
            return "\n".join(rows)
        if "profile" not in status:
            return (f"Connected · {head['count']:,} installed file names · Name only\n"
                    f"Graph verified at {proof['applied_at']}")
        if (status["profile"] != "approved-metadata-v2" or status["schemaVersion"] != "2.0.0-draft"
                or proof.get("field_registry_version") != status["profile"]):
            return "Unsupported or mismatched RDF profile"
        count, fields = status["records"], status["fields"]
        if (status.get("complete") is not True or not fields or count < 1
                or status["eligible"] != count * len(fields)
                or status["pages"] != (status["eligible"] + 99) // 100
                or status["emittedByField"] != {key: count for key in fields}):
            return "Incomplete RDF field or record coverage"
        description = "Name only" if set(fields) == {"name"} else ", ".join(sorted(fields))
        return (f"Connected · {count:,} files · {head['count']:,} observations · {status['pages']:,} pages\n"
                f"{status['profile']} · {description}\nGraph verified at {proof['applied_at']}")
    except (OSError, ValueError, KeyError, TypeError):
        return "No verified RDF receipt available"


class DesktopTools:
    private = False

    def build_menus(self):
        menu = tk.Menu(self)
        self.config(menu=menu)
        scan = tk.Menu(menu, tearoff=False)
        scan.add_command(label="Choose drives and folders…", command=self.pick_targets)
        scan.add_command(label="Scan all available drives", command=self.scan_all)
        scan.add_command(label="Scan filters…", command=lambda: self.edit_filters("scan_filters"))
        scan.add_command(label="Full scan", command=lambda: self.start_scan(incremental=False))
        scan.add_command(label="Refresh this folder only", command=self.refresh_folder)
        if not self.private:
            scan.add_command(label="Schedule scans…", command=self.set_schedule)
        if WINDOWS and not self.private:
            scan.add_checkbutton(label="Live NTFS updates", variable=self.follow_journal, command=self.toggle_journal)
        scan.add_separator()
        for label, value in (("Auto", "auto"), ("Directory crawl", "crawl"), ("NTFS MFT", "mft")):
            scan.add_radiobutton(label=label, value=value, variable=self.backend)
        if WINDOWS and not self.private:
            scan.add_separator()
            scan.add_command(label="Administrator mode" if is_admin() else "Restart as administrator",
                             command=self.launch_elevated, state="disabled" if is_admin() else "normal")
        menu.add_cascade(label="Scan", menu=scan)

        sources = tk.Menu(menu, tearoff=False)
        sources.add_command(label="Manage sources…", command=self.manage_sources)
        sources.add_command(label="Export and replay…", command=lambda: self.manage_sources(export=True))
        if not self.private and WINDOWS and os.getenv("LOCALAPPDATA"):
            folder = Path(os.environ["LOCALAPPDATA"]) / "SpaceFinder" / "Vortex"
            if (folder / "connection.json").is_file():
                sources.add_command(label="RDF connection…", command=lambda: self.vortex_connection(folder))
        if not self.private:
            menu.add_cascade(label="Sources", menu=sources)

        searches = tk.Menu(menu, tearoff=False)
        searches.add_command(label="Save current search…", command=self.save_current_search)
        for label, entries, action in (
            ("Recent searches", self.recent_search_entries, self.restore_search),
            ("Saved searches", self.search_store.saved, self.restore_search),
            ("Remove saved search", self.removable_search_entries, self.remove_saved_search),
        ):
            submenu = tk.Menu(searches, tearoff=False)
            submenu.configure(postcommand=lambda m=submenu, load=entries, run=action:
                              self.populate_search_menu(m, load, run))
            searches.add_cascade(label=label, menu=submenu)
        searches.add_separator()
        searches.add_command(label="Clear recent searches", command=self.clear_recent_searches)
        menu.add_cascade(label="Searches", menu=searches)

        reports = tk.Menu(menu, tearoff=False)
        for name in REPORTS:
            reports.add_command(label=name, command=lambda kind=name: self.open_report(kind))
        reports.add_separator()
        from office_metadata import open_metadata
        reports.add_command(label="Document metadata…", command=lambda: open_metadata(self))
        reports.add_command(label="Export files…", command=self.export_files)
        if not self.private:
            reports.add_command(label="Save snapshot…", command=self.save_index_snapshot)
        reports.add_command(label="Compare with snapshot…", command=self.compare_snapshot)
        menu.add_cascade(label="Reports", menu=reports)

        view = tk.Menu(menu, tearoff=False)
        view.add_command(label="AI Review and move…", command=self.open_media_review)
        view.add_command(label="E-book review…", command=self.ebook_review)
        if not self.private:
            view.add_command(label="Open saved review…", command=self.open_saved_review)
        view.add_command(label="Results filters…", command=lambda: self.edit_filters("result_filters"))
        view.add_command(label="File type breakdown", command=lambda: self.show_breakdown("extension"))
        view.add_command(label="Folder breakdown", command=lambda: self.show_breakdown("folder"))
        view.add_command(label="Folder columns…", command=self.choose_columns)
        view.add_checkbutton(label="Dark mode", variable=self.dark, command=self.apply_theme)
        menu.add_cascade(label="View", menu=view)

    def open_saved_review(self):
        from ebook_review import show_review
        show_review(self)

    def ebook_review(self):
        from ebook_review import show_review
        from review_analysis import current_review
        window = getattr(self, "_book_window", None)
        if window is not None and window.winfo_exists():
            window.lift()
            return
        if not has_index(self.db) or not is_current(self.db):
            messagebox.showinfo("E-book review", "Complete a scan first or use View → Open saved review…", parent=self)
            return
        if getattr(self, "_opening_books", False):
            return
        self._opening_books = True
        self.status.set("Preparing e-book review from the current index…")
        def prepare(db):
            try:
                return current_review(self.db_path)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                return exc
        def opened(result):
            self._opening_books = False
            self.status.set(self._retained_index() if hasattr(self, "_retained_index") else "Index ready")
            if isinstance(result, Exception):
                messagebox.showerror("E-book review", str(result), parent=self)
                return
            review = show_review(self, result, automatic=False)
            if review:
                self._book_window = review[0]
        self.background(prepare, opened)

    def vortex_connection(self, home):
        try:
            receiver = Path(json.loads((home / "connection.json").read_bytes())["receiver"])
            if not receiver.is_absolute() or not (receiver / "manifest.json").is_file():
                raise ValueError()
        except (OSError, TypeError, KeyError, ValueError):
            messagebox.showerror("RDF connection", "Local Vortex registration unavailable.", parent=self)
            return
        window = tk.Toplevel(self)
        window.title("SpaceFinder · RDF connection")
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Private Vortex graph", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        status = ttk.Label(panel, justify="left", wraplength=490)
        status.pack(anchor="w", pady=12)
        description = ("Indexed metadata refreshes every 4 minutes. Rescan to update the index.\n"
                       "In Vortex, try @vortex spacefinder @files, @folders, @logs or @videos.\n"
                       "Windows context · @events, @alerts, @processes, @process-history or @coverage."
                       if (home / "indexes.json").is_file() else
                       "SpaceFinder installation only · Metadata refreshes every 4 minutes.")
        ttk.Label(panel, text=description, wraplength=490).pack(anchor="w")
        line = ttk.Frame(panel)
        line.pack(fill="x", pady=(16, 0))

        def update():
            status.configure(text=vortex_status(home, receiver))
            window.after(5000, update)

        def launch():
            try:
                (receiver / "OPEN").touch(exist_ok=False)
            except FileExistsError:
                pass
            except OSError:
                messagebox.showerror("Vortex", "Could not request the private window.", parent=window)
                return
            window.destroy()

        ttk.Button(line, text="Open private Vortex", command=launch).pack(side="left")
        ttk.Button(line, text="Close", command=window.destroy).pack(side="right")
        update()

    def manage_sources(self, *, export=False):
        if self.private:
            return
        # The checkout and installed scripts have a context directory. The
        # portable archive and frozen app bundle those modules at top level.
        root = Path(__file__).resolve().parent
        if not getattr(sys, "frozen", False) and root.is_dir():
            folder = (root.parent if root.name == "native" else root) / "context"
            if not (folder / "context_sources_gui.py").is_file():
                messagebox.showerror("Sources", "The SpaceFinder source tools are missing.", parent=self)
                return
            if str(folder) not in sys.path:
                sys.path.insert(0, str(folder))
        try:
            if export:
                from export_window import open_exports
                return open_exports(self)
            from context_sources_gui import open_context_sources
            open_context_sources(self)
        except (ImportError, OSError, sqlite3.Error):
            messagebox.showerror("Sources", "SpaceFinder could not open the source manager.", parent=self)

    def populate_search_menu(self, menu, load, action):
        menu.delete(0, "end")
        try:
            entries = load()
        except (sqlite3.Error, ValueError) as exc:
            self.status.set(f"Could not open searches: {exc}")
            menu.add_command(label="Searches unavailable", state="disabled")
            return
        if not entries:
            menu.add_command(label="No searches yet", state="disabled")
        for label, criteria in entries:
            menu.add_command(label=label, command=lambda value=criteria: action(value))

    def recent_search_entries(self):
        entries = []
        for criteria in self.search_store.recent():
            query = criteria.query
            labels = [query if len(query) <= 48 else query[:47] + "…"] if query else []
            if criteria.category != "All":
                labels.append(criteria.category)
            if criteria.extension is not None:
                labels.append(f".{criteria.extension}" if criteria.extension else "No extension")
            filters = criteria.filters
            for label, values in (("Include types", filters.include_ext), ("Exclude types", filters.exclude_ext),
                                  ("Include names", filters.include_name), ("Exclude names", filters.exclude_name)):
                if values:
                    labels.append(f"{label} {', '.join(values)}")
            if filters.min_size:
                labels.append(f"At least {human(filters.min_size)}")
            if filters.max_size is not None:
                labels.append(f"At most {human(filters.max_size)}")
            if filters.modified_after is not None:
                labels.append(f"Modified after {display_date(filters.modified_after)}")
            if filters.modified_before is not None:
                labels.append(f"Modified before {display_date(filters.modified_before)}")
            label = " · ".join(labels)
            entries.append((label if len(label) <= 120 else label[:119] + "…", criteria))
        return entries

    def removable_search_entries(self):
        return [(name, name) for name, _ in self.search_store.saved()]

    def save_current_search(self):
        criteria = self.search_criteria()
        try:
            search_regex(criteria.query)
            name = simpledialog.askstring("Save search", "Search name", parent=self)
            if name is None:
                return
            if not self.search_store.save(name, criteria) and messagebox.askyesno(
                    "Replace saved search", f"Replace the saved search named {name.strip()}?", parent=self):
                self.search_store.save(name, criteria, replace=True)
        except (sqlite3.Error, ValueError) as exc:
            messagebox.showerror("Save search", str(exc), parent=self)

    def remove_saved_search(self, name):
        try:
            self.search_store.remove(name)
        except sqlite3.Error as exc:
            self.status.set(f"Could not remove saved search: {exc}")

    def clear_recent_searches(self):
        try:
            self.search_store.clear_history()
        except sqlite3.Error as exc:
            self.status.set(f"Could not clear recent searches: {exc}")

    def pick_targets(self):
        window = tk.Toplevel(self)
        window.title("Scan targets")
        window.transient(self)
        frame = ttk.Frame(window, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Select drives").pack(anchor="w")
        drives = tk.Listbox(frame, selectmode="extended", exportselection=False, height=5, width=58)
        drives.pack(fill="both", expand=True, pady=(2, 6))
        candidates = available_drives(exclude=("H:",)) if self.private else available_drives()
        current = self.read_targets()
        for index, path in enumerate(candidates):
            drives.insert("end", path)
            if path in current:
                drives.selection_set(index)
        ttk.Label(frame, text="Other folders and network paths, one per line").pack(anchor="w")
        others = tk.Text(frame, height=5, width=58)
        others.pack(fill="both", expand=True, pady=2)
        others.insert("1.0", "\n".join(path for path in current if path not in candidates))

        def add_folder():
            path = filedialog.askdirectory(parent=window)
            if path:
                if others.get("1.0", "end-1c").strip():
                    others.insert("end", "\n")
                others.insert("end", os.path.normpath(path))

        def apply():
            selected = [candidates[index] for index in drives.curselection()]
            picked = selected + [path.strip() for path in others.get("1.0", "end-1c").splitlines() if path.strip()]
            try:
                self.set_targets(normalize_targets(picked))
            except ValueError as exc:
                messagebox.showerror("Spacefinder", str(exc), parent=window)
                return
            window.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Browse…", command=add_folder).pack(side="left")
        ttk.Button(buttons, text="Apply targets", command=apply).pack(side="right")

    def scan_all(self):
        self.set_targets(available_drives(exclude=("H:",)) if self.private else available_drives())
        self.start_scan()

    def set_targets(self, paths):
        self.root_var.set(" | ".join(paths))

    def read_targets(self):
        return [target.strip() for target in self.root_var.get().split(" | ") if target.strip()]

    def edit_filters(self, attribute):
        target = getattr(self, attribute)
        window = tk.Toplevel(self)
        window.title("Scan filters" if attribute == "scan_filters" else "Results filters")
        window.transient(self)
        frame = ttk.Frame(window, padding=12)
        frame.pack()
        variables = {}
        fields = (
            ("include_ext", "Include extensions", "Comma separated"),
            ("exclude_ext", "Exclude extensions", "Comma separated"),
            ("include_name", "Include names or paths", "Comma-separated globs"),
            ("exclude_name", "Exclude names or paths", "Comma-separated globs"),
            ("min_size", "Minimum size", "Bytes or e.g. 10 MB"),
            ("max_size", "Maximum size", "Bytes or e.g. 2 GB"),
            ("modified_after", "Modified after", "YYYY-MM-DD"),
            ("modified_before", "Modified before", "YYYY-MM-DD"),
        )
        if attribute == "scan_filters":
            fields += (("exclude_dir", "Exclude directories", "Comma-separated folder globs"),)
        for row, (key, label, hint) in enumerate(fields):
            value = getattr(target, key)
            if isinstance(value, tuple):
                value = ", ".join(value)
            elif value is not None and key.startswith("modified"):
                value = display_date(value).replace(" ", "T")
            var = variables[key] = tk.StringVar(value="" if value is None or value == 0 else value)
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=2)
            ttk.Entry(frame, textvariable=var, width=31).grid(row=row, column=1, sticky="ew")
            ttk.Label(frame, text=hint).grid(row=row, column=2, sticky="w", padx=(8, 0))

        def apply():
            options = {}
            try:
                for key, var in variables.items():
                    value = var.get().strip()
                    if not value:
                        continue
                    if key.startswith(("include", "exclude")):
                        options[key] = tuple(item.strip() for item in value.split(",") if item.strip())
                    else:
                        options[key] = date_arg(value) if key.startswith("modified") else size_arg(value)
                setattr(self, attribute, ScanFilter(**options))
            except (ValueError, OverflowError) as exc:
                messagebox.showerror("Spacefinder", str(exc), parent=window)
                return
            window.destroy()
            if attribute == "result_filters":
                self.search()

        def clear():
            for var in variables.values():
                var.set("")

        buttons = ttk.Frame(frame)
        buttons.grid(row=len(variables), columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Button(buttons, text="Clear", command=clear).pack(side="left")
        ttk.Button(buttons, text="Apply", command=apply).pack(side="right")

    def refresh_folder(self):
        if not self.require_index():
            return
        path = self._dir_path(self.stack[-1][0])
        if not path:
            messagebox.showinfo("Spacefinder", "Drill into a folder to refresh it.")
            return
        config, _, _, _ = scan_details(self.db)
        self.start_scan(changed=[path], config=config)

    def launch_elevated(self):
        command = [] if getattr(sys, "frozen", False) else [os.path.abspath(sys.argv[0])]
        try:
            elevate(command + sys.argv[1:])
        except OSError as exc:
            messagebox.showerror("Spacefinder", str(exc))

    def set_schedule(self):
        minutes = simpledialog.askinteger("Scheduled scans", "Minutes between scans while Spacefinder is open. "
                                          "Enter 0 to stop scheduling.", minvalue=0, maxvalue=10080,
                                          initialvalue=self.schedule_minutes, parent=self)
        if minutes is None:
            return
        self.schedule_minutes = minutes
        if self.schedule_job is not None:
            self.after_cancel(self.schedule_job)
            self.schedule_job = None
        self.arm_schedule()

    def arm_schedule(self):
        if self.schedule_minutes and self.schedule_job is None:
            self.schedule_job = self.after(self.schedule_minutes * 60_000, self.scheduled_scan)

    def scheduled_scan(self):
        self.schedule_job = None
        if self.scanner and self.scanner.journal_only:
            self.schedule_job = self.after(250, self.scheduled_scan)
        elif self.scanner:
            self.arm_schedule()
        else:
            self.start_scan(scheduled=True)

    def toggle_journal(self):
        if not self.follow_journal.get():
            if self.journal_job is not None:
                self.after_cancel(self.journal_job)
                self.journal_job = None
            if self.scanner and self.scanner.journal_only:
                self.cancel_scan()
            return
        if not has_journal_checkpoints(self.db):
            self.follow_journal.set(False)
            messagebox.showinfo("Live NTFS updates", "First scan a local NTFS drive root in NTFS MFT mode as administrator.",
                                parent=self)
            return
        self.arm_journal()

    def arm_journal(self):
        if self.follow_journal.get() and self.journal_job is None and self.scanner is None:
            self.journal_job = self.after(5000, self.poll_journal)

    def poll_journal(self):
        self.journal_job = None
        if not self.follow_journal.get() or self.scanner:
            return
        if not has_journal_checkpoints(self.db):
            self.follow_journal.set(False)
            self.status.set("Live NTFS updates stopped. Run an NTFS MFT scan to resume.")
            return
        config, _, _, _ = scan_details(self.db)
        self.start_scan(config=config, journal_only=True)

    def require_index(self):
        if self.stack:
            return True
        messagebox.showinfo("Spacefinder", "Scan a drive or folder first.")
        return False

    def open_report(self, kind):
        if not self.require_index():
            return
        age = 365
        if kind == "Old files":
            age = simpledialog.askinteger(kind, "Days since last modification", initialvalue=365,
                                          minvalue=0, maxvalue=100000, parent=self)
            if age is None:
                return
        limit = 100 if kind == "Largest files" else 1000

        def query(db):
            if kind == "Volumes":
                columns = ("Volume", "Capacity", "Used", "Free", "Indexed", "Recycle Bin")
                values = []
                for path, total, used, free, indexed, recycled, items in volumes(db):
                    pct = lambda value: value * 100 / total if total else 0
                    values.append((path, human(total), f"{human(used)} ({pct(used):.1f}%)",
                                   f"{human(free)} ({pct(free):.1f}%)", human(indexed),
                                   f"{human(recycled)} / {items:,} items" if recycled is not None else "Unavailable"))
                _, skipped, links, backend = scan_details(db)
                note = (f"{skipped:,} unreadable entries • {links:,} links skipped • "
                        + ", ".join(f"{root}: {method}" for root, method in backend.items()))
                return columns, values, note
            if kind in FILE_REPORTS:
                rows = file_rows(db, report=kind, older_days=age, limit=limit,
                                 order="oldest" if kind == "Old files" else "size")
                if kind == "Cleanup candidates":
                    values = [(row.path, human(row.size), display_date(row.modified), _junk(row.name, row.path))
                              for row in rows]
                    return ("Path", "Size", "Modified", "Cleanup preset"), values, f"Up to {limit:,} files"
                values = [(row.path, human(row.size), display_date(row.modified), display_date(row.accessed))
                          for row in rows]
                return ("Path", "Size", "Modified", "Accessed"), values, f"Up to {limit:,} files"
            values = [(path, human(size), f"{count:,}" if count is not None else "", display_date(mtime))
                      for path, size, count, mtime in folder_rows(db, kind, limit)]
            note = ("Review candidates before recycling. Some applications have no matching registration."
                    if kind == "Uninstall remnants" else f"Up to {limit:,} folders")
            return ("Path", "Size", "Files", "Modified"), values, note

        self.background(query, lambda result: self.show_table(kind, *result, actions=kind != "Volumes"))

    def show_table(self, title, columns, rows, note="", *, actions=False):
        window = tk.Toplevel(self)
        window.title(title)
        window.geometry("1050x460")
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        if note:
            ttk.Label(frame, text=note, wraplength=950).pack(anchor="w", pady=(0, 6))
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True)
        tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended")
        tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(table, command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scroll.set)
        for index, key in enumerate(columns):
            width = 560 if index == 0 and key == "Path" else 135
            tree.heading(key, text=key)
            tree.column(key, width=width, anchor="w", stretch=index == 0)
        for index, values in enumerate(rows):
            tree.insert("", "end", iid=str(index), values=values)
        if actions:
            resolver = lambda iid: rows[int(iid)][0]
            tree.bind("<Button-3>", lambda event: self.tree_context(event, tree, resolver))
            tree.bind("<Double-1>", lambda event: self.file_action("reveal", [resolver(iid)])
                      if (iid := tree.identify_row(event.y)) else None)

    def show_breakdown(self, mode):
        if not self.require_index():
            return
        did = self.stack[-1][0]

        def query(db):
            if mode == "extension":
                rows = db.execute("""WITH RECURSIVE sub(id) AS (
                                     SELECT ? UNION ALL SELECT d.id FROM dirs d JOIN sub s ON d.parent=s.id)
                                     SELECT CASE WHEN ext='' THEN '(no extension)' ELSE '.' || ext END,SUM(size)
                                     FROM files WHERE dir IN (SELECT id FROM sub) GROUP BY ext
                                     ORDER BY 2 DESC LIMIT 20""", (did,))
            else:
                rows = db.execute("""SELECT name,size FROM dirs WHERE parent=?
                                     UNION ALL SELECT '(files in this folder)',COALESCE(SUM(size),0)
                                     FROM files WHERE dir=? ORDER BY 2 DESC LIMIT 20""", (did, did))
            return rows.fetchall()

        def draw(rows):
            window = tk.Toplevel(self)
            window.title(f"Space by {mode}")
            frame = ttk.Frame(window, padding=12)
            frame.pack(fill="both", expand=True)
            canvas = tk.Canvas(frame, width=680, height=max(80, len(rows) * 25 + 16),
                               background="#191c20" if self.dark.get() else "#ffffff", highlightthickness=0)
            canvas.pack()
            ink = "#e6edf3" if self.dark.get() else "#20252a"
            largest = max((size for _, size in rows), default=1) or 1
            for index, (name, size) in enumerate(rows):
                y = 20 + index * 25
                label = name if len(name) <= 28 else name[:27] + "…"
                canvas.create_text(5, y, anchor="w", text=label, fill=ink)
                width = 364 * size / largest
                canvas.create_rectangle(195, y - 7, 195 + width, y + 7, fill="#3a8fe8", outline="")
                canvas.create_text(205 + width, y, anchor="w", text=human(size), fill=ink)

        self.background(query, draw)

    def background(self, operation, done):
        result = queue.Queue(maxsize=1)

        def work():
            try:
                with closing(connect(self.db_path)) as db:
                    value = operation(db)
                result.put((None, value))
            except (OSError, ValueError, sqlite3.Error) as exc:
                result.put((exc, None))

        def poll():
            try:
                error, value = result.get_nowait()
            except queue.Empty:
                self.after(100, poll)
                return
            if error:
                messagebox.showerror("Spacefinder", str(error))
            else:
                done(value)

        threading.Thread(target=work, daemon=True).start()
        self.after(100, poll)

    def export_files(self):
        if self.require_index():
            path = filedialog.asksaveasfilename(defaultextension=".csv",
                                                filetypes=[("CSV", "*.csv"), ("HTML", "*.html"), ("XML", "*.xml")])
            if path:
                args = self.search_args()
                self.background(lambda db: export(db, path, **args),
                                lambda _: self.status.set(f"Exported results to {path}"))

    def save_index_snapshot(self):
        if self.private:
            return
        if self.require_index():
            path = filedialog.asksaveasfilename(defaultextension=".db", filetypes=[("SQLite snapshot", "*.db")])
            if path:
                self.background(lambda db: save_snapshot(db, path),
                                lambda _: self.status.set(f"Saved snapshot to {path}"))

    def compare_snapshot(self):
        if self.require_index():
            path = filedialog.askopenfilename(filetypes=[("SQLite snapshot", "*.db"), ("All files", "*")])
            if path:
                self.compare_with(path)

    def compare_with(self, path):
        def query(db):
            with closing(read_snapshot(path)) as previous:
                if not has_index(previous) or not has_index(db):
                    raise ValueError("Both the snapshot and the current index must contain a completed scan.")
                counts, rows, delta = Counter(), [], 0
                for row in changes(previous, db):
                    counts[row.status] += 1
                    delta += row.new_size - row.old_size
                    if len(rows) < 2000:
                        rows.append((row.path, row.status, human(row.old_size), human(row.new_size)))
            note = (f"{counts['Added']:,} added, {counts['Modified']:,} modified, {counts['Removed']:,} removed. "
                    f"Size change {'+' if delta >= 0 else '−'}{human(abs(delta))}.")
            if sum(counts.values()) > len(rows):
                note += " Showing the first 2,000 paths."
            return ("Path", "Change", "Previous size", "Current size"), rows, note

        self.background(query, lambda result: self.show_table("Snapshot changes", *result))

    def tree_context(self, event, tree, resolver, folder_command=None):
        iid = tree.identify_row(event.y)
        if not iid or not resolver(iid):
            return
        if iid not in tree.selection():
            tree.selection_set(iid)
        self.context_menu(event, [path for item in tree.selection() if (path := resolver(item))], folder_command)

    def context_menu(self, event, paths, folder_command=None):
        if not paths:
            return
        menu = tk.Menu(self, tearoff=False)
        if folder_command:
            menu.add_command(label="Go to folder", command=folder_command)
        if len(paths) == 1:
            menu.add_command(label="Open", command=lambda: self.file_action("open", paths))
            menu.add_command(label="Reveal in Explorer" if WINDOWS else "Reveal in file manager",
                             command=lambda: self.file_action("reveal", paths))
            menu.add_command(label="Properties", command=lambda: self.file_action("properties", paths))
        menu.add_command(label="Copy path" if len(paths) == 1 else "Copy paths",
                         command=lambda: self.file_action("copy", paths))
        if WINDOWS:
            menu.add_separator()
            menu.add_command(label="Move to Recycle Bin…", command=lambda: self.recycle_selected(paths))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def file_action(self, action, paths):
        try:
            if action == "copy":
                self.clipboard_clear()
                self.clipboard_append("\n".join(paths))
            elif action == "properties" and not WINDOWS:
                metadata = os.stat(paths[0])
                messagebox.showinfo("Properties", f"{paths[0]}\n{human(metadata.st_size)}\n"
                                    f"Modified {display_date(metadata.st_mtime)}")
            else:
                shell_action(paths[0], action)
        except OSError as exc:
            messagebox.showerror("Spacefinder", str(exc))

    def recycle_selected(self, paths):
        if not paths:
            return
        if self.scanner and not self.scanner.done:
            messagebox.showinfo("Spacefinder", "Finish or cancel the scan before recycling items.")
            return
        config, _, _, _ = scan_details(self.db)
        paths = normalize_targets(paths)
        active = os.path.realpath(self.db_path)
        roots = config["roots"]
        if any(contains(path, active) or any(contains(path, root) for root in roots)
               or not any(contains(root, path) for root in roots) for path in paths):
            messagebox.showerror("Spacefinder", "Select items below the scan roots and outside the active index.")
            return
        sample = "\n".join(paths[:8]) + ("\n…" if len(paths) > 8 else "")
        if not messagebox.askyesno("Move to Recycle Bin", f"Recycle {len(paths):,} selected item(s)?\n\n{sample}",
                                   default="no", parent=self):
            return
        try:
            completed = recycle(paths)
        except OSError as exc:
            messagebox.showerror("Spacefinder", str(exc))
            completed = False
        if self.private:
            if completed:
                session_store.forget_recycled(self.db_path, paths)
                self.load_index(restore_settings=False, operation="Updated private view")
            else:
                self.status.set("Recycle incomplete. Private results may be stale. No rescan started.")
            return
        if not completed:
            self.status.set("Recycle Bin operation incomplete. Refreshing the affected folders.")
        parents = [os.path.dirname(path) for path in paths] if is_current(self.db) else []
        self.start_scan(changed=parents, config=config)

    def choose_columns(self):
        field_names = {"size": "Size", "pct": "% of parent", "count": "Files",
                       "modified": "Last modified", "bar": "Usage bar"}
        window = tk.Toplevel(self)
        window.title("Folder columns")
        selection = set(self.ftree["displaycolumns"])
        if "#all" in selection:
            selection = set(field_names)
        for key, label in field_names.items():
            var = tk.BooleanVar(window, key in selection)

            def toggle(name=key, state=var):
                if state.get():
                    selection.add(name)
                else:
                    selection.discard(name)
                self.ftree.configure(displaycolumns=[column for column in field_names if column in selection])
                self.save_preferences()

            ttk.Checkbutton(window, text=label, variable=var, command=toggle).pack(anchor="w", padx=12, pady=2)
        ttk.Button(window, text="Done", command=window.destroy).pack(anchor="e", padx=12, pady=8)

    def load_preferences(self):
        if self.private:
            self.apply_theme(save=False)
            return
        try:
            with open(os.fspath(self.db_path) + ".settings.json", encoding="utf-8") as settings:
                prefs = json.load(settings)
            self.dark.set(prefs.get("dark") is True)
            columns = prefs.get("columns", ["#all"])
            if columns == ["#all"] or (isinstance(columns, list)
                                        and all(key in self.ftree["columns"] for key in columns)):
                self.ftree.configure(displaycolumns=columns)
        except (OSError, AttributeError, ValueError):
            pass
        self.apply_theme(save=False)

    def save_preferences(self):
        if self.private:
            return
        prefs = {"dark": self.dark.get(), "columns": list(self.ftree["displaycolumns"])}
        try:
            with destination(os.fspath(self.db_path) + ".settings.json", mode="w", encoding="utf-8") as settings:
                json.dump(prefs, settings)
        except OSError as exc:
            self.status.set(f"Could not save display preferences: {exc}")

    def apply_theme(self, *, save=True):
        style = ttk.Style(self)
        style.theme_use("clam" if self.dark.get() else self.base_theme)
        if self.dark.get():
            bg, field, fg, active = "#20242a", "#292e35", "#edf2f7", "#394451"
            style.configure(".", background=bg, foreground=fg, bordercolor=active, fieldbackground=field)
            style.configure("Treeview", background=field, fieldbackground=field, foreground=fg)
            style.configure("TCombobox", fieldbackground=field, foreground=fg, arrowcolor=fg)
            style.map("TCombobox", fieldbackground=[("readonly", field)], foreground=[("readonly", fg)])
            style.map("TButton", background=[("active", active)])
            style.map("TNotebook.Tab", background=[("selected", active)])
            self.configure(background=bg)
            self.pv_text.configure(background=field, foreground=fg, insertbackground=fg)
        else:
            system = style.lookup("TFrame", "background")
            self.configure(background=system or "#f0f0f0")
            self.pv_text.configure(background="white", foreground="black", insertbackground="black")
        style.configure("Thumb.Treeview", rowheight=44)
        if save:
            self.save_preferences()
