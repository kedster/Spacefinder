"""Desktop controls for local inventory bundles and the Name-only producer."""
import os
import queue
import threading
import tkinter as tk
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import index_bundle
from context_sources import Sources, desktop_db
from evidence_transfer import publish, verify
from transfer_registry import approve, reviewable, revoke


def open_exports(parent):
    window = getattr(parent, "_export_window", None)
    if window is None or not window.winfo_exists():
        window = parent._export_window = ExportWindow(parent)
    window.lift()
    return window


class ExportWindow(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("SpaceFinder · Export and replay")
        self.geometry("950x570")
        self.minsize(780, 460)
        self.paths = [Path(parent.db_path).resolve(), desktop_db(parent.db_path)]
        self.items = {}
        self.busy = False
        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        top = ttk.Frame(frame)
        top.pack(fill="x", pady=(0, 10))
        ttk.Label(top, text="Indexed sources", font=("Segoe UI", 15, "bold")).pack(side="left")
        for title, command in (("Add index…", self.add), ("Reload", self.reload),
                               ("Select all", lambda: self.tree.selection_set(self.tree.get_children()))):
            ttk.Button(top, text=title, command=command).pack(side="right", padx=3)
        ttk.Label(frame, text="Choose one or more rows. Export reads the index only. No files are sent.").pack(anchor="w")
        panel = ttk.Frame(frame)
        panel.pack(fill="both", expand=True, pady=8)
        self.tree = ttk.Treeview(panel, columns=("source", "type", "state", "index"), show="headings")
        for key, label, width in zip(self.tree["columns"], ("Source", "Type", "Status", "Index file"), (150,100,100,430)):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width)
        scroll = ttk.Scrollbar(panel, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(fill="both", expand=True)
        settings = ttk.Frame(frame)
        settings.pack(fill="x")
        self.fields = {}
        for field, label in (("name","Name"), ("size","Size in bytes"), ("extension","Extension"),
                             ("row","Selected view columns (JSON)")):
            flag = self.fields[field] = tk.BooleanVar(self, True)
            ttk.Checkbutton(settings, text=label, variable=flag).pack(side="left", padx=(0, 12))
        dest = ttk.Frame(frame)
        dest.pack(fill="x", pady=10)
        ttk.Label(dest, text="Destination").pack(side="left")
        self.folder = ttk.Entry(dest)
        self.folder.insert(0, str(self.paths[0].parent / "SpaceFinder exports"))
        self.folder.pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(dest, text="Browse…", command=self.choose_folder).pack(side="left")
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        self.actions = []
        for title, command in (("Export full", self.full), ("Export changes", lambda:self.full(True)),
                               ("Replay file…", self.replay), ("Name-only V1…", self.v1),
                               ("Open folder", self.open_folder)):
            button = ttk.Button(actions, text=title, command=command)
            button.pack(side="left", padx=(0, 5))
            self.actions.append(button)
        self.notice = ttk.Label(frame, wraplength=730, justify="left")
        self.notice.pack(fill="x", pady=10)
        self.reload()

    def add(self):
        for name in filedialog.askopenfilenames(parent=self, title="Add completed native or Context indexes",
                                               filetypes=[("SQLite indexes","*.db *.sqlite *.sqlite3"),("All files","*.*")]):
            path = Path(name).resolve()
            if path not in self.paths:
                self.paths.append(path)
        self.reload()

    def reload(self):
        selected = set(self.selection())
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        errors = []
        for path in self.paths:
            if not path.is_file() and path == self.paths[1]:
                continue
            try:
                for name, strategy, state in index_bundle.discover(path):
                    row = self.tree.insert("", "end", values=(name or path.stem, strategy, state, str(path)))
                    self.items[row] = (path, name)
                    if (path, name) in selected or (not selected and state == "current"):
                        self.tree.selection_add(row)
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")
        self.notice.configure(text=" • ".join(errors) or
                              "Export full first. After a refresh, export changes to the same folder. Replay the full file before its changes.")

    def selection(self):
        return [self.items[key] for key in self.tree.selection()]

    def choose_folder(self):
        selected = filedialog.askdirectory(parent=self)
        if selected:
            self.folder.delete(0, "end")
            self.folder.insert(0, selected)

    def open_folder(self):
        path = Path(self.folder.get()).expanduser()
        if path.is_dir():
            os.startfile(path)
        else:
            self.notice.configure(text="Export a snapshot or select an existing destination first.")

    def run_job(self, action):
        if self.busy:
            return
        events = queue.Queue()
        self.busy = True
        for button in self.actions:
            button.state(["disabled"])
        self.notice.configure(text="Working…")

        def work():
            try:
                result = action(lambda text: events.put((False,text)))
            except Exception as exc:
                result = f"Could not complete the operation. {exc}"
            events.put((True,result))

        def poll():
            while True:
                try:
                    done, text = events.get_nowait()
                except queue.Empty:
                    self.after(100, poll)
                    return
                self.notice.configure(text=text)
                if done:
                    self.busy = False
                    for button in self.actions:
                        button.state(["!disabled"])
                    return
        threading.Thread(target=work,daemon=True).start()
        self.after(50,poll)

    def full(self, delta=False):
        folder = Path(self.folder.get()).expanduser()
        sources = self.selection()
        fields = [field for field, flag in self.fields.items() if flag.get()]
        def export(progress):
            output, m = index_bundle.export(folder, sources, fields, delta=delta, progress=progress)
            return (f"Verified {m['mode']} • {len(m['sources'])} sources • {m['events']:,} events • "
                    f"{m['pages']:,} pages\n{output}")
        self.run_job(export)

    def replay(self):
        filename = filedialog.askopenfilename(parent=self, initialdir=self.folder.get(),
                                              title="Choose a full or changes file", filetypes=[("SpaceFinder bundle","*.jsonl")])
        if not filename:
            return
        path = Path(filename)
        def apply(progress):
            receiver = path.parent / "replayed.sqlite"
            m = index_bundle.replay_local(path, receiver)
            return f"Replay verified • {sum(r[2] for r in m['counts']):,} observations\n{receiver}"
        self.run_job(apply)

    def v1(self):
        selected = self.selection()
        if len(selected) != 1 or not selected[0][1]:
            self.notice.configure(text="Choose one current metadata-only Context folder for Name-only V1.")
            return
        path, source = selected[0]
        try:
            with closing(Sources(path)) as catalog:
                generation, names = reviewable(catalog.db, source)
        except Exception:
            self.notice.configure(text="Name-only V1 needs a completed Context folder inventory with content reading off.")
            return
        dialog = tk.Toplevel(self)
        dialog.title("Review inventory names · " + source)
        dialog.geometry("650x510")
        entries = {}
        for label, default in (("Recipient","Local review"),("Purpose","Inventory review"),("Valid days","30")):
            line = ttk.Frame(dialog)
            line.pack(fill="x",padx=10,pady=3)
            ttk.Label(line,text=label,width=14).pack(side="left")
            entry = entries[label] = ttk.Entry(line)
            entry.pack(fill="x",expand=True)
            entry.insert(0,default)
        ttk.Label(dialog,text="Select names to include. The file stays beside this catalog.").pack(pady=6)
        listing = tk.Listbox(dialog,selectmode="extended",exportselection=False)
        listing.pack(fill="both",expand=True,padx=10)
        ordered = sorted(names,key=names.get)
        for key in ordered:
            listing.insert("end",names[key])
        bar = ttk.Frame(dialog)
        bar.pack(fill="x",padx=10,pady=10)
        ttk.Button(bar,text="Select all",command=lambda:listing.selection_set(0,"end")).pack(side="left")
        def issue():
            chosen = {ordered[i]:names[ordered[i]] for i in listing.curselection()}
            if not chosen:
                messagebox.showinfo("Review names","Select names to publish first.",parent=dialog)
                return
            args = dict(recipient=entries["Recipient"].get(),purpose=entries["Purpose"].get())
            try:
                expires = datetime.now(timezone.utc)+timedelta(days=int(entries["Valid days"].get()))
                with closing(Sources(path)) as catalog:
                    scope = approve(catalog.db,source,generation,chosen,expires=expires,**args)
                result = publish(path,scope,**args)
                if result.get("kind") != "manifest" or verify(path,scope,**args) != result:
                    with closing(Sources(path)) as catalog:
                        revoke(catalog.db,scope)
                    raise ValueError("Publication unavailable. Check the catalog and refresh.")
                self.notice.configure(text="Verified V1 file: " + str(path.with_name("evidence-"+result["snapshotId"]+".jsonl")))
                dialog.destroy()
            except Exception as exc:
                messagebox.showerror("Name-only export",str(exc),parent=dialog)
        ttk.Button(bar,text="Approve and export",command=issue).pack(side="right")
