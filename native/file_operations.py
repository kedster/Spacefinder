"""Read-only path validation shared by file operations."""
import os
import re
import stat
from pathlib import Path

from scan_core import contains, index_artifacts, normpath, skip_link
from windows_disk import WINDOWS, io_path

_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", re.IGNORECASE)
_WINDOWS_INVALID_CHARACTER = re.compile(r'[<>:"|?*\x00-\x1f]')


def _absolute(path):
    path = os.fspath(path)
    if not isinstance(path, str) or not path or "\0" in path:
        raise ValueError("Use an absolute file or folder path.")
    if WINDOWS:
        path = path.replace("/", "\\")
        if path[:8].upper() == "\\\\?\\UNC\\":
            path = "\\\\" + path[8:]
        elif path.startswith("\\\\?\\") and re.match(r"[A-Za-z]:\\", path[4:]):
            path = path[4:]
        if path.startswith(("\\\\.\\", "\\\\?\\")) or not Path(path).is_absolute():
            raise ValueError("Use an absolute Windows path with a drive or network share.")
        _, tail = os.path.splitdrive(path)
        for name in tail.split("\\"):
            if name in ("", ".", ".."):
                continue
            if (name.endswith((" ", ".")) or _WINDOWS_INVALID_CHARACTER.search(name)
                    or _WINDOWS_DEVICE.fullmatch(name.split(".", 1)[0].rstrip())):
                raise ValueError("Use a Windows path without device names, streams, or ambiguous characters.")
    elif not os.path.isabs(path):
        raise ValueError("Use an absolute file or folder path.")
    return normpath(path)


def _resolved(path, *, strict=True):
    try:
        return _absolute(Path(path).resolve(strict=strict))
    except RuntimeError as exc:
        raise ValueError(f"Could not resolve path: {path}") from exc


def validate_file_operation(source, destination, *, scan_roots, index_path):
    """Return canonical source and destination paths after a read-only check.

    The destination is the final item path and its parent must already exist.
    An executor must still enforce no overwrite when it performs the operation.
    """
    source, destination = _absolute(source), _absolute(destination)
    source_info = os.lstat(io_path(source))
    is_directory = stat.S_ISDIR(source_info.st_mode)
    if skip_link(source_info) or not (is_directory or stat.S_ISREG(source_info.st_mode)):
        raise ValueError("Select a regular file or directory without a symlink or junction as the source.")
    resolved_source = _resolved(source)
    parent = os.path.dirname(destination)
    try:
        resolved_parent = _resolved(parent)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise ValueError(f"The destination directory does not exist: {parent}") from exc
    if not stat.S_ISDIR(os.stat(io_path(resolved_parent)).st_mode):
        raise ValueError(f"The destination directory does not exist: {parent}")
    resolved_destination = os.path.join(resolved_parent, os.path.basename(destination))

    roots = tuple(_absolute(root) for root in scan_roots)
    resolved_roots = tuple(_resolved(root, strict=False) for root in roots)
    artifacts = index_artifacts(_absolute(index_path))
    protected = roots + resolved_roots + artifacts + tuple(_resolved(path, strict=False) for path in artifacts)
    for path in (source, resolved_source, destination, resolved_destination):
        if any(contains(path, item) for item in protected):
            raise ValueError(f"The path would affect a protected index file or scan root: {path}")
    if not any(contains(root, resolved_source) for root in resolved_roots):
        raise ValueError(f"Select a source below a scan root: {source}")
    if is_directory and contains(resolved_source, resolved_destination):
        raise ValueError(f"The destination cannot be the source or inside the source directory: {destination}")
    try:
        os.lstat(io_path(resolved_destination))
    except FileNotFoundError:
        return resolved_source, resolved_destination
    raise ValueError(f"The destination already exists: {destination}")
