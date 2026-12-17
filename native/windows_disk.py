"""Windows volume discovery, MFT enumeration and Explorer operations."""
import ctypes
import os
import shutil
import stat
import struct
import subprocess
import sys
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

WINDOWS = sys.platform == "win32"
DIRECTORY = 0x10
REPARSE = 0x400
REF_MASK = (1 << 48) - 1


def io_path(path):
    path = os.fspath(path)
    if not WINDOWS or path.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    path = os.path.abspath(path)
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


if WINDOWS:
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    ole = ctypes.WinDLL("ole32", use_last_error=True)

    def api(dll, name, result, *arguments):
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = arguments
        return function

    drive_type = api(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
    drive_mask = api(kernel, "GetLogicalDrives", w.DWORD)
    volume_path = api(kernel, "GetVolumePathNameW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.DWORD)
    volume_info = api(kernel, "GetVolumeInformationW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.DWORD,
                      w.LPVOID, w.LPVOID, w.LPVOID, w.LPWSTR, w.DWORD)
    open_volume = api(kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID,
                      w.DWORD, w.DWORD, w.HANDLE)
    ioctl = api(kernel, "DeviceIoControl", w.BOOL, w.HANDLE, w.DWORD, w.LPVOID, w.DWORD,
                w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD), w.LPVOID)
    close_handle = api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    execute = api(shell, "ShellExecuteW", w.HINSTANCE, w.HWND, w.LPCWSTR, w.LPCWSTR,
                  w.LPCWSTR, w.LPCWSTR, ctypes.c_int)
    object_properties = api(shell, "SHObjectProperties", w.BOOL, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR)
    SHOP_FILEPATH = 0x00000002

    class RecycleInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("bytes", ctypes.c_int64), ("items", ctypes.c_int64)]

    query_recycle = api(shell, "SHQueryRecycleBinW", ctypes.c_long, w.LPCWSTR, ctypes.POINTER(RecycleInfo))


def available_drives(*, exclude=()):
    if not WINDOWS:
        return [os.path.abspath(os.sep)]
    mask = drive_mask()
    roots = [f"{chr(65 + n)}:\\" for n in range(26) if mask & (1 << n)]
    ready = []
    for root in roots:
        if root[:2].upper() in exclude:
            continue
        if drive_type(root) in (2, 3, 4, 5, 6):
            try:
                os.stat(io_path(root))
            except OSError:
                continue
            ready.append(root)
    return ready


def volume_root(path):
    path = os.path.abspath(path)
    if WINDOWS:
        buf = ctypes.create_unicode_buffer(32768)
        if volume_path(path, buf, len(buf)):
            return buf.value
        drive, _ = os.path.splitdrive(path)
        return drive.rstrip("\\") + "\\"
    while not os.path.ismount(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def volume_stats(targets):
    for root in dict.fromkeys(volume_root(target) for target in targets):
        try:
            total, used, free = shutil.disk_usage(root)
        except OSError:
            continue
        recycled = items = None
        if WINDOWS and drive_type(root) == 3:
            info = RecycleInfo()
            info.size = ctypes.sizeof(info)
            if query_recycle(root, ctypes.byref(info)) == 0:
                recycled, items = info.bytes, info.items
        yield root, total, used, free, recycled, items


class CrawlEntry:
    reference = None

    def __init__(self, entry):
        self.entry = entry
        self.name = entry.name
        self._directory = None

    def is_dir(self):
        if self._directory is None:
            self._directory = self.entry.is_dir(follow_symlinks=False)
        return self._directory

    def is_link(self):
        if self.entry.is_symlink():
            return True
        return WINDOWS and self.is_dir() and bool(self.info().st_file_attributes & REPARSE)

    def info(self):
        return self.entry.stat(follow_symlinks=False)


def crawl(path, _reference):
    with os.scandir(io_path(path)) as listing:
        yield from map(CrawlEntry, listing)


def parse_usn_buffer(data):
    """Decode FSCTL_ENUM_USN_DATA's cursor and USN_RECORD_V2 records."""
    if len(data) < 8:
        raise ValueError("Incomplete NTFS enumeration buffer.")
    cursor = struct.unpack_from("<Q", data)[0]
    offset, records = 8, []
    while offset < len(data):
        if len(data) - offset < 60:
            raise ValueError("Incomplete NTFS directory record.")
        length, major, minor, ref, parent = struct.unpack_from("<IHHQQ", data, offset)
        attrs, name_size, name_offset = struct.unpack_from("<IHH", data, offset + 52)
        if (major != 2 or minor != 0 or length < 60 or offset + length > len(data)
                or name_offset < 60 or name_size % 2 or name_offset + name_size > length):
            raise ValueError("Unsupported or invalid NTFS directory record.")
        start = offset + name_offset
        name = data[start:start + name_size].decode("utf-16-le")
        if name and name not in (".", "..") and not any(c in name for c in "\\/:\0"):
            records.append((signed_file_ref(ref), signed_file_ref(parent), name, attrs))
        offset += length
    return cursor, records


def signed_file_ref(reference):
    return reference if reference < 1 << 63 else reference - (1 << 64)


def parse_file_record(data, reference):
    """Get file metadata from the unnamed DATA and STANDARD_INFORMATION attributes."""
    def invalid():
        return OSError("NTFS file metadata is unavailable.")

    if len(data) < 12:
        raise invalid()
    ref, length = struct.unpack_from("<QI", data)
    record = data[12:12 + length]
    if ref & REF_MASK != reference & REF_MASK or len(record) != length or length < 48 or record[:4] != b"FILE":
        raise invalid()
    sequence = struct.unpack_from("<H", record, 16)[0]
    if sequence != (reference >> 48) & 0xFFFF:
        raise invalid()
    offset, flags, used = struct.unpack_from("<HHI", record, 20)
    if not (flags & 1) or flags & 2 or offset < 48 or not offset < used <= length:
        raise invalid()
    size = mtime = atime = None
    attrs = 0
    while offset + 4 <= used:
        kind = struct.unpack_from("<I", record, offset)[0]
        if kind == 0xFFFFFFFF:
            break
        if offset + 16 > used:
            raise invalid()
        alen, nonresident, named = struct.unpack_from("<IBB", record, offset + 4)
        if alen < 24 or offset + alen > used:
            raise invalid()
        if not named and kind == 0x80 and nonresident and alen >= 64:
            first_vcn = struct.unpack_from("<Q", record, offset + 16)[0]
            if first_vcn == 0:
                size = struct.unpack_from("<Q", record, offset + 48)[0]
        elif not named and not nonresident and kind in (0x10, 0x80):
            value_size, start = struct.unpack_from("<IH", record, offset + 16)
            if start < 24 or start + value_size > alen:
                raise invalid()
            if kind == 0x80:
                size = value_size
            elif value_size >= 36:
                modified, _, accessed, attrs = struct.unpack_from("<QQQI", record, offset + start + 8)
                mtime = modified / 10000000 - 11644473600
                atime = accessed / 10000000 - 11644473600
        offset += alen
    if size is None or size >= 1 << 63 or mtime is None:
        raise invalid()
    return SimpleNamespace(st_mode=stat.S_IFREG, st_size=size, st_mtime=mtime, st_atime=atime,
                           st_file_attributes=attrs)


def device_request(handle, code, payload, buffer):
    received = w.DWORD()
    if not ioctl(handle, code, payload, len(payload), buffer, len(buffer), ctypes.byref(received), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.raw[:received.value]


class MftEntry:
    def __init__(self, handle, folder, row):
        self.reference, self.name, self.attrs = row
        self.handle = handle
        self.folder = folder

    def is_dir(self):
        return bool(self.attrs & DIRECTORY)

    def is_link(self):
        return bool(self.attrs & REPARSE) and (
            self.is_dir() or os.path.islink(io_path(os.path.join(self.folder, self.name)))
        )

    def info(self):
        try:
            return os.lstat(io_path(os.path.join(self.folder, self.name)))
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) and self.reference & REF_MASK >= 16:
                raise
            data = device_request(self.handle, 0x90068, struct.pack("<Q", self.reference & REF_MASK),
                                  ctypes.create_string_buffer(65536))
            return parse_file_record(data, self.reference)


@contextmanager
def ntfs_volume(path):
    if not WINDOWS or len(path) != 3 or path[1:] != ":\\" or drive_type(path) != 3:
        raise OSError("MFT requires a local NTFS drive root.")
    fs = ctypes.create_unicode_buffer(32)
    if not volume_info(path, None, 0, None, None, None, fs, len(fs)):
        raise ctypes.WinError(ctypes.get_last_error())
    if fs.value != "NTFS":
        raise OSError(f"MFT requires NTFS; {path} uses {fs.value}.")
    handle = open_volume("\\\\.\\" + path[:2], 0x80000000, 7, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        close_handle(handle)


def current_journal(handle):
    data = device_request(handle, 0x900F4, b"", ctypes.create_string_buffer(128))
    if len(data) < 56:
        raise ValueError("Incomplete NTFS change journal metadata.")
    identity, first, end, lowest = struct.unpack_from("<Qqqq", data)
    return str(identity), max(first, lowest), end


def journal_parents(data, end, *, ignored_parent=None, ignored_names=()):
    if len(data) < 8:
        raise ValueError("Incomplete NTFS change journal buffer.")
    cursor = struct.unpack_from("<q", data)[0]
    parents = set()
    offset = 8
    while offset < len(data):
        if len(data) - offset < 60:
            raise ValueError("Incomplete NTFS change journal record.")
        length, major, minor, reference, parent, usn = struct.unpack_from("<IHHQQq", data, offset)
        if major != 2 or minor != 0 or length < 60 or offset + length > len(data):
            raise ValueError("Unsupported or invalid NTFS change journal record.")
        if usn >= end:
            break
        parent = signed_file_ref(parent)
        if parent == ignored_parent:
            name_size, name_offset = struct.unpack_from("<HH", data, offset + 56)
            if name_offset < 60 or name_size % 2 or name_offset + name_size > length:
                raise ValueError("Invalid NTFS change journal filename.")
            start = offset + name_offset
            name = data[start:start + name_size].decode("utf-16-le", errors="surrogatepass")
            if os.path.normcase(name) in ignored_names:
                offset += length
                continue
        reason = struct.unpack_from("<I", data, offset + 40)[0]
        if reference & REF_MASK >= 16 and reason & 0x7FFFFFFF:
            parents.add(parent)
        offset += length
    return cursor, parents


def read_journal(path, previous, checkpoint, *, ignored_parent=None, ignored_names=()):
    """Return a new checkpoint and dirty parent IDs, or None for a full refresh."""
    try:
        with ntfs_volume(path) as handle:
            identity, first, end = current_journal(handle)
            old_identity, cursor = previous
            if identity != old_identity or not first <= cursor <= end or end - cursor > 64 * 1024**2:
                return None
            if cursor == end:
                return (identity, end), set()
            parents = set()
            buffer = ctypes.create_string_buffer(1 << 20)
            while cursor < end:
                checkpoint()
                parameters = struct.pack("<qIIQQQ", cursor, 0x7FFFFFFF, 0, 0, 0, int(identity))
                data = device_request(handle, 0x900BB, parameters, buffer)
                following, dirty = journal_parents(data, end, ignored_parent=ignored_parent,
                                                   ignored_names=ignored_names)
                if following <= cursor:
                    return None
                parents.update(dirty)
                if len(parents) > 10000:
                    return None
                cursor = following
            return (identity, end), parents
    except (OSError, ValueError):
        return None


class MftListing:
    def __init__(self, entries, root_ref, journal):
        self.entries = entries
        self.root_ref = root_ref
        self.journal = journal

    def __call__(self, folder, reference):
        return self.entries(folder, self.root_ref if reference is None else reference)


@contextmanager
def ntfs_entries(db, path, checkpoint):
    with ntfs_volume(path) as handle:
        try:
            identity, _, cursor = current_journal(handle)
            journal = identity, cursor
        except (OSError, ValueError):
            journal = None
        try:
            yield cache_mft_entries(db, handle, checkpoint, journal)
        finally:
            db.execute("DROP TABLE IF EXISTS temp.mft")


def cache_mft_entries(db, handle, checkpoint, journal):
    db.execute("CREATE TEMP TABLE mft(ref INTEGER PRIMARY KEY, parent INTEGER, name TEXT, attrs INTEGER)")
    buffer, cursor = ctypes.create_string_buffer(1 << 20), 0
    while True:
        checkpoint()
        try:
            data = device_request(handle, 0x900B3, struct.pack("<Qqq", cursor, 0, (1 << 63) - 1), buffer)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 38:  # ERROR_HANDLE_EOF
                break
            raise
        next_cursor, rows = parse_usn_buffer(data)
        if next_cursor <= cursor:
            raise ValueError("NTFS enumeration did not advance.")
        db.executemany("INSERT OR IGNORE INTO mft VALUES(?,?,?,?)", rows)
        cursor = next_cursor
    db.execute("CREATE INDEX temp.mft_parent ON mft(parent)")
    root = db.execute(f"SELECT parent FROM mft WHERE (parent & {REF_MASK})=5 AND ref<>parent LIMIT 1").fetchone()
    if root is None:
        raise ValueError("Windows returned no usable MFT entries.")

    def entries(folder, reference):
        rows = db.execute("SELECT ref,name,attrs FROM mft WHERE parent=? AND ref<>?", (reference, reference))
        for row in rows:
            yield MftEntry(handle, folder, row)

    return MftListing(entries, root[0], journal)


@contextmanager
def disk_entries(db, path, backend, checkpoint):
    if backend not in ("auto", "crawl", "mft"):
        raise ValueError(f"Unknown scan backend: {backend}")
    if backend == "crawl" or (backend == "auto" and (not WINDOWS or len(path) != 3)):
        yield crawl, "crawl", None
        return
    manager = ntfs_entries(db, path, checkpoint)
    try:
        entries = manager.__enter__()
    except (OSError, ValueError) as exc:
        yield crawl, "crawl", str(exc)
        return
    try:
        yield entries, "mft", None
    finally:
        manager.__exit__(None, None, None)


def shell_action(path, action):
    if WINDOWS:
        if action == "reveal":
            subprocess.Popen(["explorer.exe", "/select,", path])
        elif action == "properties":
            # Properties is a shell context-menu action, not a registered
            # application verb for all file types.
            if not object_properties(None, SHOP_FILEPATH, os.path.abspath(path), None):
                raise OSError("Windows could not open the Properties dialog.")
        else:
            result = execute(None, action, path, None, None, 1)
            if not result or result <= 32:
                raise OSError(f"Windows could not {action} {path} (code {result or 0}).")
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if action == "reveal" else ["open", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if action == "reveal" else path])


def is_admin():
    return WINDOWS and bool(shell.IsUserAnAdmin())


def elevate(arguments):
    params = subprocess.list2cmdline(arguments)
    result = execute(None, "runas", sys.executable, params, None, 1)
    if not result or result <= 32:
        raise OSError("Windows did not start an elevated Spacefinder process.")


def recycle(paths):
    """Queue a batch with IFileOperation's recycle-only flag."""
    if not WINDOWS:
        raise OSError("Recycle Bin actions require Windows.")
    for path in paths:
        info = os.lstat(io_path(path))
        if drive_type(volume_root(path)) != 3 or stat.S_ISLNK(info.st_mode):
            raise OSError(f"Windows recycling requires a fixed local drive: {path}")
        current = path
        while current != os.path.dirname(current):
            if os.lstat(io_path(current)).st_file_attributes & REPARSE:
                raise OSError(f"Recycling through a junction or symlink is disabled: {path}")
            current = os.path.dirname(current)

    def guid(value):
        return ctypes.create_string_buffer(uuid.UUID(value).bytes_le)

    def method(pointer, slot, result, *types):
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *types)(table[slot])

    def check(result):
        if result < 0:
            raise OSError(f"Windows Recycle Bin operation failed (0x{result & 0xFFFFFFFF:08X}).")

    lc, ptr = ctypes.c_long, ctypes.c_void_p
    coinit = api(ole, "CoInitializeEx", lc, ptr, w.DWORD)
    uninit = api(ole, "CoUninitialize", None)
    create = api(ole, "CoCreateInstance", lc, ptr, ptr, w.DWORD, ptr, ctypes.POINTER(ptr))
    item_from_path = api(shell, "SHCreateItemFromParsingName", lc, w.LPCWSTR, ptr, ptr, ctypes.POINTER(ptr))
    check(coinit(None, 2))
    operation = ptr()
    try:
        check(create(guid("3ad05575-8857-4850-9277-11b85bdb8e09"), None, 1,
                     guid("947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8"), ctypes.byref(operation)))
        # FOFX_RECYCLEONDELETE | FOF_ALLOWUNDO | FOF_WANTNUKEWARNING
        check(method(operation, 5, lc, w.DWORD)(operation, 0x00084040))
        for path in paths:
            item = ptr()
            check(item_from_path(path, None, guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), ctypes.byref(item)))
            try:
                check(method(operation, 18, lc, ptr, ptr)(operation, item, None))
            finally:
                method(item, 2, w.ULONG)(item)
        check(method(operation, 21, lc)(operation))
        aborted = w.BOOL()
        check(method(operation, 22, lc, ctypes.POINTER(w.BOOL))(operation, ctypes.byref(aborted)))
        return not aborted.value
    finally:
        if operation:
            method(operation, 2, w.ULONG)(operation)
        uninit()
