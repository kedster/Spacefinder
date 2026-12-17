"""Local native review for a SpaceFinder projection. Never opens original files."""
import argparse
import csv
import json
import sqlite3
import session_store
import tkinter as tk
import threading
from queue import Queue, Empty
from ebook_classify import BATCH, MODEL, COMPARE_MODELS, VISION, classify, compare_file, companion_matches
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from extension_registry import classify_filename
from review_analysis import analyze_review, approved_stock, latest_review, analysis_is_due, pdf_toolkit_settings

ROUTES = {"E-book candidates": "ebook_candidate", "PDF review": "pdf_review",
          "Other formats to review": "shared_format_review", "Verified reading shelf": "reading_shelf_verified"}
STATES = {"All": "", "Format candidate": "format_candidate", "Needs review": "needs_review",
          "Likely e-book": "likely_ebook", "Not an e-book": "not_ebook", "On verified shelf": "verified_shelf", "Read error": "read_error", "Model error": "model_error"}
LABELS = {value: name for name, value in STATES.items()}
PAGE_SIZE = 150


class ReviewStore:
    def __init__(self, path):
        path = Path(path) if session_store.private(path) else Path(path).resolve(strict=True)
        self.path = path
        self.db = session_store.connect(path, mode="rw", timeout=3)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA trusted_schema=OFF")
            self.db.execute("PRAGMA foreign_keys=ON")
            tables = {row[0] for row in self.db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if not {"candidates", "owner_decisions", "scan_receipt"}.issubset(tables):
                raise ValueError("Choose a SpaceFinder e-book review database, not the stock scan.")
            with self.db:
                self.db.execute("""CREATE TABLE IF NOT EXISTS classifier_decisions (
                    path TEXT PRIMARY KEY REFERENCES candidates(path), status TEXT NOT NULL, reason TEXT NOT NULL,
                    provenance TEXT NOT NULL, summary TEXT NOT NULL, checked_at TEXT NOT NULL)""")
        except Exception:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.db.close()

    def receipt(self):
        return {key: json.loads(value) for key, value in self.db.execute("SELECT key,value FROM scan_receipt")}

    def _filters(self, route, query, status):
        if route not in ROUTES.values() or status not in ("", *LABELS):
            raise ValueError("Unknown review filter.")
        if route == "reading_shelf_verified":
            terms, args = ["c.status='verified_shelf'", "(d.decision IS NULL OR d.decision='likely_ebook')"], []
        else:
            terms, args = ["c.decision_route=?"], [route]
            if route == "pdf_review":
                terms.append("(c.status!='verified_shelf' OR d.decision IN ('not_ebook','needs_review'))")
        if query:
            terms.append("instr(lower(c.filename),lower(?))>0")
            args.append(query[:240])
        if status:
            terms.append("COALESCE(d.decision,a.status,c.status)=?")
            args.append(status)
        return " FROM candidates c LEFT JOIN owner_decisions d ON d.path=c.path LEFT JOIN classifier_decisions a ON a.path=c.path WHERE " + " AND ".join(terms), args

    def count(self, route, query="", status=""):
        sql, args = self._filters(route, query, status)
        return self.db.execute("SELECT count(*)" + sql, args).fetchone()[0]

    def page(self, route, query="", status="", limit=PAGE_SIZE, offset=0):
        sql, args = self._filters(route, query, status)
        return self.db.execute("SELECT c.*, d.decision, d.reason AS owner_reason, a.status AS classifier_status, a.reason AS classifier_reason, a.provenance, a.summary AS classifier_summary" + sql +
                               " ORDER BY c.filename COLLATE NOCASE,c.path LIMIT ? OFFSET ?",
                               (*args, max(1, min(PAGE_SIZE, int(limit))), max(0, int(offset)))).fetchall()

    def companions(self, row):
        folder = str(Path(row["path"]).parent)
        candidates = self.db.execute("""SELECT path,filename,extension,bytes,modified FROM candidates
            WHERE decision_route='ebook_candidate' AND substr(path,1,?)=? COLLATE NOCASE""",
            (len(folder)+1,folder+str(Path("/")))).fetchall()
        verified=[]
        for item in candidates:
            if classify_filename(item["filename"]).route != "ebook_candidate":
                continue
            try:
                path=Path(item["path"])
                if not path.is_file() or path.is_symlink():
                    continue
                info=path.stat()
                if info.st_size<=0 or info.st_size!=item["bytes"] or item["modified"] is None or abs(info.st_mtime-item["modified"])>.01:
                    continue
            except OSError:
                continue
            verified.append(item)
        return companion_matches(verified,[row]).get(row["path"], [])

    def classification_input(self, paths):
        work = []
        for p in dict.fromkeys(paths):
            row = self.db.execute("""SELECT c.* FROM candidates c
               WHERE c.path=? AND c.decision_route='pdf_review' AND c.status!='verified_shelf'
               AND NOT EXISTS(SELECT 1 FROM owner_decisions WHERE path=c.path)
               AND NOT EXISTS(SELECT 1 FROM classifier_decisions WHERE path=c.path
                     AND (provenance='heuristic' OR status IN ('likely_ebook','not_ebook')))""",(p,)).fetchone()
            if row is None:
                continue
            companions = self.companions(row)
            if companions:
                self.save_classification(row,dict(status="likely_ebook",kind="book",
                    reason="Same normalized title and folder as a dedicated e-book format; content not opened.",
                    companions=companions),"heuristic")
            elif len(work) < BATCH:
                work.append(dict(row))
        return work

    def save_classification(self, row, result, provenance="model"):
        if provenance not in ("model","heuristic"):
            raise ValueError("Invalid review provenance.")
        with self.db:
            self.db.execute("""INSERT INTO classifier_decisions(path,status,reason,provenance,summary,checked_at)
                SELECT ?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM candidates WHERE path=? AND bytes=? AND modified=?)
                AND NOT EXISTS(SELECT 1 FROM owner_decisions WHERE path=?)
                ON CONFLICT(path) DO UPDATE SET status=excluded.status,reason=excluded.reason,
                provenance=excluded.provenance,summary=excluded.summary,checked_at=excluded.checked_at
                WHERE classifier_decisions.provenance!='heuristic'""",
                (row["path"],result["status"],result["reason"],provenance,json.dumps(result,ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat(),row["path"],row["bytes"],row["modified"],row["path"]))


    def decide(self, path, decision, reason):
        if decision not in ("likely_ebook", "not_ebook", "needs_review") or not reason.strip():
            raise ValueError("Choose a decision and enter a reason.")
        with self.db:
            row = self.db.execute("SELECT decision_route FROM candidates WHERE path=?", (path,)).fetchone()
            if row is None or row[0] not in ("pdf_review", "shared_format_review"):
                raise ValueError("Choose a PDF or other file in the review queue.")
            self.db.execute("""INSERT INTO owner_decisions(path,decision,reason,decided_at) VALUES(?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET decision=excluded.decision,reason=excluded.reason,decided_at=excluded.decided_at""",
                (path, decision, reason.strip()[:500], datetime.now(timezone.utc).isoformat()))


class ReviewPane(ttk.Frame):
    def __init__(self, window, store):
        super().__init__(window, padding=14)
        self.pack(fill="both", expand=True)
        self.store, self.offset, self.rows = store, 0, {}
        self.route = tk.StringVar(master=self, value="PDF review")
        self.status = tk.StringVar(master=self, value="All")
        self.query = tk.StringVar(master=self)
        self.summary = tk.StringVar(master=self)
        self.position = tk.StringVar(master=self)
        self.detail = tk.StringVar(master=self)
        self.reason = tk.StringVar(master=self)
        receipt = store.receipt()
        self.roots = receipt.get("roots", [])
        self.settings=pdf_toolkit_settings()
        self.busy=False
        self.events=Queue()
        stamp = receipt.get("scanned_at_epoch")
        scanned = datetime.fromtimestamp(stamp).strftime("%b %d, %Y %I:%M %p") if isinstance(stamp,(int,float)) else "Date unavailable"
        ttk.Label(self, text="SpaceFinder / E-book Review", font=("Segoe UI", 17, "bold")).pack(anchor="w")
        ttk.Label(self, text=f"Completed scan: {scanned}  |  Unreadable: {receipt.get('unreadable_entries','unknown')}").pack(anchor="w")
        ttk.Label(self, text="Classification is opt-in. No original files will be altered or moved.").pack(anchor="w", pady=(1, 8))
        ttk.Label(self, textvariable=self.summary).pack(anchor="w")
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=6)
        for variable, values in ((self.route, ROUTES),(self.status, STATES)):
            box = ttk.Combobox(bar, textvariable=variable, values=tuple(values), state="readonly", width=21)
            box.pack(side="left", padx=(0,5)); box.bind("<<ComboboxSelected>>", self.reset)
        search = ttk.Entry(bar, textvariable=self.query)
        search.pack(side="left", fill="x", expand=True)
        search.bind("<Return>", self.reset)
        ttk.Button(bar, text="Filter names", command=self.reset).pack(side="left", padx=5)
        panel = ttk.Frame(self); panel.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(panel, columns=("file","format","status","reason"), show="headings", selectmode="extended")
        for key, title, width in (("file","Filename",320),("format","Format",75),("status","Review status",135),("reason","Evidence or reason",310)):
            self.tree.heading(key, text=title); self.tree.column(key,width=width, minwidth=60)
        scroll = ttk.Scrollbar(panel, orient="vertical",command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y"); self.tree.pack(side="left", fill="both",expand=True)
        self.tree.bind("<<TreeviewSelect>>",self.selected)
        page = ttk.Frame(self); page.pack(fill="x",pady=5)
        self.back = ttk.Button(page,text="Previous",command=lambda:self.shift(-PAGE_SIZE))
        self.next = ttk.Button(page,text="Next",command=lambda:self.shift(PAGE_SIZE))
        self.back.pack(side="left"); self.next.pack(side="left",padx=6)
        ttk.Button(page,text="Export selected…",command=self.export_selected).pack(side="right")
        ttk.Label(page,textvariable=self.position).pack(side="left")
        ttk.Label(self,textvariable=self.detail,wraplength=850).pack(fill="x")
        editor=ttk.Frame(self);editor.pack(fill="x",pady=8)
        ttk.Label(editor,text="Manual review reason:").pack(side="left")
        ttk.Entry(editor,textvariable=self.reason).pack(side="left",fill="x",expand=True,padx=6)
        self.actions=[]
        for key in ("likely_ebook","not_ebook","needs_review"):
            btn=ttk.Button(editor,text=LABELS[key],command=lambda key=key:self.apply(key),state="disabled")
            btn.pack(side="left",padx=2);self.actions.append(btn)
        editor = ttk.Frame(self)
        editor.pack(fill="x")
        self.classify_button=ttk.Button(editor,text="Let LLM Decide (up to 2)",command=self.decide_with_model)
        self.classify_button.pack(side="left",padx=4)
        self.compare_button=ttk.Button(editor,text="Admin / Compare Models",command=self.compare_models)
        self.compare_button.pack(side="left",padx=4)
        self.analysis_button=ttk.Button(editor,text="Refresh Analysis",command=self.refresh_analysis)
        self.analysis_button.pack(side="left",padx=4)
        self.refresh()

    def export_selected(self):
        selected = [self.rows[i] for i in self.tree.selection()]
        if not selected:
            self.detail.set("Select one or more rows to export.")
            return
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")])
        if not path:
            return
        try:
            with open(path, "x", newline="", encoding="utf-8-sig") as stream:
                writer = csv.writer(stream)
                writer.writerow(["Path","Format","Status","Reason"])
                for row in selected:
                    writer.writerow([row["path"],row["extension"],
                                     row["decision"] or row["classifier_status"] or row["status"],
                                     row["owner_reason"] or row["classifier_reason"] or row["reason"]])
            self.detail.set(f"Exported {len(selected)} rows.")
        except OSError as exc:
            messagebox.showerror("Export selected", str(exc), parent=self)

    def reset(self,*_):
        self.offset=0
        self.refresh()

    def shift(self,delta):
        self.offset=max(0,self.offset+delta)
        self.refresh()

    def refresh(self):
        route,query,status=ROUTES[self.route.get()],self.query.get().strip(),STATES[self.status.get()]
        totals=[self.store.count(key) for key in ROUTES.values()]
        self.summary.set(f"Format candidates: {totals[0]:,}  |  PDFs: {totals[1]:,}  |  Other review: {totals[2]:,}  |  Verified shelf: {totals[3]:,}")
        total=self.store.count(route,query,status)
        self.offset=min(self.offset,max(0,(total-1)//PAGE_SIZE*PAGE_SIZE))
        result=self.store.page(route,query,status,offset=self.offset)
        self.tree.delete(*self.tree.get_children())
        self.rows={}
        for i,row in enumerate(result):
            key=str(i);self.rows[key]=row
            self.tree.insert("", "end", iid=key, values=(row["filename"],row["extension"].upper(),
                LABELS.get(row["decision"] or row["classifier_status"] or row["status"],row["status"]),row["owner_reason"] or row["classifier_reason"] or row["reason"]))
        self.position.set(f"{self.offset+1:,}-{self.offset+len(result):,} of {total:,}" if total else "No matching rows")
        self.back.configure(state="normal" if self.offset else "disabled")
        self.next.configure(state="normal" if self.offset+PAGE_SIZE<total else "disabled")
        self.selected()

    def selected(self,*_):
        keys=self.tree.selection()
        row=self.rows.get(keys[0]) if keys else None
        origin = ("manual" if row["decision"] else row["provenance"] or "unclassified") if row else ""
        self.detail.set(row["path"]+" · "+origin if row else "Select a row to inspect its path and provenance.")
        if not self.busy:
            self.compare_button.configure(state="normal")
            self.classify_button.configure(state="normal" if row and row["decision_route"]=="pdf_review"
                 and row["status"]!="verified_shelf" and not row["decision"] and row["provenance"]!="heuristic"
                 and row["classifier_status"] not in ("likely_ebook","not_ebook") else "disabled")
        self.reason.set(row["owner_reason"] or "" if row else "")
        for btn in self.actions: btn.configure(state="normal" if row and len(keys)==1 and row["decision_route"]!="ebook_candidate" else "disabled")

    def start_work(self, source, completed, failed, finished=lambda:None):
        if self.busy:
            return
        self.busy = True
        self.classify_button.configure(state="disabled")
        self.compare_button.configure(state="disabled")
        def run():
            try:
                for item in source():
                    self.events.put(("item",item))
            except Exception as exc:
                self.events.put(("error",type(exc).__name__))
            finally:
                self.events.put(("done",None))
        def poll():
            while True:
                try: kind, item = self.events.get_nowait()
                except Empty: break
                if kind == "done":
                    self.busy=False
                    self.refresh()
                    finished()
                    return
                try:
                    if kind == "error": failed(item)
                    else: completed(item)
                except (ValueError,sqlite3.Error):
                    failed("Could not save the local review result")
            self.after(100,poll)
        threading.Thread(target=run,daemon=True).start()
        self.after(100,poll)

    def refresh_analysis(self, *, quiet=False):
        if self.busy:
            return
        stock = approved_stock(self.store.path)
        if stock is None or not session_store.exists(stock):
            if quiet:
                return
            stock = filedialog.askopenfilename(parent=self, title="Choose the completed SpaceFinder scan once",
                                               filetypes=[("SpaceFinder index", "*.db *.sqlite")])
            if not stock:
                return
        review = self.store.path
        self.analysis_button.configure(state="disabled")
        self.after_idle(lambda: self.detail.set("Refreshing the review from the completed index; no scan or model."))
        def opened(path):
            replacement = ReviewStore(path)
            old = self.store
            self.store = replacement
            old.close()
            self.roots = self.store.receipt().get("roots", [])
            self.offset = 0
        def failed(_):
            if not quiet:
                messagebox.showerror("Analysis unavailable",
                    "The approved index may be busy or incomplete. The existing review was preserved.",parent=self)
        self.start_work(lambda: iter((analyze_review(review, stock=stock, pdf_libraries=self.settings.get("pdf_libraries")),)),
                        opened,failed,lambda:self.analysis_button.configure(state="normal"))

    def decide_with_model(self):
        rows = [self.rows[k] for k in self.tree.selection() if k in self.rows]
        if not rows or self.busy:
            return
        if len(rows)>BATCH or any(r["decision_route"]!="pdf_review" for r in rows):
            return messagebox.showinfo("Select unresolved PDFs","Select one or two PDFs in PDF review.",parent=self)
        work=self.store.classification_input([r["path"] for r in rows])
        if not work:
            self.refresh()
            return
        if not messagebox.askyesno("Send sampled evidence to local model",
            "Read sampled pages from the selected PDFs and send bounded evidence to Ollama on this computer? Invalid results can be retried with a second local model. Originals remain unchanged.",parent=self):
            self.refresh()
            return
        self.detail.set("Classifying selected PDFs locally…")
        self.start_work(lambda: ((r,classify(r,self.roots,self.settings)) for r in work),
                        lambda item:self.store.save_classification(*item),
                        lambda err:messagebox.showerror("Local review failed",err,parent=self))

    def compare_models(self):
        if self.busy:
            return
        row=next((self.rows[k] for k in self.tree.selection() if len(self.tree.selection())==1 and k in self.rows and
                  self.rows[k]["decision_route"]=="pdf_review"),None)
        dialog=tk.Toplevel(self)
        dialog.title("Admin / Compare Models (local, preview only)")
        dialog.geometry("850x530")
        image=tk.StringVar(master=dialog)
        source=tk.StringVar(master=dialog,value="Selected PDF" if row else "Choose an image")
        ttk.Label(dialog,textvariable=source).pack(anchor="w")
        def choose_image():
            path=filedialog.askopenfilename(parent=dialog,title="Choose a local PNG/JPEG/WebP",
                filetypes=[("Images","*.png *.jpg *.jpeg *.webp")])
            if path:
                image.set(path)
                source.set(Path(path).name)
                for m,v in choices.items(): v.set(m == "gemma3:4b")
        ttk.Button(dialog,text="Choose image instead",command=choose_image).pack(anchor="w")
        choices={m:tk.BooleanVar(master=dialog,value=m==MODEL) for m in COMPARE_MODELS}
        for model,on in choices.items():
            ttk.Checkbutton(dialog,text=model,variable=on).pack(anchor="w")
        result=tk.Text(dialog,wrap="word",height=15,state="disabled")
        result.pack(expand=True,fill="both")
        def append(item):
            if not dialog.winfo_exists(): return
            result.configure(state="normal")
            result.insert("end",json.dumps(item,indent=2,ensure_ascii=False)+"\n\n")
            result.configure(state="disabled")
        def run():
            opts=[m for m,v in choices.items() if v.get()]
            picture=image.get()
            if self.busy or not opts or (not picture and not row) or (picture and any(m not in VISION for m in opts)):
                return
            if not messagebox.askyesno("Compare with local models",
                "Use the same local input for the checked models? Results stay in this window and do not change review decisions.",parent=dialog):
                return
            go.configure(state="disabled")
            self.start_work(lambda: compare_file(row,self.roots,self.settings,opts,picture),
                append,lambda err:append(dict(status="error",error=err)),lambda:go.configure(state="normal") if dialog.winfo_exists() else None)
        go=ttk.Button(dialog,text="Compare selected models",command=run)
        go.pack(anchor="w")


    def apply(self,decision):
        keys=self.tree.selection()
        if len(keys)!=1: return
        try:
            self.store.decide(self.rows[keys[0]]["path"],decision,self.reason.get())
            self.refresh()
        except (ValueError,sqlite3.Error) as exc:
            messagebox.showerror("Unable to save review",str(exc),parent=self)


def show_review(parent, filename=None, *, automatic=True):
    filename = filename or filedialog.askopenfilename(parent=parent,title="Open SpaceFinder review database",
        filetypes=[("SQLite review database","*.sqlite"),("All files","*.*")])
    if not filename: return None
    try: store=ReviewStore(latest_review(Path(filename)))
    except (ValueError,OSError,sqlite3.Error) as exc:
        messagebox.showerror("Unable to open review",str(exc),parent=parent)
        return None
    window=tk.Toplevel(parent)
    window.title(("Private · " if session_store.private(filename) else "") + "SpaceFinder E-book Review")
    window.geometry("1120x645")
    window.minsize(800,460)
    try: pane=ReviewPane(window,store)
    except (ValueError,OSError,sqlite3.Error) as exc:
        store.close()
        window.destroy()
        messagebox.showerror("Unable to open review",str(exc),parent=parent)
        return None
    def close():
        pane.store.close()
        window.destroy()
    window.protocol("WM_DELETE_WINDOW",close)
    if automatic and analysis_is_due(pane.store.path):
        window.after_idle(lambda: pane.refresh_analysis(quiet=True))
    return window,pane


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("review_db",nargs="?")
    args=p.parse_args()
    root=tk.Tk();root.withdraw()
    result=show_review(root,args.review_db)
    if result:
        window,pane=result
        window.bind("<Destroy>",lambda event:root.after_idle(root.quit) if event.widget is window else None,add="+")
        root.mainloop()
    root.destroy()
