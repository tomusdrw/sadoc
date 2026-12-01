"""Issue one GitHub App JWT to the Unix stream accepted by a systemd socket unit."""

from __future__ import annotations

import argparse
import os
import socket
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from .github_app import _MAX_KEY_BYTES, GitHubAppError, sign_app_jwt


@contextmanager
def _fixed_key(path: Path):
    # Walk from the filesystem root with directory descriptors. Neither a parent
    # nor the PEM can be replaced by a symlink between inspection and signing.
    if not path.is_absolute() or ".." in path.parts or not path.name:
        raise GitHubAppError("expected an absolute key path")
    directory_flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    directory = os.open("/", directory_flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid())
            or info.st_mode & 0o077
            or not 0 < info.st_size <= _MAX_KEY_BYTES
        ):
            raise GitHubAppError("expected a protected GitHub App key")
        yield fd
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_id", type=int)
    parser.add_argument("key", type=Path)
    args = parser.parse_args()
    if args.app_id <= 0:
        parser.error("app_id must be positive")
    try:
        with socket.socket(fileno=os.dup(sys.stdin.fileno())) as conn:
            if conn.family != socket.AF_UNIX or conn.type != socket.SOCK_STREAM:
                raise GitHubAppError("expected a Unix stream")
            conn.getpeername()  # Require an accepted connection before opening the key.
            conn.settimeout(10)
            with _fixed_key(args.key) as fd:
                token = sign_app_jwt(args.app_id, key_fd=fd)
            conn.sendall(token.encode("ascii") + b"\n")
    except (OSError, GitHubAppError):
        print("could not issue GitHub App JWT", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
