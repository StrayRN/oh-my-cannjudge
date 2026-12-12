"""Atomic local JSON and POSIX-0600 session cookie persistence.

Credentials (passwords) are never persisted here.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any


def write_bytes_atomic(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    """Atomically write bytes to path, rejecting symlinks and preserving prior contents on failure."""
    path = Path(path).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"目标文件不能是符号链接: {path}")
    fd, temporary = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_json_atomic(path: Path, data: Any, *, mode: int = 0o600) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    write_bytes_atomic(path, payload, mode=mode)


def load_json_file(path: Path) -> Any:
    path = Path(path).expanduser()
    if path.is_symlink():
        raise ValueError(f"数据文件不能是符号链接: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_session(path: Path, data: dict) -> None:
    """Persist session cookies atomically with POSIX 0600 permissions."""
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    write_bytes_atomic(Path(path), payload, mode=0o600)


def load_session(path: Path) -> dict:
    """Read session cookies with symlink and POSIX ownership/permission verification."""
    path = Path(path).expanduser()
    if path.is_symlink():
        raise ValueError("会话文件不能是符号链接")
    with path.open("rb") as stream:
        if os.name != "nt":
            metadata = os.fstat(stream.fileno())
            if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
                raise ValueError("会话文件须属于当前用户且权限为 600；请重新登录")
        payload = stream.read()
    return json.loads(payload)
