"""Host/device handoff for task-submit. No device or model dependencies."""

import contextlib
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

_allocated = 0
_lock = threading.Lock()


def _directory(role):
    if os.environ.get("TASK_STAGE_ROLE") != role:
        raise RuntimeError("expected task-submit " + role + " stage")
    return Path(os.environ["TASK_STAGE_DIR"])


def snapshot_ready():
    """Request a child ID. This does not enqueue a device request."""
    (_directory("prepare") / "snapshot").touch()


def _memfd():
    if hasattr(os, "memfd_create"):
        return os.memfd_create("task-weights", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    # Some Linux Conda builds omit these bindings even on recent kernels.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.memfd_create(b"task-weights", 0x01 | 0x02)  # CLOEXEC | ALLOW_SEALING
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd


# Linux UAPI constants for the same Python builds.
_GET_SEALS = getattr(fcntl, "F_GET_SEALS", 1034)
_WRITE_BLOCKED = getattr(fcntl, "F_SEAL_WRITE", 8) | getattr(fcntl, "F_SEAL_FUTURE_WRITE", 16)
_ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
_FIXED_SIZE = getattr(fcntl, "F_SEAL_SHRINK", 2) | getattr(fcntl, "F_SEAL_GROW", 4)
_READ_ONLY = getattr(fcntl, "F_SEAL_WRITE", 8) | getattr(fcntl, "F_SEAL_SEAL", 1)


def _rounded(size):
    return ((size + mmap.PAGESIZE - 1) // mmap.PAGESIZE) * mmap.PAGESIZE


@contextlib.contextmanager
def _allocate(size, writable):
    global _allocated
    _directory("prepare")
    if type(size) is not int or size <= 0:
        raise ValueError("buffer size must be a positive integer")
    charge = _rounded(size)
    with _lock:
        if _allocated + charge > int(os.environ["TASK_STAGE_BYTES"]):
            raise MemoryError("allocation exceeds memory reservation")
        _allocated += charge
    try:
        fd = _memfd()
        try:
            os.posix_fallocate(fd, 0, size)
            fcntl.fcntl(fd, _ADD_SEALS, _FIXED_SIZE)
            yield (
                fd,
                dict(
                    path=f"/proc/{os.getpid()}/fd/{fd}",
                    size=size,
                    writable=writable,
                    inode=os.fstat(fd).st_ino,
                ),
            )
        finally:
            os.close(fd)
    finally:
        with _lock:
            _allocated -= charge


@contextlib.contextmanager
def shared_buffer(size, *, writable=False):
    """Yield a staging mapping and descriptor. Hold this context through ready_and_wait."""
    with _allocate(size, writable) as (fd, entry):
        with mmap.mmap(fd, size) as buffer:
            yield buffer, entry


@contextlib.contextmanager
def stage_file(path):
    """Copy a regular file once. Keep the sealed snapshot alive through ready_and_wait."""
    with contextlib.ExitStack() as lifetime:
        # A FIFO must not block before we can check the file type.
        fd_in = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd_in, "rb", buffering=0) as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("expected a regular weights file")
            fd, entry = lifetime.enter_context(_allocate(before.st_size, False))
            with mmap.mmap(fd, before.st_size) as buf, memoryview(buf) as view:
                pos = 0
                while pos < before.st_size:
                    n = source.readinto(view[pos : pos + 8 * 1024 * 1024])
                    if not n:
                        raise IOError("short read while staging file")
                    pos += n
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                raise IOError("file changed during staging")
            fcntl.fcntl(fd, _ADD_SEALS, _READ_ONLY)
        yield entry


def validate(manifest, limit, session=None):
    """Check published storage without reading or copying the payload."""
    if (
        not isinstance(manifest, dict)
        or not isinstance(manifest.get("buffers"), dict)
        or not manifest["buffers"]
    ):
        raise ValueError("manifest requires named buffers")
    sizes = {}
    for name, entry in manifest["buffers"].items():
        if not isinstance(name, str) or not name or not isinstance(entry, dict):
            raise ValueError("invalid buffer descriptor")
        path, size = entry.get("path"), entry.get("size")
        if not isinstance(path, str) or not re.fullmatch(r"/proc/[1-9][0-9]{0,8}/fd/[0-9]{1,9}", path):
            raise ValueError("expected /proc/<pid>/fd/<fd>")
        if session is not None and os.getsid(int(path.split("/")[2])) != session:
            raise ValueError("buffer is outside the preparation session")
        if type(size) is not int or size <= 0 or not isinstance(entry.get("writable", False), bool):
            raise ValueError("invalid buffer size or access mode")
        if not os.readlink(path).startswith("/memfd:"):
            raise ValueError("only memfd buffers are supported")
        flags = os.O_RDWR if entry.get("writable") else os.O_RDONLY
        with os.fdopen(os.open(path, flags | os.O_NONBLOCK), "rb") as handle:
            info = os.fstat(handle.fileno())
            if info.st_ino != entry.get("inode", info.st_ino):
                raise ValueError("buffer descriptor was reused: " + name)
            if entry.get("writable") and fcntl.fcntl(handle, _GET_SEALS) & _WRITE_BLOCKED:
                raise ValueError("read-only memfd advertised as writable: " + name)
            if info.st_size != size:
                raise ValueError("buffer length changed: " + name)
            sizes[info.st_dev, info.st_ino] = _rounded(size)
    if sum(sizes.values()) > limit:
        raise ValueError("published buffers exceed memory reservation")


def ready_and_wait(manifest):
    """Publish once, then hold every source until the scheduler releases this job."""
    directory = _directory("prepare")
    validate(manifest, int(os.environ["TASK_STAGE_BYTES"]), os.getsid(0))
    data = json.dumps(manifest, allow_nan=False).encode()
    if len(data) > 1024 * 1024:
        raise ValueError("manifest exceeds 1 MiB")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        stream.write(data)
    snapshot_ready()
    os.replace(stream.name, directory / "manifest.json")
    while not (directory.parent / "release").exists():
        if not directory.is_dir():
            raise RuntimeError("preparation state directory disappeared")
        time.sleep(0.1)


def manifest():
    """Read the descriptor list of this device invocation."""
    raw = (_directory("device") / "manifest.json").read_bytes()
    expected = os.environ.get("TASK_STAGE_MANIFEST_SHA256")
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("staging manifest changed after admission")
    data = json.loads(raw)
    validate(data, int(os.environ["TASK_STAGE_BYTES"]))
    return data


class _Mapping(mmap.mmap):
    """Hold the reader lease until close(), including exported memory views."""

    def close(self):
        super().close()
        self._lease.close()


def attach(entry):
    """Return a shared mmap. Consumers get read access unless writes were requested."""
    folder = _directory("device").parent
    lease = (folder / "readers").open("rb")
    try:
        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if (folder / "release").exists():
            raise RuntimeError("staging has ended")
        writable = entry.get("writable", False)
        with open(entry["path"], "r+b" if writable else "rb") as handle:
            if "inode" in entry and os.fstat(handle.fileno()).st_ino != entry["inode"]:
                raise ValueError("buffer descriptor was reused")
            mapping = _Mapping(
                handle.fileno(), entry["size"], access=mmap.ACCESS_WRITE if writable else mmap.ACCESS_READ
            )
            mapping._lease = lease
            return mapping
    except BaseException:
        lease.close()
        raise
