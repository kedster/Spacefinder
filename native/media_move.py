"""Preview and move explicitly kept, indexed files on Windows storage.

The caller owns review decisions and a durable private recovery journal. Never
put source names, journal records or move results in application logs.
"""
import ctypes as c
import hashlib
import math
import ntpath
import os
import re
import uuid
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace

from file_operations import _absolute
from windows_disk import WINDOWS, io_path


@dataclass(frozen=True)
class MoveItem:
    source: str
    destination: str
    size: int
    reason: str = ""
    method: str = ""
    temporary: str = ""
    snapshot: tuple = ()
    modified: float | None = None
    warnings: tuple = ()
    occupied: tuple = ()
    retain: bool = False


@dataclass(frozen=True)
class MoveResult:
    item: MoveItem
    status: str
    reason: str = ""


class _Blocked(ValueError):
    pass


_PROTECTED = {"windows", "winnt", "program files", "program files (x86)", "programdata",
              "system volume information", "$recycle.bin", ".spacefinder", "recovery",
              "boot", "efi", "windowsapps", ".git", ".ssh", ".gnupg"}
_COMPONENT = re.compile(r"\.(?:db\d*|sqlite\d*|mdb|accdb|mdf|ldf|wal|shm|exe|dll|sys|"
                        r"com|scr|ocx|msi|cpl|lnk|url|bat|cmd|ps1|vbs|partial|reg)(?:[-.].*)?$", re.I)


def _path(raw):
    # Validate the share itself as well as the path below it before any I/O.
    path = os.fspath(raw).replace("/", "\\")
    drive, tail = ntpath.splitdrive(path)
    if not WINDOWS or drive.upper() == "H:":
        raise _Blocked("Choose a permitted Windows drive or network share.")
    if drive.startswith("\\\\"):
        share = drive[2:].split("\\")
        if (len(share) != 2 or any(not s or s.endswith((".", " ")) or
                re.search(r'[\x00-\x1f<>:"|?*@]', s) for s in share)
                or share[1].casefold() in _PROTECTED | {"h$", "admin$", "ipc$"}):
            raise _Blocked("Invalid or protected network share.")
    elif not re.fullmatch("[a-zA-Z]:", drive) or not tail.startswith("\\"):
        raise _Blocked("Choose a drive or network share.")
    parts = tail.casefold().strip("\\").split("\\") if tail.strip("\\") else []
    if any(part in ("", ".", "..") or part in _PROTECTED for part in parts):
        raise _Blocked("Protected location or ambiguous path.")
    if "appdata" in parts and parts[parts.index("appdata"):][:3] != ["appdata", "local", "temp"]:
        raise _Blocked("Application data is excluded.")
    return _absolute(path)


if WINDOWS:
    from ctypes import wintypes as w
    from windows_disk import api, close_handle, drive_type, kernel, open_volume, volume_info

    _device = api(kernel, "QueryDosDeviceW", w.DWORD, w.LPCWSTR, w.LPWSTR, w.DWORD)
    _mapped = api(c.WinDLL("mpr"), "WNetGetConnectionW", w.DWORD, w.LPCWSTR, w.LPWSTR, w.LPDWORD)
    _legacy = api(kernel, "GetFileInformationByHandle", w.BOOL, w.HANDLE, w.LPVOID)
    _volume_handle = api(kernel, "GetVolumeInformationByHandleW", w.BOOL, w.HANDLE,
                         w.LPWSTR, w.DWORD, w.LPDWORD, w.LPDWORD, w.LPDWORD, w.LPWSTR, w.DWORD)
    _final = api(kernel, "GetFinalPathNameByHandleW", w.DWORD, w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD)
    _info = api(kernel, "GetFileInformationByHandleEx", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    _set = api(kernel, "SetFileInformationByHandle", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    _flush = api(kernel, "FlushFileBuffers", w.BOOL, w.HANDLE)
    _seek = api(kernel, "SetFilePointerEx", w.BOOL, w.HANDLE, c.c_longlong, w.LPVOID, w.DWORD)
    _read = api(kernel, "ReadFile", w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, w.LPDWORD, w.LPVOID)
    _write = api(kernel, "WriteFile", w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, w.LPDWORD, w.LPVOID)
    _query = api(c.WinDLL("ntdll"), "NtQueryInformationFile", w.LONG, w.HANDLE, w.LPVOID,
                 w.LPVOID, w.DWORD, c.c_int)

    class _Basic(c.Structure):
        _fields_ = [("created", c.c_longlong), ("accessed", c.c_longlong), ("modified", c.c_longlong),
                    ("changed", c.c_longlong), ("attributes", w.DWORD)]

    class _Standard(c.Structure):
        _fields_ = [("allocated", c.c_longlong), ("size", c.c_longlong), ("links", w.DWORD),
                    ("deleting", c.c_ubyte), ("directory", c.c_ubyte)]

    class _Rename(c.Structure):
        _fields_ = [("replace", w.DWORD), ("root", w.HANDLE), ("length", w.DWORD), ("name", w.WCHAR)]


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())
    return ok


def _volume(drive):
    if drive.startswith("\\\\"):
        return drive.casefold()
    if drive_type(drive + "\\") == 4:
        remote = c.create_unicode_buffer(32768)
        error = _mapped(drive, remote, c.byref(w.DWORD(len(remote))))
        if error:
            raise c.WinError(error)
        return _path(remote.value).casefold().rstrip("\\")
    target = c.create_unicode_buffer(1024)
    _check(_device(drive, target, len(target)))
    if not re.fullmatch(r"\\Device\\HarddiskVolume\d+", target.value, re.I):
        raise _Blocked("Unsupported drive redirection.")
    root = drive + "\\"
    if drive_type(root) not in (2, 3):
        raise _Blocked("Choose a writable drive or share.")
    return target.value


def _get(handle, kind, data):
    _check(_info(handle, kind, c.byref(data), c.sizeof(data)))
    return data


def _identity(handle):
    # FILE_ID_INFO contains the volume serial and 128-bit file ID.
    try:
        value = _get(handle, 18, c.create_string_buffer(24)).raw
        if any(value[8:]):
            return value
    except OSError:
        pass
    # FAT and some SMB servers expose a 64-bit index only.
    info = (w.DWORD * 13)()
    _check(_legacy(handle, info))
    if not (info[11] or info[12]):
        raise _Blocked("Storage does not provide stable file identifiers.")
    return info[7], info[11], info[12]


def _filesystem(handle):
    flags, fs = w.DWORD(), c.create_unicode_buffer(64)
    _check(_volume_handle(handle, None, 0, None, None, c.byref(flags), fs, len(fs)))
    return fs.value.upper(), flags.value


def _reject_extra_metadata(handle):
    # NTFS extended attributes are separate from alternate data streams.
    # FileEaInformation (7) returns FILE_EA_INFORMATION.EaSize in bytes.
    status = (c.c_size_t * 2)()  # IO_STATUS_BLOCK
    size = w.DWORD()
    failure = _query(handle, status, c.byref(size), c.sizeof(size), 7)
    if size.value or (failure and _filesystem(handle)[0] not in ("EXFAT", "FAT", "FAT32")):
        raise _Blocked("Cannot verify that all extended attributes would be preserved.")


@contextmanager
def _open(path, *, folder=False, create=False, reading=False):
    # OPEN_REPARSE_POINT plus non-delete-sharing ancestor handles prevent
    # following links or swapping a path component during the operation.
    flags = 0x00200000
    access = 0x80000000 | 0x10000  # GENERIC_READ | DELETE
    if folder:
        access = 0x80  # FILE_READ_ATTRIBUTES
        flags |= 0x02000000  # BACKUP_SEMANTICS
    if create:
        access |= 0x40000000  # GENERIC_WRITE
    if reading:
        access = 0x80000000
    handle = open_volume(io_path(path), access, 3 if folder else int(reading), None, 1 if create else 3, flags, None)
    _check(handle != w.HANDLE(-1).value)
    try:
        yield handle
    finally:
        close_handle(handle)


def _validate(handle, path):
    basic = _get(handle, 0, _Basic())
    if basic.attributes & 0x400:
        raise _Blocked("Links and reparse points are unsupported.")
    name = c.create_unicode_buffer(32768)
    drive, tail = ntpath.splitdrive(path)
    expected = io_path(path).rstrip("\\").casefold()
    length = _final(handle, name, len(name), 0)
    if not length and (drive.startswith("\\\\") or drive_type(drive+"\\") == 4):
        length = _final(handle, name, len(name), 8)  # SMB may only expose FILE_NAME_OPENED
    actual = name.value.rstrip("\\").casefold()
    if actual != expected and not drive.startswith("\\\\") and drive_type(drive+"\\") == 4:
        expected = io_path(_volume(drive) + tail).rstrip("\\").casefold()
    if _check(length) >= len(name) or actual != expected:
        raise _Blocked("Redirected or aliased path.")
    return basic


def _folder(stack, folder):
    drive, tail = ntpath.splitdrive(folder)
    current = drive + "\\"
    for part in tail.strip("\\").split("\\"):
        current = ntpath.join(current, part)
        handle = stack.enter_context(_open(current, folder=True))
        if not _validate(handle, current).attributes & 0x10:
            raise _Blocked("Choose an existing destination folder.")
    return _identity(handle)


def _stamp(handle, path):
    basic = _validate(handle, path)
    standard = _get(handle, 1, _Standard())
    if standard.directory or standard.deleting or standard.links != 1:
        raise _Blocked("Only single-link regular files can be moved.")
    if basic.attributes & ~(0x20 | 0x80 | 0x2000):
        raise _Blocked("Protected or special file attributes.")
    # FILE_STREAM_INFO must describe exactly the unnamed data stream.
    try:
        streams = _get(handle, 7, c.create_string_buffer(4096)).raw
    except OSError:
        if _filesystem(handle)[1] & 0x40000:  # FILE_NAMED_STREAMS
            raise
        streams = None
    if streams is None:
        return (_identity(handle), standard.size, basic.modified, basic.created, basic.changed, basic.attributes)
    length = int.from_bytes(streams[4:8], "little")
    if streams[:4] != bytes(4) or streams[24:24 + length] != "::$DATA".encode("utf-16-le"):
        raise _Blocked("Additional or unknown file streams.")
    return (_identity(handle), standard.size, basic.modified, basic.created, basic.changed, basic.attributes)


def _method(source, destination):
    src, dst = (ntpath.splitdrive(p)[0] for p in (source, destination))
    _volume(src)
    if src.casefold() == dst.casefold():
        return "rename"
    _volume(dst)
    return "copy"


def _numbered(name, number):
    stem, ext = ntpath.splitext(name)
    return f"{stem} ({number}){ext}"


@contextmanager
def _locked(source, destination, retain=False):
    source, destination = _path(source), _path(destination)
    name, target = ntpath.basename(source), ntpath.basename(destination)
    stem, ext = ntpath.splitext(name)
    numbered = re.fullmatch(re.escape(stem) + r" \([1-9]\d*\)" + re.escape(ext), target)
    if (name != target and not numbered) or _COMPONENT.search(name) or _COMPONENT.search(target):
        raise _Blocked("Application components, databases and renamed targets are excluded.")
    src_dir, dst_dir = _path(ntpath.dirname(source)), _path(ntpath.dirname(destination))
    method = _method(source, destination)
    if retain:
        method = "copy"
    with ExitStack() as stack:
        source_dir = _folder(stack, src_dir)
        target_dir = _folder(stack, dst_dir)
        if not retain and source_dir == target_dir and ntpath.splitdrive(src_dir)[0].casefold() == ntpath.splitdrive(dst_dir)[0].casefold():
            raise _Blocked("Already in the destination folder.")
        handle = stack.enter_context(_open(source, reading=retain))
        stamp = _stamp(handle, source)
        try:
            with _open(destination, folder=True):
                raise _Blocked("Destination already exists.")
        except FileNotFoundError:
            pass
        if method == "copy":
            _reject_extra_metadata(handle)
        yield handle, method, (source, destination, source_dir, target_dir, stamp)


def _reason(exc):
    if isinstance(exc, _Blocked):
        return str(exc)
    if isinstance(exc, FileNotFoundError):
        return "Source or destination folder is missing."
    if isinstance(exc, FileExistsError):
        return "Destination already exists."
    if isinstance(exc, OSError):
        return f"File unavailable or unsupported (error {getattr(exc, 'winerror', exc.errno)})."
    return "Invalid file or destination."


def plan_moves(rows, destination, *, cancel=None, keep_both=False, retain=False):
    """Read-only preview. Only propose numbered names for explicit keep-both previews."""
    rows = tuple(rows)
    counts = Counter(ntpath.basename(r.path).casefold() for r in rows)
    plan = []
    reserved = set()
    for row in rows:
        if cancel is not None and cancel.is_set():
            return ()
        name = ntpath.basename(row.path)
        item = MoveItem(row.path, ntpath.join(destination, name), row.size, retain=retain)
        try:
            if counts[name.casefold()] > 1 and not keep_both:
                raise _Blocked("Several selected files share this destination name.")
            if row.system:
                raise _Blocked("System files are excluded.")
            target = ntpath.join(_path(destination), name)
            if keep_both:
                _volume(ntpath.splitdrive(target)[0])
                occupied = []
                number = 1
                with ExitStack() as stack:
                    _folder(stack, ntpath.dirname(target))
                    while True:
                        if cancel is not None and cancel.is_set():
                            return ()
                        if target.casefold() not in reserved:
                            try:
                                with _open(target, folder=True):
                                    occupied.append(target)
                            except FileNotFoundError:
                                break
                        number += 1
                        target = ntpath.join(ntpath.dirname(target), _numbered(name, number))
                if number > 1:
                    item = replace(item, occupied=tuple(occupied),
                                   warnings=("Name already in use · proposed a numbered filename",))
            with _locked(row.path, target, retain) as (_, method, snapshot):
                stamp = snapshot[-1]
                mtime = (stamp[2] - 116444736000000000) / 10_000_000
                if row.size != stamp[1] or not math.isclose(row.modified, mtime, rel_tol=0, abs_tol=0.000001):
                    raise _Blocked("Source differs from the index. Refresh before moving.")
                temporary = ""
                if method == "copy":
                    temporary = ntpath.join(ntpath.dirname(target), f".spacefinder-{uuid.uuid4().hex}.partial")
                item = replace(item, destination=target, method=method, temporary=temporary, snapshot=snapshot)
                reserved.add(target.casefold())
        except (OSError, ValueError, TypeError) as exc:
            item = replace(item, reason=_reason(exc))
        plan.append(item)
    return tuple(plan)


def compare_digest(path, size, modified, cancel):
    """Read one indexed candidate by handle without following redirections."""
    try:
        path = _path(path)
        _volume(ntpath.splitdrive(path)[0])
        with ExitStack() as stack:
            _folder(stack, ntpath.dirname(path))
            handle = stack.enter_context(_open(path, reading=True))
            basic = _validate(handle, path)
            standard = _get(handle, 1, _Standard())
            if standard.directory or basic.attributes & (0x4 | 0x1000 | 0x4000 | 0x40000 | 0x400000):
                return None
            when = (basic.modified - 116444736000000000) / 10_000_000
            if (standard.size != size or
                    (modified is not None and not math.isclose(when, modified, abs_tol=.000002, rel_tol=0))):
                return None
            return _digest(handle, size, cancel=cancel)
    except (OSError, ValueError):
        return None


def _publish(handle, destination):
    # FileRenameInfo.ReplaceIfExists stays false even if a conflict appears
    # after preview. Rename the open file, never a fresh lookup of its name.
    name = io_path(destination).encode("utf-16-le")
    data = c.create_string_buffer(c.sizeof(_Rename) + len(name))
    _Rename.from_buffer(data).length = len(name)
    c.memmove(c.addressof(data) + _Rename.name.offset, name, len(name))
    _check(_set(handle, 3, data, len(data)))


def _remove(handle):
    delete = c.c_ubyte(1)
    _check(_set(handle, 4, c.byref(delete), c.sizeof(delete)))


def _digest(handle, size, output=None, *, cancel=None):
    block = c.create_string_buffer(1024 * 1024)
    read, written = w.DWORD(), w.DWORD()
    digest = hashlib.sha256()
    while True:
        if cancel is not None and cancel.is_set():
            raise _Blocked("Cancelled.")
        _check(_read(handle, block, len(block), c.byref(read), None))
        if not read.value:
            break
        size -= read.value
        digest.update(memoryview(block).cast("B")[:read.value])
        if output is not None:
            _check(_write(output, block, read, c.byref(written), None))
            if written.value != read.value:
                raise _Blocked("Incomplete write.")
    if size:
        raise _Blocked("Unexpected file length.")
    return digest.digest()


def _copy(source, staged, item):
    basic = _get(source, 0, _Basic())
    expected = _digest(source, item.size, staged)
    _check(_flush(staged))
    _check(_seek(staged, 0, None, 0))
    if _digest(staged, item.size) != expected:
        raise _Blocked("Copy verification failed.")
    basic.changed = 0
    _check(_set(staged, 0, c.byref(basic), c.sizeof(basic)))
    _check(_flush(staged))
    stamp = _stamp(staged, item.temporary)
    if stamp[1] != item.size or stamp[-1] != basic.attributes:
        raise _Blocked("Copy metadata verification failed.")
    if stamp[2:4] != item.snapshot[-1][2:4]:
        fs, _ = _filesystem(staged)
        tolerance = {"FAT": 2, "FAT32": 2, "EXFAT": .02}.get(fs, 0)
        if any(abs(a-b) > tolerance * 10_000_000 for a,b in zip(stamp[2:4], item.snapshot[-1][2:4])):
            raise _Blocked("Copy timestamp verification failed.")
    return stamp


def _execute(item, record):
    status = "failed"
    try:
        with _locked(item.source, item.destination, item.retain) as (source, method, snapshot):
            if snapshot != item.snapshot or method != item.method or item.size != snapshot[-1][1]:
                raise _Blocked("Source or destination changed since preview.")
            record(item, "planned")
            if method == "rename":
                if _stamp(source, item.source) != snapshot[-1]:
                    raise _Blocked("Source changed before rename.")
                _publish(source, item.destination)
                status = "moved"
            else:
                if (ntpath.dirname(item.temporary) != ntpath.dirname(item.destination)
                        or not re.fullmatch(r"\.spacefinder-[0-9a-f]{32}\.partial", ntpath.basename(item.temporary))):
                    raise _Blocked("Invalid staging location.")
                with _open(item.temporary, create=True) as staged:
                    try:
                        _reject_extra_metadata(source)
                        copied = _copy(source, staged, item)
                        if copied[2] != snapshot[-1][2]:
                            item = replace(item, modified=(copied[2]-116444736000000000)/10_000_000)
                        if _stamp(source, item.source) != snapshot[-1]:
                            raise _Blocked("Source changed during copy.")
                        _publish(staged, item.destination)
                        status = "copied"
                    finally:
                        if status != "copied":
                            _remove(staged)
                    _check(_flush(staged))
                    record(item, "copied")
                    _reject_extra_metadata(source)
                    if (_stamp(source, item.source) != snapshot[-1]
                            or _stamp(staged, item.destination)[1:4] != copied[1:4]):
                        raise _Blocked("File changed after copy. Both files retained.")
                    if item.retain:
                        status = "duplicated"
                    else:
                        _remove(source)
                        status = "moved"
        record(item, status)
    except (OSError, ValueError) as exc:
        return MoveResult(item, status, _reason(exc))
    return MoveResult(item, status)


def execute_moves(plan, *, record, cancel=None):
    """Execute a preview once. Persist planned/copied/moved before returning
    from each record callback. A journal failure halts the batch; inspect
    status as well as reason, since publication may already have succeeded.
    """
    failed = False

    def journal(item, phase):
        nonlocal failed
        try:
            record(item, phase)
        except Exception:
            failed = True
            raise _Blocked(f"Recovery recording failed at {phase}.") from None

    results = []
    for item in plan:
        reason = item.reason
        if failed:
            reason = "Recovery journal unavailable."
        elif cancel is not None and cancel.is_set():
            reason = "Cancelled."
        results.append(MoveResult(item, "skipped", reason) if reason else _execute(item, journal))
    return tuple(results)
