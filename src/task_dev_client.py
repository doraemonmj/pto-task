#!/usr/bin/python3 -I
"""Small in-container client. Only this file and the session socket are mounted."""
import json
import os
import socket
import sys


def submit(path, cwd, args):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.connect(path)
        conn.sendall(json.dumps([cwd, args]).encode())
        while True:
            data = conn.recv(65536)
            if data[:1] == b"x":
                return int(data[1:])
            if data[:1] not in (b"o", b"e"):
                raise ValueError("开发会话已断开")
            stream = sys.stdout if data[:1] == b"o" else sys.stderr
            stream.buffer.write(data[1:])
            stream.buffer.flush()


if __name__ == "__main__":
    try:
        sys.exit(submit("/run/task-submit.sock", os.getcwd(), sys.argv[1:]))
    except (ValueError, OSError) as exc:
        print(f"task-submit: {exc}", file=sys.stderr)
        sys.exit(125)
    except KeyboardInterrupt:
        sys.exit(130)
