"""Local, fail-closed guards for files, secrets, locking and host headroom.

These are admission checks and observations, NOT kernel limits: use the
container limits in compose.yaml to enforce memory and CPU. They only observe
the machine on which this code runs, not a remote Immich host. All paths used
for application data must have symlink-free ancestors and private modes.

The ``*_reader`` arguments of check_resources are injection hooks for tests.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import getpass
import hashlib
import math
import mmap
import os
from pathlib import Path
import re
import stat
import sys
import warnings
from typing import Callable, Iterator, Mapping

try:
    import fcntl
except ImportError:  # Fail explicitly on Windows.
    fcntl = None

from .errors import SafeError, UnsupportedImage


def prompt_secret(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise SafeError("secret_entry_requires_interactive_terminal")
    try:
        with warnings.catch_warnings():
            # getpass warns before falling back to input with terminal echo.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except (getpass.GetPassWarning, EOFError, OSError):
        raise SafeError("hidden_secret_entry_unavailable") from None

MiB = 1024 * 1024
GiB = 1024 * MiB
MAX_FILE_BYTES = 100 * MiB  # Default per-photo limit.
MAX_FILE_BYTES_CEILING = 2 * GiB  # Highest value a user may configure.
MAX_STAGE_FILES = 100
MAX_PIXELS = 100_000_000
MAX_SIDE = 20_000
MAX_HEADER_BYTES = MiB
MAX_HEADER_MARKERS = 256
MAX_JPEG_MARKERS = 10_000
MAX_SECRET_BYTES = 8192
CHUNK_BYTES = 64 * 1024
DEFAULT_MIN_MEM_BYTES = 512 * MiB
DEFAULT_MIN_DISK_BYTES = 5 * GiB


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    try:
        candidate = Path(value)
    except (TypeError, ValueError):
        raise SafeError("invalid_path") from None
    if ".." in candidate.parts or "\x00" in str(candidate):
        raise SafeError("parent_traversal_not_allowed")
    return candidate if candidate.is_absolute() else Path.cwd() / candidate


def _directory_flags() -> int:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise SafeError("secure_posix_file_access_required")
    return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


@contextlib.contextmanager
def _open_directory(path: Path, *, private: bool = False) -> Iterator[int]:
    """Walk using dir_fds, never resolving a symlink at any component."""
    fd = None
    try:
        try:
            fd = os.open("/", _directory_flags())
            for component in path.parts[1:]:
                next_fd = os.open(component, _directory_flags(), dir_fd=fd)
                os.close(fd)
                fd = next_fd
            info = os.fstat(fd)
            if private and (
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise SafeError("directory_must_be_owned_by_current_user_and_mode_0700")
        except OSError:
            raise SafeError("directory_unavailable_or_unsafe") from None
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def create_private_dir(path: str | os.PathLike[str]) -> Path:
    """Create one private application directory, without changing existing modes.

    Existing directories must already be owned by this user with exactly mode
    0700. Missing ancestors, symlinks, and parent traversal are rejected. This
    deliberately does not create an arbitrary hierarchy or chmod an old path.
    """
    target = _absolute_path(path)
    if target == Path("/"):
        raise SafeError("application_directory_required")
    with _open_directory(target.parent) as parent_fd:
        try:
            os.mkdir(target.name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError:
            raise SafeError("private_directory_creation_failed") from None
    with _open_directory(target, private=True):
        pass
    return target


def _regular_info(info: os.stat_result, *, private_secret: bool = False) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SafeError("regular_file_without_hardlinks_required")
    if info.st_uid != os.geteuid():
        raise SafeError("file_must_be_owned_by_current_user")
    if private_secret and stat.S_IMODE(info.st_mode) not in (0o400, 0o600):
        raise SafeError("secret_file_must_have_mode_0400_or_0600")


def _same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return (
        left.st_dev,
        left.st_ino,
        left.st_size,
        left.st_mtime_ns,
        left.st_ctime_ns,
    ) == (
        right.st_dev,
        right.st_ino,
        right.st_size,
        right.st_mtime_ns,
        right.st_ctime_ns,
    )


@contextlib.contextmanager
def _open_regular(
    parent_fd: int, filename: str, *, private_secret: bool = False
) -> Iterator[tuple[int, os.stat_result]]:
    fd = None
    try:
        try:
            previous = os.stat(filename, dir_fd=parent_fd, follow_symlinks=False)
            _regular_info(previous, private_secret=private_secret)
            flags = (
                os.O_RDONLY
                | os.O_NOFOLLOW
                | os.O_NONBLOCK
                | getattr(os, "O_CLOEXEC", 0)
            )
            fd = os.open(filename, flags, dir_fd=parent_fd)
            current = os.fstat(fd)
            _regular_info(current, private_secret=private_secret)
            if not _same_file(previous, current):
                raise SafeError("file_changed_during_open")
        except OSError:
            raise SafeError("file_unavailable_or_unsafe") from None
        yield fd, current
    finally:
        if fd is not None:
            os.close(fd)


def _read_exact(handle, length: int) -> bytes:
    value = handle.read(length)
    if len(value) != length:
        raise SafeError("truncated_jpeg")
    return value


# Inside a scan, FF00 is a stuffed byte, FFD0-FFD7 are restarts and FFFF is fill.
_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]", re.DOTALL)


def _jpeg_end(fd: int, file_size: int) -> int:
    """Return the offset just after the EOI marker of the primary image.

    Walks every segment and scan from SOI, so a cut photo is rejected even if
    a thumbnail or a second image inside the file has an EOI of its own.
    iPhone HDR and MPF photos legitimately carry more data after this offset.
    """
    if file_size < 24:
        raise SafeError("asset_must_be_jpeg")
    with mmap.mmap(fd, file_size, access=mmap.ACCESS_READ) as data:
        if data[:2] != b"\xff\xd8":
            raise SafeError("asset_must_be_jpeg")
        position, framed, scanned = 2, False, False
        for _ in range(MAX_JPEG_MARKERS):
            if position + 2 > file_size:
                raise SafeError("jpeg_ends_before_eoi")
            if data[position] != 0xFF:
                raise SafeError("invalid_jpeg_marker")
            marker = data[position + 1]
            if marker == 0xFF:  # Fill byte before a marker.
                position += 1
                continue
            if marker == 0x01:  # TEM is a stand-alone marker.
                position += 2
                continue
            if marker == 0xD9:
                if not scanned:
                    raise SafeError("jpeg_has_no_scan")
                return position + 2
            if marker < 0xC0 or 0xD0 <= marker <= 0xD8:
                raise SafeError("invalid_jpeg_marker_order")
            length = int.from_bytes(data[position + 2:position + 4], "big")
            position += 2 + length
            if length < 2 or position > file_size:
                raise SafeError("jpeg_segment_out_of_bounds")
            if marker in {0xC0, 0xC1, 0xC2}:
                if framed:
                    raise SafeError("invalid_jpeg_frame")
                framed = True
            elif marker == 0xDA:
                if not framed:
                    raise SafeError("jpeg_missing_frame_before_scan")
                found = _SCAN_END.search(data, position)
                if found is None:
                    raise SafeError("jpeg_ends_before_eoi")
                if found.start() == position:
                    raise SafeError("invalid_jpeg_scan")
                position, scanned = found.start(), True
        raise SafeError("jpeg_marker_limit_exceeded")


def _jpeg_dimensions(handle, image_end: int) -> tuple[int, int]:
    """Validate the bounded header of an image ending at image_end.

    The compressed entropy stream is not decoded or certified. Only 8-bit
    baseline/extended-sequential/progressive JPEGs are admitted.
    The file will be hashed and byte-bounded separately.
    """
    handle.seek(2)  # _jpeg_end has checked SOI and EOI.
    dimensions = None
    frame_components: set[int] = set()
    for _ in range(MAX_HEADER_MARKERS):
        if handle.tell() >= min(image_end - 2, MAX_HEADER_BYTES):
            raise SafeError("jpeg_header_limit_exceeded")
        if _read_exact(handle, 1) != b"\xff":
            raise SafeError("invalid_jpeg_marker")
        marker = _read_exact(handle, 1)[0]
        while marker == 0xFF:
            if handle.tell() >= min(image_end - 2, MAX_HEADER_BYTES):
                raise SafeError("jpeg_header_limit_exceeded")
            marker = _read_exact(handle, 1)[0]
        if marker in {0x00, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            raise SafeError("invalid_jpeg_marker_order")
        if marker == 0x01:  # TEM is a stand-alone marker.
            continue
        segment_length = int.from_bytes(_read_exact(handle, 2), "big")
        if segment_length < 2:
            raise SafeError("invalid_jpeg_segment")
        end = handle.tell() + segment_length - 2
        if end > image_end - 2 or end > MAX_HEADER_BYTES:
            raise SafeError("jpeg_segment_out_of_bounds")
        if marker in {0xC0, 0xC1, 0xC2}:
            if dimensions is not None or segment_length < 11 or segment_length > 20:
                raise SafeError("invalid_jpeg_frame")
            frame = _read_exact(handle, segment_length - 2)
            precision, height, width, count = (
                frame[0],
                int.from_bytes(frame[1:3], "big"),
                int.from_bytes(frame[3:5], "big"),
                frame[5],
            )
            if precision != 8 or count not in (1, 3, 4) or segment_length != 8 + 3 * count:
                raise SafeError("unsupported_jpeg_frame")
            if (
                width <= 0
                or height <= 0
                or width > MAX_SIDE
                or height > MAX_SIDE
                or width * height > MAX_PIXELS
            ):
                raise SafeError("jpeg_dimensions_exceed_limit")
            frame_components = set(frame[6::3])
            if len(frame_components) != count:
                raise SafeError("invalid_jpeg_components")
            dimensions = (width, height)
        elif marker in {0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            raise SafeError("unsupported_jpeg_frame")
        elif marker == 0xDA:
            if dimensions is None or segment_length < 8 or segment_length > 14:
                raise SafeError("jpeg_missing_frame_before_scan")
            scan = _read_exact(handle, segment_length - 2)
            count = scan[0]
            if (
                count not in (1, 2, 3, 4)
                or segment_length != 6 + 2 * count
                or not set(scan[1:1 + 2 * count:2]).issubset(frame_components)
                or len(set(scan[1:1 + 2 * count:2])) != count
                or end >= image_end - 2
            ):
                raise SafeError("invalid_jpeg_scan")
            return dimensions
        handle.seek(end)
    raise SafeError("jpeg_header_marker_limit_exceeded")


def inspect_asset(
    path: str | os.PathLike[str], staging_root: str | os.PathLike[str], *,
    max_bytes: int = MAX_FILE_BYTES,
) -> dict:
    """Read one flat staged file; hash in 64-KiB chunks and admit only JPEGs.

    A relative path must be a basename. An absolute path must be directly in
    staging_root. No content is modified; the staging root must be private.
    Data after a complete image is admitted, and size and hashes include it.
    The caller must have checked the size against the one Apple announced.
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_FILE_BYTES_CEILING:
        raise SafeError("invalid_asset_byte_budget")
    root = _absolute_path(staging_root)
    candidate = Path(path)
    if ".." in candidate.parts or "\x00" in str(candidate):
        raise SafeError("parent_traversal_not_allowed")
    if candidate.is_absolute():
        if candidate.parent != root:
            raise SafeError("asset_must_be_directly_inside_staging")
        filename = candidate.name
    else:
        if len(candidate.parts) != 1:
            raise SafeError("asset_must_be_a_flat_filename")
        filename = candidate.name
    if not filename or filename.startswith("."):
        raise SafeError("invalid_asset_filename")
    with _open_directory(root, private=True) as directory_fd:
        with _open_regular(directory_fd, filename) as (fd, before):
            if before.st_size <= 0 or before.st_size > max_bytes:
                raise SafeError("asset_size_exceeds_limit")
            # dup gives a buffered handle without transferring ownership of fd.
            with os.fdopen(os.dup(fd), "rb") as handle:
                try:
                    width, height = _jpeg_dimensions(handle, _jpeg_end(fd, before.st_size))
                except SafeError as error:
                    raise UnsupportedImage(str(error)) from None
                handle.seek(0)
                sha256 = hashlib.sha256()
                sha1 = hashlib.sha1(usedforsecurity=False)
                observed = 0
                while True:
                    chunk = handle.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    observed += len(chunk)
                    if observed > max_bytes or observed > before.st_size:
                        raise SafeError("asset_changed_or_exceeds_limit")
                    sha256.update(chunk)
                    sha1.update(chunk)
            after = os.fstat(fd)
            if observed != before.st_size or not _same_file(before, after):
                raise SafeError("asset_changed_during_inspection")
            try:
                modified_at = dt.datetime.fromtimestamp(
                    before.st_mtime, tz=dt.timezone.utc
                ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            except (OverflowError, OSError, ValueError):
                raise SafeError("invalid_asset_timestamp") from None
    return {
        "filename": filename,
        "size": observed,
        "sha256": sha256.hexdigest(),
        "sha1": sha1.hexdigest(),
        "width": width,
        "height": height,
        "modified_at": modified_at,
    }


def stage_usage(
    stage_dir: str | os.PathLike[str],
    max_bytes: int = MAX_FILE_BYTES,
    max_files: int = MAX_STAGE_FILES,
) -> dict[str, int]:
    """Boundedly enumerate only this flat private staging directory."""
    if (
        type(max_bytes) is not int
        or max_bytes <= 0
        or type(max_files) is not int
        or max_files <= 0
    ):
        raise SafeError("invalid_staging_limit")
    total = 0
    count = 0
    with _open_directory(_absolute_path(stage_dir), private=True) as directory_fd:
        try:
            with os.scandir(directory_fd) as entries:
                for entry in entries:
                    count += 1
                    if count > max_files:
                        raise SafeError("staging_file_count_limit_exceeded")
                    info = entry.stat(follow_symlinks=False)
                    _regular_info(info)
                    total += info.st_size
                    if total > max_bytes:
                        raise SafeError("staging_storage_limit_exceeded")
        except OSError:
            raise SafeError("staging_inspection_failed") from None
    return {"bytes": total, "files": count}


def load_secret(path: str | os.PathLike[str]) -> str:
    """Read one private secret without exposing a path or content in errors."""
    target = _absolute_path(path)
    if target == Path("/"):
        raise SafeError("secret_file_required")
    with _open_directory(target.parent) as parent_fd:
        with _open_regular(parent_fd, target.name, private_secret=True) as (fd, before):
            if not 0 < before.st_size <= MAX_SECRET_BYTES:
                raise SafeError("secret_size_invalid")
            with os.fdopen(os.dup(fd), "rb") as handle:
                raw = handle.read(MAX_SECRET_BYTES + 1)
            if len(raw) != before.st_size or not _same_file(before, os.fstat(fd)):
                raise SafeError("secret_changed_during_read")
    try:
        secret = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeError:
        raise SafeError("secret_must_be_utf8") from None
    if not secret or any(character in secret for character in ("\x00", "\r", "\n")):
        raise SafeError("secret_must_be_single_line")
    return secret


@contextlib.contextmanager
def exclusive_lock(state_dir: str | os.PathLike[str]) -> Iterator[None]:
    """Prevent overlapping runs; never unlink or truncate the lock file."""
    if fcntl is None:
        raise SafeError("posix_locking_required")
    fd = None
    acquired = False
    with _open_directory(_absolute_path(state_dir), private=True) as directory_fd:
        try:
            try:
                try:
                    existing = os.stat(".import.lock", dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    _regular_info(existing, private_secret=True)
                fd = os.open(
                    ".import.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
                    | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                    dir_fd=directory_fd,
                )
                current = os.fstat(fd)
                _regular_info(current, private_secret=True)
                if existing is not None and not _same_file(existing, current):
                    raise SafeError("lock_file_changed_during_open")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SafeError("another_import_is_active") from None
                acquired = True
            except OSError:
                raise SafeError("lock_unavailable_or_unsafe") from None
            yield
        finally:
            if fd is not None:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


def _read_meminfo() -> dict[str, int]:
    wanted = {"MemAvailable", "SwapTotal", "SwapFree"}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            data = handle.read(64 * 1024 + 1)
        if len(data) > 64 * 1024:
            raise SafeError("memory_metrics_too_large")
        result = {}
        for line in data.splitlines():
            key, separator, value = line.partition(":")
            if separator and key in wanted:
                fields = value.split()
                if len(fields) != 2 or fields[1] != "kB" or key in result:
                    raise SafeError("memory_metrics_invalid")
                result[key] = int(fields[0]) * 1024
        return result
    except (OSError, UnicodeError, ValueError):
        raise SafeError("memory_metrics_unavailable") from None


def _disk_free(stage_dir: Path) -> int:
    with _open_directory(stage_dir, private=True) as directory_fd:
        info = os.fstatvfs(directory_fd)
        return info.f_bavail * info.f_frsize


def check_resources(
    stage_dir: str | os.PathLike[str],
    min_mem_bytes: int = DEFAULT_MIN_MEM_BYTES,
    min_disk_bytes: int = DEFAULT_MIN_DISK_BYTES,
    max_load: float = 2.0,
    *,
    max_stage_bytes: int = MAX_FILE_BYTES,
    meminfo_reader: Callable[[], Mapping[str, int]] | None = None,
    load_reader: Callable[[], tuple[float, float, float]] | None = None,
    disk_free_reader: Callable[[Path], int] | None = None,
) -> dict:
    """Observe local headroom before an operation; this is not enforcement.

    A fast allocation can exhaust memory between observations. Existing Immich
    jobs also continue independently. All requested metrics must be available.
    """
    if any(type(value) is not int or value <= 0 for value in (
        min_mem_bytes, min_disk_bytes
    )) or isinstance(max_load, bool) or not isinstance(max_load, (int, float)) \
            or not math.isfinite(max_load) or max_load <= 0:
        raise SafeError("invalid_resource_threshold")
    root = _absolute_path(stage_dir)
    usage = stage_usage(root, max_bytes=max_stage_bytes)
    try:
        memory = (meminfo_reader or _read_meminfo)()
        values = [memory[key] for key in ("MemAvailable", "SwapTotal", "SwapFree")]
        if any(type(value) is not int or value < 0 for value in values):
            raise SafeError("memory_metrics_invalid")
        available, swap_total, swap_free = values
        if swap_free > swap_total:
            raise SafeError("memory_metrics_invalid")
        load = float((load_reader or os.getloadavg)()[0])
        free_bytes = (disk_free_reader or _disk_free)(root)
        if not math.isfinite(load) or load < 0 or type(free_bytes) is not int or free_bytes < 0:
            raise SafeError("resource_metrics_invalid")
    except (OSError, KeyError, TypeError, ValueError, IndexError, AttributeError):
        raise SafeError("resource_metrics_unavailable") from None
    if available < min_mem_bytes:
        raise SafeError("insufficient_available_memory_pause")
    if load > max_load:
        raise SafeError("host_load_too_high_pause")
    if free_bytes < min_disk_bytes:
        raise SafeError("insufficient_staging_filesystem_space_pause")
    return {
        "mem_available_bytes": available,
        "swap_total_bytes": swap_total,
        "swap_free_bytes": swap_free,
        "load_1m": load,
        "disk_free_bytes": free_bytes,
        "stage_bytes": usage["bytes"],
        "stage_files": usage["files"],
    }
