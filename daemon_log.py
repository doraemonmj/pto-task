"""Single bounded log consumer for taskqueue.log. Never handles task output."""

import os
from pathlib import Path
import stat
import sys
import tempfile
import time


MAX_SIZE = 1024 * 1024
KEEP_BYTES = MAX_SIZE // 2
KEEP_LINES = 500


def rotate(path, fd, info, data):
    # Even one arbitrarily long historic line must not make each append rotate.
    tail = os.pread(fd, KEEP_BYTES, info.st_size - KEEP_BYTES)
    lines = tail.partition(b"\n")[2].splitlines(keepends=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".taskqueue-", delete=False) as tmp:
        try:
            tmp.write(b"".join(lines[-KEEP_LINES:]))
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), info.st_mode & 0o666)
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def append(path, data):
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o644)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("expected a regular daemon log")
        if info.st_size > MAX_SIZE:
            rotate(path, fd, info, data)
        elif os.write(fd, data) != len(data):
            raise OSError("short daemon log write")
    finally:
        os.close(fd)


def consume(path, stream):
    lost = 0
    next_warning = 0
    while line := stream.readline(4096):
        if lost:
            line = f"[logger] dropped {lost} records after write errors\n".encode() + line
        try:
            append(path, line)
        except OSError as error:
            lost += 1
            if time.monotonic() >= next_warning:
                print(f"taskqueue: cannot write {path}: {error}", file=sys.stderr, flush=True)
                next_warning = time.monotonic() + 60
        else:
            lost = 0


if __name__ == "__main__":
    # No inherited dispatch, activation or job locks may outlive the daemon.
    os.closerange(3, os.sysconf("SC_OPEN_MAX"))
    consume(Path(sys.argv[1]), sys.stdin.buffer)
