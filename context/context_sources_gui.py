"""Thin Tk view over the same local context Sources strategy CLI."""
from __future__ import annotations

import queue
import sqlite3
import threading
import tkinter as tk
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
        super().__init__(owner)
        self.catalog_path=path
        self.title("Context Sources")
        self.geometry("940x400")
        self.transient(owner)
        self.busy=False
        self.queue=queue.Queue()
        self.buttons=[]
        self.notice=tk.StringVar(value="Only explicitly enrolled sources are included. Context refresh never edits originals.")
        top=ttk.Frame(self); top.pack(fill="x",padx=8,pady=8)
        for label,fn in (
            ("Add source",self.add), ("Refresh selected",lambda:self.refresh(False)),
            ("Refresh all",lambda:self.refresh(True)), ("Pause",lambda:self.manage("pause")),
            ("Resume",lambda:self.manage("resume")), ("Remove",lambda:self.manage("remove")),
            ("Details",self.details)):
            b=ttk.Button(top,text=label,command=fn);b.pack(side="left",padx=2);self.buttons.append(b)
        columns=("source","strategy","state","last_success","records","observations")
        self.tree=ttk.Treeview(self,columns=columns,show="headings",selectmode="browse")
        for key,label,width in zip(columns,("Source","Strategy","State","Last successful refresh (UTC)","Records","Observations"),(130,103,95,245,78,93)):
            self.tree.heading(key,text=label)
            self.tree.column(key,width=width,stretch=key in ("source","last_success"))
        self.tree.pack(fill="both",expand=True,padx=8,pady=3)
        self.tree.bind("<Double-1>",lambda e:self.details())
        ttk.Label(self,textvariable=self.notice,wraplength=870).pack(fill="x",padx=8,pady=8)
        self.load()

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
                             r["last_success"] or "",r["records"],r["observations"]))
        if previous and previous[0] in self.rows:self.tree.selection_set(previous[0])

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
            self.notice.set("Source enrolled. It will not be read until you refresh it.")
            self.load()
        except Exception as e:self.notice.set(str(e)[:280] if isinstance(e,ValueError) else "Source could not be enrolled.")

    def manage(self,action):
        id=self.selected()
        if not id:return
        if action=="remove" and not messagebox.askyesno("Remove context source?",
                "Withdraw this source's context and corrections from this catalog? Original files and other sources are unchanged.",
                default=messagebox.NO,parent=self):return
        try:
            self.use(lambda s:s.remove(id) if action=="remove" else s.set_paused(id,action=="pause"))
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
        def work():
            try:
                rows=self.use(lambda s:s.refresh_all() if id is None else [s.refresh(id)])
                self.queue.put(rows)
            except Exception:self.queue.put(None)
        threading.Thread(target=work,daemon=True).start()
        self.after(120,self.poll)

    def poll(self):
        try:r=self.queue.get_nowait()
        except queue.Empty:
            self.after(120,self.poll)
            return
        self.busy=False
        for b in self.buttons:b.state(["!disabled"])
        self.load()
        if r is None:self.notice.set("Refresh could not start. Check that the catalog is available.")
        elif not r:self.notice.set("No active sources are ready to refresh.")
        else:
            counts={state:sum(x["state"]==state for x in r) for state in {x["state"] for x in r}}
            self.notice.set("Refresh result: " + ", ".join(f"{state}: {n}" for state,n in sorted(counts.items())))


def open_context_sources(owner):
    window=getattr(owner,"_context_sources_window",None)
    if window is not None and window.winfo_exists():
        window.lift()
        return window
    window=SourcesWindow(owner,desktop_db(owner.db_path))
    owner._context_sources_window=window
    return window
