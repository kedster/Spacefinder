"""Spacefinder helpers: thumbnails, previews, duplicate and similar-image finders, file owners."""
import base64
import hashlib
import io
import itertools
import os
import queue
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from tkinter import ttk

from windows_disk import io_path

# Keep optional binary wheels outside the archive and the system Python.
# Resolve beside the loaded app, never relative to a selected scan folder.
_app_dir = Path(getattr(__loader__, "archive", __file__)).resolve().parent
_readers = _app_dir / ".spacefinder-runtime" / "readers"
if _readers.is_dir():
    sys.path.insert(0, str(_readers))
    if (_readers / "tessdata" / "eng.traineddata").is_file():
        os.environ.setdefault("SPACEFINDER_TESSDATA", str(_readers / "tessdata"))

try:
    from PIL import Image
except ImportError:  # Pillow is optional
    Image = None

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
THUMB_DIR = os.path.join(os.path.expanduser("~"), ".spacefinder", "thumbs")
IMG_EXTS = set("jpg jpeg png gif bmp webp tif tiff ico".split())
VIDEO_EXTS = set("mp4 mkv avi mov wmv flv webm m4v mpg mpeg ts m2ts 3gp vob".split())
TEXT_EXTS = set("txt md py js ts c cpp h cs java go rs html css json xml yml yaml sh bat ps1 csv log ini cfg toml".split())


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def ext_of(path):
    return os.path.splitext(path)[1][1:].lower()


class DirPaths:
    """Resolve paths with bounded caching, including pre-upgrade indices."""

    def __init__(self, db):
        from scan_core import is_current
        self.db = db
        self.modern = is_current(db)
        self.path = lru_cache(maxsize=4096)(self._resolve)

    def _resolve(self, did):
        if self.modern:
            row = self.db.execute("SELECT path FROM dirs WHERE id=?", (did,)).fetchone()
            return row[0] or "" if row else ""
        chain = []
        while did > 0:
            row = self.db.execute("SELECT parent,name FROM dirs WHERE id=?", (did,)).fetchone()
            if not row:
                break
            did, name = row
            chain.append(name)
        return os.path.join(*reversed(chain)) if chain else ""


# ---- thumbnails ----
def _pil_thumb(path, size):
    try:
        with Image.open(io_path(path)) as im:
            im.draft("RGB", (size * 2, size * 2))
            im.thumbnail((size, size))
            im = im.convert("RGBA" if "A" in im.getbands() or "transparency" in im.info else "RGB")
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return buf.getvalue()
    except Exception:
        return None


def _ffmpeg_thumb(path, size):
    for seek in ("3", "0"):
        try:
            out = subprocess.run(
                [FFMPEG, "-v", "error", "-ss", seek, "-i", path, "-frames:v", "1",
                 "-vf", f"scale='min({size},iw)':-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                capture_output=True, timeout=20, creationflags=NOWIN).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        if out:
            return out
    return None


def render_thumb(path, size, *, private=False):
    if private:
        return _render(path, size)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    key = hashlib.md5(f"{path}|{size}|{mtime}".encode("utf-8", "replace")).hexdigest()
    cache_file = os.path.join(THUMB_DIR, key + ".png")
    try:
        with open(cache_file, "rb") as f:
            return f.read()
    except OSError:
        pass
    data = _render(path, size)
    if data:
        try:
            os.makedirs(THUMB_DIR, exist_ok=True)
            with open(cache_file, "wb") as f:
                f.write(data)
        except OSError:
            pass
    return data


def _render(path, size):
    ext = ext_of(path)
    if ext in IMG_EXTS and Image:
        return _pil_thumb(path, size)
    if ext in VIDEO_EXTS and FFMPEG:
        return _ffmpeg_thumb(path, size)


class Thumbs:
    """Background thumbnail loader; callbacks run on the Tk thread."""

    def __init__(self, root):
        self.root = root
        self.cache = {}
        self.waiting = {}
        self.done = queue.Queue()
        self.pool = ThreadPoolExecutor(4)
        self.poll_job = None

    def get(self, path, size, cb=None):
        key = (path, size)
        img = self.cache.get(key)
        if img is not None:
            return img or None
        if cb is None:
            return None
        if key in self.waiting:
            self.waiting[key].append(cb)
            return None
        self.waiting[key] = [cb]
        self.pool.submit(self._work, self.done, key, getattr(self.root, "private", False) is True)
        if self.poll_job is None:
            self.poll_job = self.root.after(80, self._pump)
        return None

    @staticmethod
    def _work(done, key, private=False):
        # A slow render can finish after the desktop closes. Only retain
        # the output queue and the path, never the Tk root or callbacks.
        done.put((key, render_thumb(*key, private=True) if private else render_thumb(*key)))

    def close(self):
        if self.poll_job is not None:
            self.root.after_cancel(self.poll_job)
            self.poll_job = None
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.waiting.clear()
        self.cache.clear()

    def _pump(self):
        try:
            while True:
                key, data = self.done.get_nowait()
                img = None
                if data:
                    try:
                        img = tk.PhotoImage(data=base64.b64encode(data))
                    except tk.TclError:
                        img = None
                if len(self.cache) > 5000:
                    self.cache.clear()
                self.cache[key] = img or False
                for cb in self.waiting.pop(key, []):
                    if img:
                        try:
                            cb(img)
                        except tk.TclError:
                            pass
        except queue.Empty:
            pass
        self.poll_job = self.root.after(80, self._pump) if self.waiting else None


# ---- preview helpers ----
def read_text(path, limit=4000):
    if ext_of(path) not in TEXT_EXTS:
        return None
    try:
        with open(io_path(path), "rb") as f:
            data = f.read(limit)
    except OSError:
        return None
    return None if b"\0" in data else data.decode("utf-8", "replace")


def video_duration(path):
    if not FFPROBE:
        return None
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=10, creationflags=NOWIN).stdout.strip()
        secs = int(float(out))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    h, rest = divmod(secs, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}"


# ---- owners ----
_owners = {}


def _win_owner(path):
    import ctypes
    adv = ctypes.windll.advapi32
    psid, sd = ctypes.c_void_p(), ctypes.c_void_p()
    # SE_FILE_OBJECT = 1, OWNER_SECURITY_INFORMATION = 1
    if adv.GetNamedSecurityInfoW(path, 1, 1, ctypes.byref(psid), None, None, None, ctypes.byref(sd)):
        return "unknown"
    name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
    n, d, use = ctypes.c_uint32(256), ctypes.c_uint32(256), ctypes.c_uint32()
    ok = adv.LookupAccountSidW(None, psid, name, ctypes.byref(n), domain, ctypes.byref(d), ctypes.byref(use))
    ctypes.windll.kernel32.LocalFree(sd)
    return name.value if ok else "unknown"


def get_owner(path):
    owner = _owners.get(path)
    if owner is None:
        try:
            if sys.platform == "win32":
                owner = _win_owner(path)
            else:
                import pwd
                owner = pwd.getpwuid(os.stat(io_path(path)).st_uid).pw_name
        except Exception:
            owner = "unknown"
        _owners[path] = owner
    return owner


# ---- duplicate finder ----
def file_hash(path, partial):
    h = hashlib.blake2b(digest_size=16)
    try:
        with open(io_path(path), "rb") as f:
            if partial:
                h.update(f.read(65536))
            else:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
    except OSError:
        return None
    return h.digest()


def find_duplicates(connect, progress, cancel, min_size=1):
    """Returns [(wasted_bytes, title, [(path, size)])] sorted by wasted space."""
    db = connect()
    groups = []
    try:
        db.execute("BEGIN")
        paths = DirPaths(db)
        progress("Grouping files by size...")
        rows = db.execute("""SELECT dir,name,size FROM files WHERE size IN (
                                SELECT size FROM files WHERE size>=? GROUP BY size HAVING COUNT(*)>1
                             ) ORDER BY size DESC""", (min_size,))
        seen = 0
        with ThreadPoolExecutor(8) as pool:
            for size, candidates in itertools.groupby(rows, key=lambda row: row[2]):
                if cancel.is_set():
                    break
                physical_files = set()
                plist = []
                for did, name, _ in candidates:
                    if cancel.is_set():
                        break
                    path = os.path.join(paths.path(did), name)
                    try:
                        info = os.stat(io_path(path), follow_symlinks=False)
                    except OSError:
                        continue
                    if info.st_size != size or os.path.islink(io_path(path)):
                        continue
                    identity = (info.st_dev, info.st_ino)
                    if info.st_ino and identity in physical_files:
                        continue
                    if info.st_ino:
                        physical_files.add(identity)
                    plist.append(path)
                if len(plist) < 2:
                    continue
                partial = {}
                for start in range(0, len(plist), 256):
                    if cancel.is_set():
                        break
                    batch = plist[start:start + 256]
                    for path, digest in zip(batch, pool.map(lambda p: file_hash(p, True), batch)):
                        if digest is not None:
                            partial.setdefault(digest, []).append(path)
                for possible in partial.values():
                    if cancel.is_set():
                        break
                    if len(possible) < 2:
                        continue
                    full = {}
                    for start in range(0, len(possible), 256):
                        if cancel.is_set():
                            break
                        batch = possible[start:start + 256]
                        for path, digest in zip(batch, pool.map(lambda p: file_hash(p, False), batch)):
                            if digest is not None:
                                full.setdefault(digest, []).append(path)
                    if cancel.is_set():
                        break
                    for same in full.values():
                        if len(same) > 1:
                            groups.append((size * (len(same) - 1), f"{len(same)} copies of {human(size)}",
                                           [(p, size) for p in same]))
                seen += len(plist)
                progress(f"Hashed {seen:,} candidate files • {len(groups):,} duplicate groups")
    finally:
        db.close()
    groups.sort(key=lambda g: -g[0])
    return groups


# ---- similar images ----
def dhash(path):
    try:
        with Image.open(io_path(path)) as im:
            im.draft("L", (64, 64))
            px = im.convert("L").resize((9, 8), getattr(Image, "Resampling", Image).LANCZOS).tobytes()
    except Exception:
        return None
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (px[r * 9 + c] > px[r * 9 + c + 1])
    return bits


def find_similar_images(connect, progress, cancel, max_dist=5):
    """Perceptual-hash clustering; hashes are cached in the imghash table across rescans."""
    exts = sorted(IMG_EXTS - {"ico"})
    db = connect()
    try:
        db.execute("CREATE TABLE IF NOT EXISTS imghash(path TEXT PRIMARY KEY, size INTEGER, mtime REAL, h TEXT)")
        paths = DirPaths(db)
        rows = db.execute(
            f"SELECT dir, name, size, mtime FROM files WHERE size >= 5000 AND ext IN ({','.join('?' * len(exts))})",
            exts).fetchall()
        cached = {p: (s, m, h) for p, s, m, h in db.execute("SELECT path, size, mtime, h FROM imghash")}
        sizes, hashes, todo = {}, {}, []
        for did, name, size, mtime in rows:
            p = os.path.join(paths.path(did), name)
            sizes[p] = size
            c = cached.get(p)
            if c and c[0] == size and c[1] == mtime:
                hashes[p] = int(c[2], 16)
            else:
                todo.append((p, size, mtime))

        new = []
        with ThreadPoolExecutor(8) as pool:
            results = pool.map(lambda t: None if cancel.is_set() else dhash(t[0]), todo)
            for i, ((p, s, m), h) in enumerate(zip(todo, results)):
                if cancel.is_set():
                    break
                if h is not None:
                    hashes[p] = h
                    new.append((p, s, m, f"{h:x}"))
                if i % 25 == 0:
                    progress(f"Hashing images... {i:,} / {len(todo):,}")
        db.executemany("INSERT OR REPLACE INTO imghash VALUES(?,?,?,?)", new)
        db.commit()
    finally:
        db.close()

    progress("Clustering...")
    names = list(hashes)
    vals = [hashes[p] for p in names]
    root = list(range(len(names)))

    def find(i):
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    # Six chunks guarantee a shared chunk for any pair within 5 differing bits.
    bounds = [0, 11, 22, 33, 44, 54, 64]
    buckets = {}
    for i, v in enumerate(vals):
        for k in range(6):
            buckets.setdefault((k, (v >> bounds[k]) & ((1 << (bounds[k + 1] - bounds[k])) - 1)), []).append(i)
    for lst in buckets.values():
        if len(lst) < 2 or len(lst) > 300:
            continue
        for a in range(len(lst)):
            for b in range(a + 1, len(lst)):
                i, j = lst[a], lst[b]
                if bin(vals[i] ^ vals[j]).count("1") <= max_dist:
                    root[find(i)] = find(j)

    clusters = {}
    for i in range(len(names)):
        clusters.setdefault(find(i), []).append(names[i])
    groups = []
    for members in clusters.values():
        if len(members) > 1:
            files = [(p, sizes[p]) for p in members]
            wasted = sum(s for _, s in files) - max(s for _, s in files)
            groups.append((wasted, f"{len(members)} similar images", files))
    groups.sort(key=lambda g: (-len(g[2]), -g[0]))
    return groups


class FinderWindow(tk.Toplevel):
    """Runs a worker in a thread and shows its groups of files in a tree."""

    def __init__(self, master, title, worker, reveal, thumbs=None):
        super().__init__(master)
        self.title(title)
        self.geometry("950x620")
        self.reveal, self.thumbs = reveal, thumbs
        self.cancel = threading.Event()
        self._poll_id = None
        self.progress = {"text": "Starting...", "done": False}
        self.result, self.error = [], None

        top = ttk.Frame(self)
        top.pack(fill="x", padx=6, pady=4)
        self.msg = tk.StringVar(value="Starting...")
        ttk.Label(top, textvariable=self.msg).pack(side="left")
        ttk.Button(top, text="Cancel", command=self.cancel.set).pack(side="right")

        self.tree = ttk.Treeview(self, columns=("size", "folder"), show="tree headings",
                                 style="Thumb.Treeview" if thumbs else "Treeview")
        self.tree.heading("#0", text="Name")
        self.tree.heading("size", text="Size")
        self.tree.heading("folder", text="Folder")
        self.tree.column("#0", width=320)
        self.tree.column("size", width=140, anchor="e")
        self.tree.column("folder", width=450)
        sb = ttk.Scrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<Double-1>", self._open)
        self.protocol("WM_DELETE_WINDOW", self._close)

        threading.Thread(target=self._run, args=(worker,), daemon=True).start()
        self._poll()

    def _run(self, worker):
        try:
            self.result = worker(lambda t: self.progress.update(text=t), self.cancel)
        except Exception as e:
            self.error = e
        finally:
            self.progress["done"] = True

    def _close(self):
        self.destroy()

    def destroy(self):
        self.cancel.set()
        if self._poll_id is not None:
            self.after_cancel(self._poll_id)
            self._poll_id = None
        # The worker can outlive the window. Finalize the Tcl variable here
        # so a worker collecting the widget cycle never blocks waiting on Tk.
        self.msg = None
        super().destroy()

    def _poll(self):
        self._poll_id = None
        if not self.winfo_exists():
            return
        self.msg.set(self.progress["text"])
        if not self.progress["done"]:
            self._poll_id = self.after(200, self._poll)
        elif self.error:
            self.msg.set(f"Error: {self.error}")
        else:
            self._fill()

    def _fill(self):
        self.msg.set(f"{len(self.result):,} groups" + (" (cancelled, partial)" if self.cancel.is_set() else ""))
        for n, (wasted, title, files) in enumerate(self.result[:2000]):
            gid = self.tree.insert("", "end", text=title, values=(f"{human(wasted)} wasted", ""), open=n < 40)
            for path, size in files:
                folder, name = os.path.split(path)
                iid = self.tree.insert(gid, "end", text=name, values=(human(size), folder))
                if self.thumbs and ext_of(path) in IMG_EXTS and n < 100:
                    img = self.thumbs.get(path, 40, lambda im, i=iid: self._set_img(i, im))
                    if img:
                        self.tree.item(iid, image=img)

    def _set_img(self, iid, img):
        if self.winfo_exists() and self.tree.exists(iid):
            self.tree.item(iid, image=img)

    def _open(self, e):
        iid = self.tree.identify_row(e.y)
        if iid and self.tree.parent(iid):
            self.reveal(self.tree.item(iid)["values"][1], self.tree.item(iid)["text"])
