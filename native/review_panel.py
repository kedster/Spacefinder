"""Interactive AI Review for a snapshot of the desktop search."""
from concurrent.futures import CancelledError
import gc
import queue
import time
from pathlib import Path
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from features import human
import media_library as lib
import media_models
import music_catalog
import music_art
import enrichment


def run_job(events, task, args, cancel, moving):
    """No Tk objects or main-thread database connections enter a worker."""
    try:
        result = task(*args, cancel, lambda text: events.put(("progress", text)))
    except CancelledError:
        events.put(("error", "Stopped. Completed suggestions are saved."))
    except lib.ReviewError as exc:
        events.put(("error", str(exc)))
    except Exception:
        events.put(("error", "Move interrupted. Check Move history and retry the index update."
                    if moving else "Stopped." if cancel.is_set() else
                    "Could not finish. Check the index, review database and local model service."))
    else:
        events.put(("done", result))


def load(selection, offset, cancel, progress):
    rows, more = lib.get_page(selection, offset, cancel)
    with lib.library(selection.index) as db:
        metadata = {row.path: lib.enrichment(db, row) for row, _ in rows}
    summary = None
    if not offset and selection.route in ("Music", "Audio") and not cancel.is_set():
        summary, _ = enrichment.explain(selection, cancel, progress)
    return rows, more, metadata, summary


def discover(events, cancel):
    try:
        events.put(media_models.discover_models(cancel=cancel))
    except Exception:
        events.put([])


def readonly(parent, height):
    frame = ttk.Frame(parent)
    frame.pack(fill="both", expand=True)
    text = tk.Text(frame, width=28, height=height, state="disabled", wrap="word",
                   font="TkDefaultFont", padx=8, pady=6, exportselection=False)
    bar = ttk.Scrollbar(frame, command=text.yview)
    bar.pack(side="right", fill="y")
    text.configure(yscrollcommand=bar.set)
    text.pack(fill="both", expand=True)
    return text


def write(widget, value):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")
    widget.yview_moveto(0)


def coverage(info):
    required = enrichment.REQUIRED[info["route"]].split()
    gaps = enrichment.missing(info["route"], info["fields"], info["tags"], info["cover"])
    count = len(required) - len(gaps)
    return count, len(required), gaps


def depth_label(info):
    if not info:
        return "Not processed"
    if info["state"] == "Unavailable":
        return "Unavailable"
    count, total, _ = coverage(info)
    return f"{count*100//total}% {info['state']}"


def list_window(owner, title, summary, fetch, render):
    dialog = tk.Toplevel(owner)
    dialog.title(title)
    dialog.transient(owner)
    dialog.geometry("870x560")
    dialog.minsize(540, 360)
    frame = ttk.Frame(dialog, padding=12)
    frame.pack(fill="both", expand=True)
    heading = ttk.Label(frame, text=summary, justify="left", wraplength=790)
    heading.pack(fill="x", pady=(0, 8))
    footer = ttk.Frame(frame)
    footer.pack(side="bottom", fill="x", pady=(8, 0))
    text = readonly(frame, 12)
    position = ttk.Label(footer)

    def show(start):
        rows = fetch(start)
        write(text, "\n\n".join(render(r) for r in rows[:lib.PAGE]) or "No entries.")
        position.configure(text=f"Page {start//lib.PAGE+1}")
        back.configure(state="normal" if start else "disabled", command=lambda: show(start-lib.PAGE))
        forward.configure(state="normal" if len(rows)>lib.PAGE else "disabled", command=lambda: show(start+lib.PAGE))

    back = ttk.Button(footer, text="Previous")
    forward = ttk.Button(footer, text="Next")
    for item in (back, position, forward):
        item.pack(side="left", padx=3)
    ttk.Button(footer, text="Close", command=dialog.destroy).pack(side="right", padx=3)
    show(0)
    dialog.grab_set()
    return dialog, footer


class ReviewPanel(tk.Toplevel):
    def __init__(self, owner, *, music=False):
        gc.collect()
        super().__init__(owner)
        self.owner = owner
        self.private = getattr(owner, "private", False)
        self.index = str(Path(owner.db_path).absolute())
        self.title("SpaceFinder · AI Review")
        self.geometry("1140x760")
        self.minsize(820, 600)
        self.transient(owner)
        self.idle = True
        self.poll_id = self.models_id = None
        self.stop = self.stop_models = None
        self.rows = {}
        self.controls = []
        self.metadata_job = None
        self.last_worker = None
        self.review_started = None
        self.review_message = ""
        self.all_matches = tk.BooleanVar(self)
        self.content = tk.BooleanVar(self)
        self.filters = []
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        top = self.line(body)
        ttk.Label(top, text="AI Review", font=("Segoe UI", 16, "bold")).pack(side="left")
        ttk.Style(self).configure("Review.TButton", font=("Segoe UI", 10, "bold"), padding=(10, 4))
        self.compare = ttk.Button(top, text="Start AI review", command=self.analyze, style="Review.TButton")
        self.compare.pack(side="left", padx=10)
        self.controls.append(self.compare)
        self.button(top, "Use full search", lambda: self.use_search(full=True))
        self.button(top, "Session transfers" if self.private else "Move history", self.history)
        if not self.private:
            self.button(top, "Retry index update", self.retry)
        else:
            ttk.Label(top, text="PRIVATE · File changes remain. History clears on close.").pack(side="left", padx=6)
        self.scope = ttk.Label(body, wraplength=780)
        self.scope.pack(fill="x", pady=3)
        bar = self.line(body)
        self.route = self.combo(bar, lib.ROUTES)
        self.choice = self.combo(bar, ("All decisions", *lib.DECISIONS))
        self.depth = self.combo(bar, ("Any depth", "Full", "Partial", "Unavailable", "Not processed",
                                      "Measured MP3", "Music lookups"))
        self.depth.configure(width=14)
        ttk.Label(bar, text="Tag filter").pack(side="left")
        self.tag_filter = ttk.Entry(bar, width=15)
        self.tag_filter.pack(side="left", fill="x", expand=True, padx=5)
        self.tag_filter.bind("<Return>", lambda _: self.filter())
        self.button(bar, "Filter", self.filter)
        self.controls.append(self.tag_filter)

        tools = self.line(body)
        ttk.Label(tools, text="Metadata", font=("Segoe UI", 10, "bold")).pack(side="left")
        self.enrich_button = self.button(tools, "Enrich index", self.enrich)
        self.enrich_selection = self.button(tools, "Enrich selected", lambda: self.enrich(selected=True))
        self.lookup_button = self.button(tools, "Look up songs…", self.lookup_songs)
        self.stop_metadata = ttk.Button(tools, text="Stop metadata", command=self.stop_enrich, state="disabled")
        self.stop_metadata.pack(side="left", padx=3)
        self.explain_button = self.button(tools, "Why incomplete?", self.explain)
        self.meta_bar = ttk.Progressbar(tools, length=110)
        self.meta_bar.pack(side="left", fill="x", expand=True, padx=5)
        self.meta_status = ttk.Label(body, text="Metadata idle · Read local fields, artwork and tags.", wraplength=1040)
        self.meta_status.pack(fill="x")
        self.meta_status.bind("<Configure>", lambda e: self.meta_status.configure(wraplength=max(1, e.width-3)))

        setup = ttk.LabelFrame(body, text="What are you looking for?", padding=7)
        setup.pack(fill="x", pady=4)
        left = ttk.Frame(setup)
        left.pack(side="left", fill="both", expand=True, padx=(0, 8))
        self.goal = ttk.Entry(left, width=28)
        self.goal.pack(fill="x")
        ttk.Label(left, text="Optional goal. Leave blank to identify and tag items.", wraplength=340).pack(anchor="w")
        content = ttk.Checkbutton(left, text="Include content samples when supported", variable=self.content)
        content.pack(anchor="w")
        self.controls.extend([self.goal, content])
        middle = ttk.Frame(setup)
        middle.pack(side="left", fill="both", expand=True)
        self.model_label = ttk.Label(middle, text="Local models · select one or more")
        self.model_label.pack(anchor="w")
        self.models = tk.Listbox(middle, selectmode="multiple", height=4, width=32,
                                 exportselection=False, activestyle="dotbox")
        scroll = ttk.Scrollbar(middle, command=self.models.yview)
        scroll.pack(side="right", fill="y")
        self.models.configure(yscrollcommand=scroll.set)
        self.models.pack(fill="both", expand=True)
        side = ttk.Frame(setup)
        side.pack(side="right", padx=6)
        self.refresh_models = ttk.Button(side, text="Reload models", command=self.find_models)
        self.refresh_models.pack(fill="x")
        self.stop_button = ttk.Button(side, text="Stop", command=self.cancel, state="disabled")
        self.stop_button.pack(fill="x", pady=4)
        meter = self.line(body)
        self.ai_bar = ttk.Progressbar(meter, length=175)
        self.ai_bar.pack(side="right", padx=6)
        self.ai_status = ttk.Label(meter, text="AI idle · Select files, choose models and click Start AI review.")
        self.ai_status.pack(side="left", fill="x", expand=True)
        self.ai_status.bind("<Configure>", lambda e: self.ai_status.configure(wraplength=max(1, e.width-3)))

        nav = self.line(body)
        self.back = self.button(nav, "Previous", lambda: self.page(self.offset-lib.PAGE))
        self.next = self.button(nav, "Next", lambda: self.page(self.offset+lib.PAGE))
        self.button(nav, "Select page", self.select_page)
        check = ttk.Checkbutton(nav, text="Select all matches", variable=self.all_matches, command=self.selection)
        check.pack(side="left", padx=6)
        self.controls.append(check)
        self.count = ttk.Label(nav)
        self.count.pack(side="left")

        self.notice = ttk.Label(body, wraplength=786, justify="left")
        self.notice.pack(side="bottom", fill="x", pady=(6, 0))
        bottom = self.line(body, "bottom")
        self.keep = self.button(bottom, "Keep", lambda: self.edit("Keep"))
        self.button(bottom, "Skip", lambda: self.edit("Skip"))
        self.button(bottom, "Reset decision", lambda: self.edit("Unreviewed"))
        self.move = self.button(bottom, "Preview move…", self.preview)
        self.copy_files = self.button(bottom, "Preview copy…", lambda: self.preview(retain=True))
        self.art_button = self.button(bottom, "Cover art…", self.cover_options)
        ttk.Label(bottom, text="Only selected Keep files transfer.", wraplength=230).pack(side="left")
        tags = self.line(body, "bottom")
        ttk.Label(tags, text="SpaceFinder tags").pack(side="left")
        self.tags = ttk.Entry(tags)
        self.tags.pack(side="left", fill="x", expand=True, padx=5)
        self.controls.append(self.tags)
        self.button(tags, "Use suggestions", self.suggest)
        self.button(tags, "Set tags", lambda: self.edit(None))
        ttk.Label(tags, text="Your tags · separate from extracted tags").pack(side="left", padx=3)

        panes = ttk.Panedwindow(body, orient="horizontal")
        panes.pack(fill="both", expand=True, pady=5)
        listing, info = ttk.Frame(panes), ttk.Frame(panes)
        panes.add(listing, weight=3)
        panes.add(info, weight=2)
        self.tree = ttk.Treeview(listing, columns=("name", "type", "size", "depth", "ai", "decision", "tags"),
                                 show="headings", height=8, selectmode="extended")
        for key, title, width in zip(self.tree["columns"], ("File", "Type", "Size", "Metadata", "AI", "Decision", "Tags"),
                                    (152, 68, 65, 92, 88, 78, 104)):
            self.tree.heading(key, text=title)
            self.tree.column(key, minwidth=52, width=width)
        self.tree.bind("<<TreeviewSelect>>", self.selection)
        self.tree.bind("<Control-a>", self.select_page)
        listing.rowconfigure(0, weight=1)
        listing.columnconfigure(0, weight=1)
        vertical = ttk.Scrollbar(listing, command=self.tree.yview)
        horizontal = ttk.Scrollbar(listing, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        self.detail = readonly(info, 9)
        self.find_models()
        self.use_search(music=music)
        self.monitor_metadata()

    @staticmethod
    def line(parent, side="top"):
        frame = ttk.Frame(parent)
        frame.pack(side=side, fill="x", pady=3)
        return frame

    def button(self, frame, text, command):
        button = ttk.Button(frame, text=text, command=command)
        button.pack(side="left", padx=3)
        self.controls.append(button)
        return button

    def combo(self, bar, values):
        box = ttk.Combobox(bar, state="readonly", values=values, width=17)
        box.current(0)
        box.pack(side="left", padx=(0, 6))
        box.bind("<<ComboboxSelected>>", lambda _: self.filter())
        self.controls.append(box)
        return box

    def find_models(self):
        self.refresh_models.state(["disabled"])
        self.model_label.configure(text="Finding local Ollama models…")
        self.stop_models = threading.Event()
        self.found = queue.Queue()
        threading.Thread(target=discover, args=(self.found, self.stop_models), daemon=True).start()
        self.models_id = self.after(80, self.receive_models)

    def receive_models(self):
        self.models_id = None
        try:
            models = self.found.get_nowait()
        except queue.Empty:
            self.models_id = self.after(100, self.receive_models)
            return
        self.models.delete(0, "end")
        for model in models:
            self.models.insert("end", model)
        if models:
            self.models.selection_set(models.index("mistral:latest") if "mistral:latest" in models else 0)
        self.model_label.configure(text=f"{len(models)} local models · click to toggle" if models
                                   else "No local models · check Ollama")
        self.refresh_models.state(["!disabled"])

    def job(self, title, task, args, callback, *, moving=False):
        if not self.idle:
            return
        self.idle = False
        self.owner._moving_media = moving
        self.notice.configure(text=title)
        self.stop = threading.Event()
        self.stop_button.state(["!disabled"])
        for control in self.controls:
            control.state(["disabled"])
        self.events = queue.Queue()
        self.callback = callback
        threading.Thread(target=run_job, args=(self.events, task, args, self.stop, moving),
                         daemon=not moving).start()
        self.poll_id = self.after(50, self.poll)

    def poll(self):
        self.poll_id = None
        while True:
            try:
                kind, data = self.events.get_nowait()
            except queue.Empty:
                self.poll_id = self.after(60, self.poll)
                return
            if kind == "progress":
                if isinstance(data, lib.ReviewProgress):
                    self.review_message = data.text
                    if data.total:
                        self.ai_bar.stop()
                        self.ai_bar.configure(mode="determinate", maximum=data.total, value=data.saved)
                    self.show_review()
                else:
                    self.notice.configure(text=data)
                continue
            self.idle = True
            self.owner._moving_media = False
            self.stop_button.state(["disabled"])
            for control in self.controls:
                control.state(["!disabled"])
            self.nav()
            if self.review_started is not None:
                self.review_started = None
                self.ai_status.configure(text=data)
                if str(self.ai_bar["mode"]) == "indeterminate":
                    self.ai_bar.stop()
                    self.ai_bar.configure(mode="determinate", value=0)
                self.stop_button.configure(text="Stop")
                self.models.configure(state="normal")
                self.refresh_models.state(["!disabled"])
            if kind == "error":
                self.notice.configure(text=data)
            else:
                self.callback(data)
            return

    def cancel(self):
        self.stop.set()
        if self.review_started is not None:
            self.review_message = "Stopping AI review · Saved results will be kept"
        self.notice.configure(text="Stopping after the current operation…")

    def close(self):
        if self.owner._moving_media:
            self.cancel()
            return
        self.destroy()

    def destroy(self):
        for cancel in (self.stop, self.stop_models):
            if cancel:
                cancel.set()
        if self.metadata_job:
            self.owner.after_cancel(self.metadata_job)
        for job in (self.poll_id, self.models_id):
            if job:
                self.after_cancel(job)
        super().destroy()

    def use_search(self, full=False, music=False):
        self.base = lib.stamp(self.owner.db)
        selected = () if full or music else self.owner.tree.selection()
        self.initial = tuple(self.owner._result_rows[i] for i in selected if i in self.owner._result_rows)
        self.args = {} if music else self.owner.search_args()
        self.route.set("Music" if music else "All types")
        self.choice.current(0)
        self.depth.current(0)
        self.tag_filter.delete(0, "end")
        label = (f"{len(self.initial):,} selected main-window results" if self.initial else
                 "Current search and filters · " + (self.args.get("query") or "All matching files"))
        self.scope.configure(text=("All indexed music · Filter by artist, album, song title, genre or year."
                                   if music else label + "  ·  Use full search to include every page of the main search."))
        self.filter()

    def show_review(self):
        if self.review_started is not None:
            elapsed = int(time.monotonic() - self.review_started)
            self.ai_status.configure(text=f"AI · {self.review_message} · {elapsed//60}:{elapsed%60:02d}")

    def monitor_metadata(self):
        self.show_review()
        worker = getattr(self.owner.scanner, "enricher", None) or self.owner.enricher
        active = bool(worker and worker.is_alive())
        self.stop_metadata.configure(state="normal" if active and not worker.stop.is_set() else "disabled")
        if self.idle:
            for button in (self.enrich_button, self.enrich_selection, self.lookup_button, self.art_button):
                button.configure(state="disabled" if active else "normal")
        if worker and (active or self.last_worker is not worker):
            self.last_worker = worker
            done, total = worker.pass_progress
            if active and not total:
                if str(self.meta_bar["mode"]) != "indeterminate":
                    self.meta_bar.configure(mode="indeterminate")
                    self.meta_bar.start()
            else:
                self.meta_bar.stop()
                self.meta_bar.configure(mode="determinate", maximum=max(total, 1), value=done)
            elapsed = int(time.monotonic() - worker.started)
            label = "Stopping metadata…" if active and worker.stop.is_set() else worker.status
            self.meta_status.configure(text=f"{label} · {elapsed}s" if active else label)
        self.metadata_job = self.owner.after(180, self.monitor_metadata)

    def stop_enrich(self):
        worker = getattr(self.owner.scanner, "enricher", None) or self.owner.enricher
        if worker and worker.is_alive():
            worker.cancel()
            self.meta_status.configure(text="Stopping metadata after the current file…")

    def explain(self):
        if not self.current():
            return
        def show(result):
            summary, lines = result
            self.notice.configure(text=summary)
            if not self.stop.is_set():
                list_window(self, "Why metadata is incomplete", summary,
                            lambda i: lines[i:i+lib.PAGE+1], str)
        self.job("Checking saved fields across all matching pages…", enrichment.explain,
                 (self.scope_rows,), show)

    def cover_options(self):
        if not self.current() or not self.idle:
            return
        keys = self.tree.selection()
        if self.all_matches.get() or len(keys) != 1 or self.rows[keys[0]][0].category != "Audio":
            self.notice.configure(text="Select one song to manage its artwork.")
            return
        row = self.rows[keys[0]][0]
        old = self.metadata.get(row.path)
        if not old:
            self.notice.configure(text="Use Enrich selected before choosing artwork.")
            return
        dialog = tk.Toplevel(self)
        dialog.title("Cover art")
        dialog.transient(self)
        source = old["fields"].get("cover_source", "No artwork")
        ttk.Label(dialog, wraplength=430, padding=12, text=(
            f"{row.name}\n{source}\n\nChoose a PNG or JPEG to save a thumbnail in SpaceFinder. "
            "Your choice takes priority over future searches. A locally generated sleeve stays "
            "provisional and can be replaced by verified artwork. Use Look up songs to enable retries."
        )).pack(fill="x")

        def change(action):
            path = None
            if action == "upload":
                path = filedialog.askopenfilename(parent=dialog, title="Choose cover for this song",
                                                  filetypes=[("Cover art", "*.jpg *.jpeg *.png")])
                if not path:
                    return
            dialog.destroy()
            if self.current():
                self.job("Updating cover art…", music_art.change, (self.index, row, action, path), self.updated)

        for text, action in (("Choose image…", "upload"), ("Generate locally", "generate"),
                             ("Stop automatic artwork checks", "stop")):
            ttk.Button(dialog, text=text, command=lambda a=action: change(a),
                       state="disabled" if action == "generate" and old["cover"] else "normal"
                       ).pack(fill="x", padx=12, pady=5)
        dialog.grab_set()

    def lookup_songs(self):
        if not self.idle or not self.current():
            return
        if self.all_matches.get() or not self.tree.selection():
            self.notice.configure(text="Highlight public songs on this page. Turn off Select all matches first.")
            return
        tracks = [self.rows[k][0] for k in self.tree.selection()]
        tracks = [r for r in tracks if r.category == "Audio" and not r.system
                  and (self.metadata.get(r.path) or {}).get("state") != "Full"]
        if not tracks:
            self.notice.configure(text="Select music that still has missing fields.")
            return
        dialog = tk.Toplevel(self)
        dialog.title("Look up public songs")
        dialog.transient(self)
        ttk.Label(dialog, padding=10, wraplength=720, text=(
            "Review the public artist and title for each song. Remove private names. "
            "Deezer receives these searches. SpaceFinder compares previews locally. "
            "For a live version you can supply an artist’s YouTube video ID instead. "
            "Only that ID goes to YouTube. No files or paths are uploaded. "
            "Audio matches can fill gaps and correct reversed artist/title tags in the index. "
            "Your files stay unchanged. Missing covers get a provisional sleeve generated locally."
        )).pack(fill="x")
        area = ttk.Frame(dialog)
        area.pack(fill="both", expand=True)
        canvas = tk.Canvas(area, width=750, height=min(380, 55+len(tracks)*36), highlightthickness=0)
        scroll = ttk.Scrollbar(area, orient="vertical", command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(fill="both", expand=True)
        table = ttk.Frame(canvas)
        canvas.create_window(0, 0, anchor="nw", window=table)
        table.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        for col, label in enumerate(("Use", "Artist or credited artists", "Song and version", "Video ID (optional)")):
            ttk.Label(table, text=label).grid(row=0, column=col, sticky="w", padx=5)
        inputs = {}
        for i, row in enumerate(tracks, 1):
            fields = (self.metadata.get(row.path) or {}).get("fields", {})
            enabled = tk.BooleanVar(dialog, True)
            ttk.Checkbutton(table, variable=enabled).grid(row=i, column=0)
            values = [tk.StringVar(dialog, x) for x in music_catalog.hint(row, fields)]
            for col, value in enumerate(values, 1):
                ttk.Entry(table, textvariable=value, width=18 if col == 3 else 30).grid(
                    row=i, column=col, padx=5, pady=4)
            inputs[row] = enabled, values

        def start():
            queries = {r: tuple(v.get().strip() for v in values)
                       for r, (enabled, values) in inputs.items() if enabled.get()}
            if not queries or not all(music_catalog.approved(q) for q in queries.values()):
                messagebox.showwarning("Check public searches",
                    "Choose songs and enter an artist and title or credited artist list. "
                    "Use only an 11-character ID for videos. Remove paths and links.", parent=dialog)
                return
            repeat_art = retry.get()
            dialog.destroy()
            if self.current() and not (self.owner.enricher and self.owner.enricher.is_alive()):
                self.owner.enrich_index(music_only=True, selection=tuple(queries), queries=queries,
                                        repeat_art=repeat_art)

        retry = tk.BooleanVar(dialog, False)
        if not self.private:
            ttk.Checkbutton(dialog, variable=retry,
                            text="Retry these public searches for missing covers during future enrichment (once a day at most)"
                            ).pack(anchor="w", padx=10, pady=4)
        else:
            ttk.Label(dialog, text="Private window · Online searches leave this computer. No automatic retries.").pack()
        footer = self.line(dialog)
        ttk.Button(footer, text="Look up checked songs", command=start).pack(side="right", padx=8, pady=8)
        ttk.Button(footer, text="Cancel", command=dialog.destroy).pack(side="right")
        dialog.grab_set()

    def enrich(self, selected=False):
        if self.owner.enricher and self.owner.enricher.is_alive():
            self.notice.configure(text="Metadata is already running. See the progress bar above.")
            return
        if self.current():
            if selected:
                spec = self.selection_spec()
                if spec:
                    self.owner.enrich_index(selection=spec)
                    self.notice.configure(text="Reading selected files locally. Results will refresh when finished.")
                return
            music = self.route.get() == "Music"
            self.owner.enrich_index(music_only=music)
            self.notice.configure(text=("Reading all indexed music." if music else "Reading indexed media.") +
                                  " Results will refresh when finished.")

    def filter(self):
        if not self.idle:
            return
        label = "Enrich session" if self.private else "Enrich index"
        self.enrich_button.configure(text="Enrich all music" if self.route.get() == "Music" else label)
        self.title(("PRIVATE · " if self.private else "") + "SpaceFinder · " +
                   ("Music review" if self.route.get() == "Music" else "AI Review"))
        self.scope_rows = lib.Selection(self.index, self.args, self.route.get(), self.choice.get(),
                                        self.tag_filter.get().strip(), self.initial, self.depth.get())
        self.page(0)

    def current(self):
        if self.owner.scanner or self.base != lib.stamp(self.owner.db):
            self.notice.configure(text="Index busy or changed. Wait for the scan, then use full search.")
            return False
        if self.tag_filter.get().strip() != self.scope_rows.tag:
            self.notice.configure(text="Apply your tag filter before continuing.")
            return False
        return True

    def page(self, offset, message="", retain=None, keep_all=False):
        self.offset = max(0, offset)
        self.more = False
        self.rows = {}
        self.tree.delete(*self.tree.get_children())
        self.all_matches.set(False)
        write(self.detail, "Select a file to inspect its path, tags and individual model answers.")

        def render(result):
            rows, self.more, self.metadata, summary = result
            if summary and not self.owner.enricher:
                self.meta_status.configure(text=summary + " · Saved metadata")
            if not rows and self.offset and not self.stop.is_set():
                self.page(0, message)
                return
            for i, (row, data) in enumerate(rows):
                state, tags, _, answers = data
                key = str(i)
                self.rows[key] = row, data
                info = self.metadata.get(row.path)
                depth = depth_label(info)
                verdicts = {"Unavailable" if a["evidence"] == "unavailable"
                            else a["verdict"].replace("_", " ").capitalize() for a in answers}
                ai = "Mixed" if len(verdicts)>1 else next(iter(verdicts), "Not run")
                self.tree.insert("", "end", iid=key,
                                 values=(row.name, row.category, human(row.size), depth, ai, state, tags))
                if retain and row.path in retain:
                    self.tree.selection_add(key)
            self.all_matches.set(bool(rows and keep_all))
            self.selection()
            self.nav()
            self.notice.configure(text="Stopped." if self.stop.is_set() else message or
                                  ("Select files to review, or choose Select all matches for every page."
                                   if rows else "No matches. Change the filters or reload the main search."))

        self.job("Reading the search index…", load, (self.scope_rows, self.offset), render)

    def nav(self):
        self.back.configure(state="normal" if self.offset else "disabled")
        self.next.configure(state="normal" if self.more else "disabled")

    def select_page(self, event=None):
        if self.idle:
            self.all_matches.set(False)
            self.tree.selection_set(self.tree.get_children())
        return "break"

    def selection(self, event=None):
        selected = self.tree.selection()
        label = "Every page selected" if self.all_matches.get() else f"{len(selected):,} selected"
        self.count.configure(text=f"Page {self.offset//lib.PAGE+1} · {label}")
        if not selected or selected[0] not in self.rows:
            return
        row, (state, tags, target, answers) = self.rows[selected[0]]
        lines = [row.path, f"{state} · {tags or 'No tags'}"]
        if answers:
            lines.append(target)
            for answer in answers:
                lines.append(f"{answer['model']}  ·  {answer['verdict']}\n{answer['reason']}\n"
                             f"Evidence · {answer['evidence']}\nTags · {', '.join(answer['tags']) or 'None'}")
        info = self.metadata.get(row.path)
        if info:
            fields = info["fields"]
            count, total, lacks = coverage(info)
            lines.append(f"{info['route']} · {depth_label(info)} · {count}/{total} required fields · Pass {info['lap']}\n" +
                         ("Missing " + ", ".join(lacks) if lacks else "All required fields present."))
            if fields.get("duration_source"):
                seconds = round(fields["duration"])
                lines.append(f"Duration · {seconds//60}:{seconds%60:02d} · {fields['duration_source']}")
            lines.append("Extracted tags · " + (info["tags"] or "None"))
            lines.extend(f"{key.replace('_', ' ').title()} · {value}" for key, value in fields.items()
                         if key not in ("tags", "excerpt", "duration_source")
                         and not (key == "duration" and fields.get("duration_source")))
        elif row.extension in enrichment.ROUTES:
            lines.append(f"Select {self.enrich_button['text']} to read embedded metadata.")
        if not answers:
            lines.append("No model review yet. Click Start AI review.")
        write(self.detail, "\n\n".join(lines))
        self.artwork = None
        if info and info["cover"]:
            try:
                from io import BytesIO
                from PIL import Image, ImageTk
                with Image.open(BytesIO(info["cover"]), formats=("PNG", "JPEG")) as image:
                    if image.width * image.height > 1_000_000:
                        return
                    image.thumbnail((126, 126))
                    self.artwork = ImageTk.PhotoImage(image, master=self)
                self.detail.configure(state="normal")
                self.detail.insert("1.0", "\n")
                self.detail.image_create("1.0", image=self.artwork)
                self.detail.yview_moveto(0)
            except (ImportError, ValueError, OSError, tk.TclError):
                pass
            finally:
                self.detail.configure(state="disabled")

    def selection_spec(self):
        if not self.idle or not self.current():
            return
        if self.all_matches.get() and self.rows:
            return self.scope_rows
        rows = tuple(self.rows[k][0] for k in self.tree.selection())
        if not rows:
            self.notice.configure(text="Select files or choose Select all matches first.")
        return rows

    def suggest(self):
        selected = self.tree.selection()
        if len(selected) != 1 or self.all_matches.get():
            self.notice.configure(text="Select one file to copy its suggested tags.")
            return
        answers = self.rows[selected[0]][1][-1]
        tags = list(dict.fromkeys(t for a in answers for t in a["tags"]))
        if not tags:
            self.notice.configure(text="No suggested tags on this file.")
            return
        self.tags.delete(0, "end")
        self.tags.insert(0, ", ".join(tags))

    def updated(self, message):
        selected = {self.rows[k][0].path for k in self.tree.selection()}
        self.page(self.offset, message, selected, self.all_matches.get() and
                  self.scope_rows.decision == "All decisions" and not self.scope_rows.tag)

    def enrichment_finished(self, message):
        worker = self.owner.enricher
        if worker:
            self.meta_bar.stop()
            done, total = worker.pass_progress
            self.meta_bar.configure(mode="determinate", maximum=max(1,total), value=done)
            self.meta_status.configure(text=message)
            if worker.partial or worker.unavailable:
                message = "Some fields are still missing. Choose Why incomplete? for counts and reader messages."
        # A newly committed scan invalidates directory IDs and every previous selection.
        current = lib.stamp(self.owner.db)
        if self.base == current:
            if self.current():
                self.updated(message)
            return
        self.base = current
        self.initial = ()
        music = self.route.get() == "Music"
        self.args = {} if music else self.owner.search_args()
        self.scope.configure(text="All indexed music · Updated after scan." if music else
                             "Updated main search after scan · Previous selection cleared.")
        self.scope_rows = lib.Selection(self.index, self.args, self.route.get(), self.choice.get(),
                                        self.tag_filter.get().strip(), completion=self.depth.get())
        self.page(0, message)

    def edit(self, decision):
        spec = self.selection_spec()
        if not spec:
            return
        tags = None
        if decision is None:
            try:
                tags = lib.parse_tags(self.tags.get())
            except lib.ReviewError as exc:
                self.notice.configure(text=str(exc))
                return
        if self.all_matches.get() or decision is None:
            scope = "all matches across every page" if self.all_matches.get() else f"{len(spec):,} selected files"
            change = f"Set {decision}" if decision else f"Replace your tags with “{tags}”" if tags else "Clear your tags"
            if not messagebox.askyesno("Update local metadata", f"{change} for {scope}?", parent=self):
                return
        self.job("Saving review metadata…", lib.edit, (self.index, spec, decision, tags), self.updated)

    def analyze(self):
        if not self.idle or not self.current():
            return
        if not self.rows:
            self.ai_status.configure(text="No files match the current search. Change the filters first.")
            return
        ask_all = not self.all_matches.get() and not self.tree.selection()
        spec = self.scope_rows if ask_all else self.selection_spec()
        target = self.goal.get().strip()
        if not target:
            target = ("Identify music tracks and suggest artist, album and genre tags from the supplied evidence."
                      if self.route.get() in ("Music", "Audio") else
                      "Identify the type and subject of each file and suggest tags from the available evidence.")
        models = [self.models.get(i) for i in self.models.curselection()]
        if not models or self.models_id:
            self.ai_status.configure(text="Select a local model first. If the list is empty, check Ollama and reload.")
            return
        if len(target)>1000 or "/" in target or "\\" in target:
            self.ai_status.configure(text="Describe your target in up to 1,000 characters without paths.")
            return
        evidence = "names and extracted metadata" + (" plus supported content samples" if self.content.get() else "")
        scope = ("all matching files across every page" if isinstance(spec, lib.Selection)
                 else f"{len(spec):,} selected files")
        lead = "No rows selected. " if ask_all else ""
        if messagebox.askyesno("Start AI review", f"{lead}Review {scope} with {len(models)} local model(s)?\n\n"
                               f"{target}\n\nOllama receives {evidence}. This replaces previous suggestions. "
                               "Your tags and decisions stay unchanged.", parent=self, default="no"):
            self.review_started = time.monotonic()
            self.review_message = "Counting selected files…"
            self.show_review()
            self.ai_bar.configure(mode="indeterminate")
            self.ai_bar.start()
            self.stop_button.configure(text="Stop AI review")
            self.models.configure(state="disabled")
            self.refresh_models.state(["disabled"])
            self.job("Reviewing…", lib.analyze, (self.index, spec, target, models, self.content.get()), self.updated)

    def preview(self, retain=False):
        from functools import partial
        spec = self.selection_spec()
        if not spec:
            return
        folder = filedialog.askdirectory(parent=self, title="Destination for kept files", mustexist=True)
        if folder:
            self.job("Checking destination and files…", partial(lib.prepare, retain=retain), (self.index, spec, folder),
                     lambda result: self.show_plan(folder, result))

    def show_plan(self, folder, result):
        rows, plan, ignored = result
        if self.stop.is_set():
            self.notice.configure(text="Preview canceled. No files moved.")
            return
        count = sum(not item.reason for item in plan)
        flagged = sum(bool(item.warnings) and not item.reason for item in plan)
        size = sum(item.size for item in plan if not item.reason)
        retain = bool(plan and plan[0].retain)
        verb = "Copy" if retain else "Move"
        summary = (f"{verb} {count:,} files · {human(size)} · {len(plan)-count:,} blocked · {ignored:,} not marked Keep\n"
                   f"Destination · {folder}\n{flagged:,} flagged · Existing names get numbered copies. No overwrites. "
                   "Checked current results, transfers and occupied names. Other copies may exist. ")
        summary += ("Private session only. Transfer history clears on close." if self.private else
                    "Files outside scan targets remain in Move history.")
        self.notice.configure(text="Review the plan before transferring any files.")
        display = sorted(plan, key=lambda r: not r.warnings)
        dialog, footer = list_window(self, "Preview " + verb.lower(), summary, lambda i: display[i:i+lib.PAGE+1],
                                     lambda r: "\n".join((f"{r.reason or r.method} · {human(r.size)}",
                                                           r.source, f"→ {r.destination}", *r.warnings)))
        include = tk.BooleanVar(dialog, False)

        def update_count():
            amount = count if include.get() else count - flagged
            button.configure(text=f"{verb} {amount:,} files", state="normal" if amount else "disabled")

        def approve():
            if not self.current():
                dialog.destroy()
                return
            approved = tuple(p for p in plan if include.get() or not p.warnings)
            amount = sum(not item.reason for item in approved)
            warning = f"Includes {flagged:,} flagged files. Existing copies stay in place.\n" if flagged and include.get() else ""
            effect = "Originals will stay in place." if retain else "The originals will be removed from their current folders."
            after = ("Only this private view will change. No rescan or saved recovery log." if self.private
                     else "SpaceFinder will update the index afterward.")
            if not messagebox.askyesno("Confirm " + verb.lower(), f"{verb} {amount:,} files to {folder}?\n\n{warning}{effect} "
                                       + after, parent=dialog, default="no"):
                return
            dialog.destroy()
            self.owner.stop_enrichment()
            self.job("Transferring kept files…", lib.migrate, (self.index, rows, approved), self.finished, moving=True)

        button = ttk.Button(footer, command=approve)
        button.pack(side="right")
        if flagged:
            ttk.Checkbutton(footer, text=f"Include {flagged:,} flagged files", variable=include,
                            command=update_count).pack(side="right", padx=6)
        update_count()

    def finished(self, result):
        results, receipt = result
        moved = sum(r.status == "moved" for r in results)
        copied = sum(r.status == "duplicated" for r in results)
        message = f"{moved:,} moved · {copied:,} copied · {len(results)-moved-copied:,} incomplete. "
        if receipt and receipt["state"] in ("ready", "private"):
            if self.private:
                message += f"Private view updated · {receipt['outside']:,} outside this view · No rescan."
            else:
                message += (f"Index updated · {receipt['indexed']:,} added · {receipt['outside']:,} outside targets · "
                            f"{receipt['excluded']:,} filtered out.")
            self.owner.load_index(restore_settings=False, operation="Transfer complete")
            self.base = lib.stamp(self.owner.db)
            self.initial = ()
            self.args = self.owner.search_args()
            self.scope_rows = lib.Selection(self.index, self.args, self.route.get(), self.choice.get(),
                                            self.tag_filter.get().strip(), completion=self.depth.get())
            self.scope.configure(text="Use Session transfers for destination paths." if self.private else
                                 "Updated main search after move · Use Move history for destination paths.")
            self.page(0, message)
        else:
            if receipt or moved or copied:
                message += ("Private results may be stale. Check Session transfers." if self.private else
                            "Index update incomplete. Check Move history, retry or rescan.")
                self.owner.status.set(message)
            self.notice.configure(text=message)
        if results:
            list_window(self, "Transfer results", message, lambda i: results[i:i+lib.PAGE+1],
                        lambda r: f"{r.status} · {r.reason or r.item.method}\n{r.item.source}\n→ {r.item.destination}")

    def history(self):
        list_window(self, "Session transfers" if self.private else "Move history",
                    "Only in memory. Check both paths before closing." if self.private else
                    "Local move log. Check both paths for interrupted or copied entries. Retry updates the index for confirmed moves.",
                    lambda i: lib.history(self.index, i),
                    lambda r: f"{r[0]} · {r[3] or 'No tags'}\n{r[1]}\n→ {r[2]}" +
                    (f"\nTemporary copy · {r[4]}" if r[4] and r[0]=='planned' else ""))

    def retry(self):
        if not self.owner.scanner:
            index = self.index
            self.job("Checking confirmed moves…", lambda cancel, progress: lib.repair(index), (),
                     lambda r: self.finished(([], r)) if r else self.notice.configure(text="No pending index updates."),
                     moving=True)
