"""Storage path layout and cross-process file locking for oh-my-cannjudge."""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

ENV_HOME = "OHMYCANNJUDGE_HOME"
ENV_ACCOUNT = "OHMYCANNJUDGE_ACCOUNT"
DEFAULT_HOME_DIR = Path.home() / ".ohmycannjudge"

_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def resolve_home(home: str | Path | None = None) -> Path:
    """Resolve storage root directory (~/.ohmycannjudge or OHMYCANNJUDGE_HOME)."""
    raw = home or os.environ.get(ENV_HOME)
    if raw:
        return Path(raw).expanduser().resolve()
    return DEFAULT_HOME_DIR.expanduser()


def validate_alias(alias: str) -> str:
    """Validate account alias used as filename segment."""
    if not isinstance(alias, str):
        raise ValueError("账号别名必须是字符串")
    cleaned = alias.strip()
    if not cleaned or not _SAFE_SEGMENT.fullmatch(cleaned):
        raise ValueError("账号别名只能包含字母、数字、点、下划线和连字符，且以字母或数字开头（1-64字符）")
    return cleaned


def validate_id_segment(value: str, label: str = "ID") -> str:
    """Validate problem_id / submission_id used in file paths."""
    if not isinstance(value, str):
        raise ValueError(f"{label} 无效")
    cleaned = value.strip()
    if not cleaned or not _SAFE_SEGMENT.fullmatch(cleaned):
        raise ValueError(f"{label} 格式无效: {value!r}")
    return cleaned


@dataclass(frozen=True)
class AppPaths:
    """Concrete paths under ~/.ohmycannjudge (credentials/config/history index only)."""

    home: Path

    @classmethod
    def from_home(cls, home: str | Path | None = None) -> "AppPaths":
        return cls(home=resolve_home(home))

    @property
    def config_file(self) -> Path:
        return self.home / "config.json"

    @property
    def sessions_dir(self) -> Path:
        return self.home / "sessions"

    @property
    def history_dir(self) -> Path:
        return self.home / "history"

    @property
    def snapshots_dir(self) -> Path:
        return self.home / "snapshots"

    @property
    def lock_file(self) -> Path:
        return self.home / ".state.lock"

    def session_file(self, alias: str) -> Path:
        return self.sessions_dir / f"{validate_alias(alias)}.json"

    def history_file(self, problem_id: str) -> Path:
        return self.history_dir / f"{validate_id_segment(problem_id, 'problem_id')}.json"

    def snapshot_dir(self, problem_id: str, submission_id: str) -> Path:
        return (
            self.snapshots_dir
            / validate_id_segment(problem_id, "problem_id")
            / validate_id_segment(submission_id, "submission_id")
        )

    def ensure_dirs(self) -> None:
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.history_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            for directory in (self.home, self.sessions_dir, self.history_dir):
                try:
                    os.chmod(directory, 0o700)
                except OSError:
                    pass

    @contextlib.contextmanager
    def state_lock(self) -> Iterator[None]:
        """Advisory exclusive lock guarding concurrent CLI writes."""
        self.ensure_dirs()
        if fcntl is None:
            yield
            return
        with self.lock_file.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
