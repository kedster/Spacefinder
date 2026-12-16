"""Thin Tk view over the same local context Sources strategy CLI."""
from __future__ import annotations

import gc
import queue
import sqlite3
import threading
import tkinter as tk
from collections import Counter
from contextlib import closing
from tkinter import filedialog, messagebox, simpledialog, ttk

from context_sources import Sources, desktop_db


def extraction_summary(db, source):
    # Count affected files in this source only. Do not display raw extractor
    # notes, which may contain document-specific information.
    partial, ocr = db.execute("""
        SELECT count(DISTINCT CASE WHEN r.field='Extraction status' AND r.source='inventory'
                                     AND r.value='partial' THEN f.id END),
               count(DISTINCT CASE WHEN r.field='Extraction note' AND r.source='extractor status'
                                     AND r.value LIKE '%:ocr:%' THEN f.id END)
        FROM files f JOIN raw r ON r.file=f.id
        WHERE f.root=? AND f.present=1 AND r.field IN ('Extraction status','Extraction note')
    """, ("source:"+source,)).fetchone()
    summary = f"\nFiles with partial extraction: {partial}" if partial else ""
    if ocr:
        summary += (f"\nOCR incomplete for {ocr} file(s). Native text fields were retained. "
                    "Check English OCR data (SPACEFINDER_TESSDATA) and refresh.")
    return summary


class SourcesWindow(tk.Toplevel):
    def __init__(self, owner, path):
        # A previous dialog can leave Tk widget cycles behind. Collect those
        # on the owner thread before a refresh worker can finalize them.
        gc.collect()
        super().__init__(owner)
        self.catalog_path=path
        self.title("Context Sources")
        self.geometry("940x400")
        self.transient(owner)
        self.busy=False
        self.queue=queue.Queue()
        self.poll_job = None
        self.run_results = {}
        self.rows = {}
        self.buttons=[]
        self.notice=tk.StringVar(value="Only explicitly enrolled sources are included. Context refresh never edits originals.")
        top=ttk.Frame(self); top.pack(fill="x",padx=8,pady=8)
        for label,fn in (
            ("Add source",self.add), ("Refresh selected",lambda:self.refresh(False)),
            ("Refresh all",lambda:self.refresh(True)), ("Pause",lambda:self.manage("pause")),
            ("Resume",lambda:self.manage("resume")), ("Remove",lambda:self.manage("remove")),
            ("Details",self.details)):
            b=ttk.Button(top,text=label,command=fn);b.pack(side="left",padx=2);self.buttons.append(b)
        columns=("source","strategy","state","run","last_success","records","observations")
        self.tree=ttk.Treeview(self,columns=columns,show="headings",selectmode="browse")
        for key,label,width in zip(columns,("Source","Strategy","State","Last run","Last successful refresh (UTC)","Records","Observations"),(120,90,80,100,245,75,105)):
            self.tree.heading(key,text=label)
            self.tree.column(key,width=width,stretch=key in ("source","last_success"))
        self.tree.pack(fill="both",expand=True,padx=8,pady=3)
        self.tree.bind("<Double-1>",lambda e:self.details())
        self.tree.bind("<<TreeviewSelect>>", self.show_scope)
        footer = ttk.Frame(self)
        footer.pack(fill="x", padx=8, pady=3)
        self.preview_window = None
        evidence = ttk.Button(footer, text="Search evidence…", command=self.evidence)
        evidence.pack(side="right", padx=2)
        self.buttons.append(evidence)
        self.scope = ttk.Label(footer, wraplength=690)
        self.scope.pack(side="left", fill="x", expand=True)
        ttk.Label(self,textvariable=self.notice,wraplength=870).pack(fill="x",padx=8,pady=8)
        self.load()

    def destroy(self):
        if self.poll_job is not None:
            self.after_cancel(self.poll_job)
            self.poll_job = None
        self.notice = None
        super().destroy()

    def evidence(self):
        alias = self.selected()
        if not alias:
            return
        if self.rows[alias]["state"] != "current" or self.rows[alias]["attempt"]:
            self.notice.set("Evidence requires a current source. Complete a successful refresh first.")
            return
        if self.preview_window is not None and self.preview_window.winfo_exists():
            if self.preview_window.alias == alias:
                self.preview_window.lift()
                self.preview_window.entry.focus_set()
                return
            self.preview_window.destroy()
        from source_preview import EvidenceWindow
        self.preview_window = EvidenceWindow(self, self.catalog_path, alias)

    def use(self,func):
        s=Sources(self.catalog_path)
        try:return func(s)
        finally:s.close()

    def load(self):
        try:
            self.rows={r["id"]:r for r in self.use(lambda s:s.list())}
        except Exception:
            self.notice.set("The local context catalog could not be opened.")
            return
        previous=self.tree.selection()
        for item in self.tree.get_children():self.tree.delete(item)
        for id,r in self.rows.items():
            self.tree.insert("", "end",iid=id,values=(id,r["strategy"],r["state"],
                             self.run_results.get(id, ""),r["last_success"] or "",r["records"],r["observations"]))
        if previous and previous[0] in self.rows:self.tree.selection_set(previous[0])
        self.show_scope()

    def show_scope(self, event=None):
        selection = self.tree.selection()
        row = self.rows.get(selection[0]) if selection else None
        if not row:
            text = "Select a source to see its scope."
        else:
            text = source_scope(row)
            if row["location"]:
                text += " • " + row["location"]
            if len(text) > 160:
                text = text[:157] + "… (see Details)"
        self.scope.configure(text=text)

    def selected(self):
        ids=self.tree.selection()
        if not ids:self.notice.set("Select a source first.")
        return ids[0] if ids else None

    def ask(self,prompt):
        return simpledialog.askstring("Context Sources",prompt,parent=self)

    def add(self):
        strategy=self.ask("Strategy (folder, vault, relational, or mysql):")
        if strategy is None:return
        strategy=strategy.strip().lower()
        if strategy not in {"folder","vault","relational","mysql"}:
            self.notice.set("Choose folder, vault, relational, or mysql.")
            return
        id=self.ask("Choose a stable lowercase source ID, such as household-notes:")
        if id is None:return
        if strategy in {"folder","vault"}:
            location=filedialog.askdirectory(parent=self,title="Select an explicitly allowed root")
        elif strategy=="relational":
            location=filedialog.askopenfilename(parent=self,title="Select a quiesced SQLite snapshot")
        else:location=self.ask("Enter your privately configured MySQL connection alias (no password):")
        if not location:return
        args={}
        if strategy=="vault":
            incl=self.ask("Relative folders or note paths to include, separated by semicolons:")
            if not incl:return
            args["include"]=[p.strip() for p in incl.split(";") if p.strip()]
        if strategy in {"folder","vault"}:
            args["body"]=messagebox.askyesno("Read selected file content?",
                    "No keeps metadata only. Yes opens supported files in the selected scope read-only.",
                    default=messagebox.NO,parent=self)
        else:
            v=self.ask("Exact view name:"); k=self.ask("Primary key column(s), comma separated:")
            c=self.ask("Columns to read, comma separated (exclude key columns):")
            if v is None or k is None or c is None:return
            args={"view":v.strip(),"pk":[x.strip() for x in k.split(",")],
                  "columns":[x.strip() for x in c.split(",")]}
        try:
            self.use(lambda s:s.register(id.strip(),strategy,location,**args))
            self.run_results.pop(id.strip(), None)
            self.notice.set("Source enrolled. It will not be read until you refresh it.")
            self.load()
        except Exception as e:self.notice.set(str(e)[:280] if isinstance(e,ValueError) else "Source could not be enrolled.")

    def manage(self,action):
        id=self.selected()
        if not id:return
        if action == "resume" and self.rows[id]["state"] != "paused":
            self.notice.set("Only a paused source can be resumed.")
            return
        if action=="remove" and not messagebox.askyesno("Remove context source?",
                "Withdraw this source's context and corrections from this catalog? Original files and other sources are unchanged.",
                default=messagebox.NO,parent=self):return
        try:
            self.use(lambda s:s.remove(id) if action=="remove" else s.set_paused(id,action=="pause"))
            self.run_results.pop(id, None)
            self.load()
            self.notice.set("Source updated. Other sources were unchanged.")
        except Exception as e:self.notice.set(str(e)[:280] if isinstance(e,ValueError) else "Source could not be updated.")

    def details(self):
        id=self.selected()
        if not id:return
        r=self.rows[id]
        try:
            summary=self.use(lambda s:extraction_summary(s.db,id)) if r["config"].get("body") else ""
        except (OSError, sqlite3.Error, ValueError):
            summary="\nExtraction details are unavailable."
        messagebox.showinfo("Context Source",
            f"{id} ({r['state']})\n{r['location'] or '(removed)'}\n"
            f"Strategy: {r['strategy']}\nScope: {source_scope(r)}\n"
            f"Last success: {r['last_success'] or 'none'}\n"
            f"{r['error'] or 'No refresh error recorded.'}{summary}",
            parent=self)

    def refresh(self,all_sources):
        if self.busy:return
        id=None if all_sources else self.selected()
        if not all_sources and id is None:return
        self.busy=True
        for b in self.buttons:b.state(["disabled"])
        self.notice.set("Refreshing in the background. Last complete context remains intact until verification succeeds.")
        self.run_results.clear()
        for name in self.tree.get_children():
            self.tree.set(name, "run", "")
        threading.Thread(target=refresh_sources, args=(self.catalog_path, id, self.queue), daemon=True).start()
        self.poll_job = self.after(120, self.poll)

    def poll(self):
        self.poll_job = None
        while True:
            try:
                event, name, value = self.queue.get_nowait()
            except queue.Empty:
                self.poll_job = self.after(120, self.poll)
                return
            if event in {"done", "failed"}:
                break
            if event == "running":
                self.notice.set(value + " • Last complete context remains searchable.")
                label = "Refreshing"
            else:
                label = {"paused": "Skipped", "removed": "Skipped", "current": "Refreshed",
                         "stale": "Stale", "error": "Error"}.get(value, "Incomplete")
                self.run_results[name] = label
            if self.tree.exists(name):
                self.tree.set(name, "run", label)
        self.busy=False
        for b in self.buttons:b.state(["!disabled"])
        self.load()
        if event == "failed":
            self.notice.set("Refresh interrupted. Check the catalog and the last run column.")
        elif not self.run_results:
            self.notice.set("No sources are enrolled.")
        else:
            counts = Counter(self.run_results.values())
            summary = " • ".join(f"{label}: {n}" for label, n in sorted(counts.items()))
            if counts["Stale"]:
                summary += " • Retained the last successful data for stale sources."
            self.notice.set(summary)


def source_scope(row):
    if row["state"] == "removed":
        return "Removed from this catalog"
    cfg = row["config"]
    if row["strategy"] in {"relational", "mysql"}:
        return (f"View: {cfg['view']} • Key: {', '.join(cfg['pk'])} • "
                f"Columns: {', '.join(cfg['columns'])}")
    access = "Metadata and supported content" if cfg["body"] else "Metadata only"
    if row["strategy"] == "vault":
        return access + " • Includes: " + ", ".join(cfg["include"])
    return access + " • Selected folder and descendants"


def refresh_sources(path, selected, events):
    """Send progress to the UI without retaining the window in the worker."""
    try:
        with closing(Sources(path)) as sources:
            targets = sources.list() if selected is None else [sources.status(selected)]
            for pos, row in enumerate(targets, 1):
                name = row["id"]
                if row["state"] not in {"removed", "paused"}:
                    events.put(("running", name, f"Refreshing {name} ({pos}/{len(targets)})"))
                    row = sources.refresh(name)
                events.put(("result", name, row["state"]))
    except Exception:
        events.put(("failed", None, None))
    else:
        events.put(("done", None, None))


def open_context_sources(owner):
    window=getattr(owner,"_context_sources_window",None)
    if window is not None and window.winfo_exists():
        window.lift()
        return window
    window=SourcesWindow(owner,desktop_db(owner.db_path))
    owner._context_sources_window=window
    return window
