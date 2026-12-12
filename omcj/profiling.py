"""Minimal ELF pre-submit gate adapter for `skills/elf-inspect/scripts/elf_gate.py`.

All Ascend 910B4 profiling skills remain standalone via their own `scripts/*.py`;
this module only bridges `elf_gate.py` so `submit --elf-gate` avoids burning 183s CD.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

from .client import CANNJudgeError
from .project_files import SNAPSHOT_META_DIR

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
ELF_GATE_SCRIPT = PLUGIN_ROOT / "skills" / "elf-inspect" / "scripts" / "elf_gate.py"

_ELF_MODULE: ModuleType | None = None


def load_elf_gate() -> ModuleType:
    """Dynamically load `skills/elf-inspect/scripts/elf_gate.py` as single source of truth."""
    global _ELF_MODULE
    if _ELF_MODULE is not None:
        return _ELF_MODULE
    if not ELF_GATE_SCRIPT.is_file():
        raise CANNJudgeError(f"未找到 ELF 检查脚本: {ELF_GATE_SCRIPT}")
    spec = importlib.util.spec_from_file_location("omcj_elf_gate", str(ELF_GATE_SCRIPT))
    if spec is None or spec.loader is None:
        raise CANNJudgeError(f"无法加载 ELF 检查脚本: {ELF_GATE_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _ELF_MODULE = mod
    return mod


SOURCE_SUFFIXES = frozenset({".asc", ".h", ".hpp", ".cpp", ".c"})
IGNORED_SOURCE_DIRS = frozenset(
    {
        SNAPSHOT_META_DIR,
        ".git",
        "build",
        "build_out",
        "__pycache__",
        ".pytest_cache",
        "CMakeFiles",
    }
)


def find_latest_source_mtime(root: str | Path) -> tuple[float, Path | None]:
    """Return (mtime, path) of the newest C/C++/Ascend source file under root."""
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        return 0.0, None
    latest_mtime = 0.0
    latest_path: Path | None = None
    for cand in base.rglob("*"):
        if cand.is_symlink() or not cand.is_file():
            continue
        if cand.suffix.lower() not in SOURCE_SUFFIXES:
            continue
        rel_parts = cand.relative_to(base).parts[:-1]
        if any(part in IGNORED_SOURCE_DIRS for part in rel_parts):
            continue
        try:
            mt = cand.stat().st_mtime
        except OSError:
            continue
        if mt > latest_mtime:
            latest_mtime = mt
            latest_path = cand
    return latest_mtime, latest_path


def find_ascend_objects(target: str | Path, *, all_objects: bool = True) -> list[Path]:
    """Locate compiled Ascend 910B `.o` object(s) by reusing `elf_gate.expand_object_targets`."""
    mod = load_elf_gate()
    try:
        chosen = mod.expand_object_targets([str(target)])
    except FileNotFoundError as exc:
        raise CANNJudgeError(f"未找到可用 `.o` 文件: {exc}") from None
    return chosen if all_objects else [chosen[0]]


def run_elf_audit(
    target: str | Path,
    *,
    l1i_warn_kb: float = 14.0,
    disasm: bool = False,
    all_objects: bool = True,
    source_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run static `.o` ELF check via `skills/elf-inspect/scripts/elf_gate.py`.

    Audits all matching non-temporary `.o` files by default and compares each `.o` mtime
    against the newest source file under `source_dir` (or `target` when it is a directory)
    to flag stale build artifacts before burning a 183s submit cooldown.
    """
    mod = load_elf_gate()
    objs = find_ascend_objects(target, all_objects=all_objects)

    src_root: Path | None = None
    if source_dir is not None:
        cand_root = Path(source_dir).expanduser().resolve()
        if cand_root.is_dir():
            src_root = cand_root
    else:
        target_path = Path(target).expanduser().resolve()
        if target_path.is_dir():
            src_root = target_path

    latest_src_mtime = 0.0
    latest_src_path: Path | None = None
    if src_root is not None:
        latest_src_mtime, latest_src_path = find_latest_source_mtime(src_root)

    results = []
    all_fails: list[str] = []
    all_stale: list[str] = []
    all_warns: list[str] = []
    for obj in objs:
        try:
            raw_res = mod.audit_obj(obj, l1i_warn_kb=l1i_warn_kb, disasm=disasm)
        except RuntimeError as exc:
            raise CANNJudgeError(str(exc)) from None
        res = dict(raw_res)
        res["fails"] = list(raw_res.get("fails", []))
        res["warns"] = list(raw_res.get("warns", []))
        res["stale"] = False

        if latest_src_path is not None and src_root is not None:
            try:
                obj_mtime = obj.stat().st_mtime
            except OSError:
                obj_mtime = latest_src_mtime
            if latest_src_mtime > obj_mtime + 1e-6:
                src_rel = latest_src_path.relative_to(src_root).as_posix()
                stale_msg = f"编译产物已过期（STALE）: 源码 {src_rel} 新于 {obj.name}，请重新编译"
                res["stale"] = True
                res["stale_reason"] = stale_msg
                if res.get("status") != "FAIL":
                    res["status"] = "STALE"
                all_stale.append(f"[{obj.name}] {stale_msg}")

        results.append(res)
        all_fails.extend(f"[{obj.name}] {msg}" for msg in res["fails"])
        all_warns.extend(f"[{obj.name}] {msg}" for msg in res["warns"])

    if all_fails:
        overall = "FAIL"
    elif all_stale:
        overall = "STALE"
    elif all_warns:
        overall = "WARN"
    else:
        overall = "PASS"
    return {
        "status": overall,
        "stale": bool(all_stale),
        "object_count": len(results),
        "fails": all_fails,
        "stale_reasons": all_stale,
        "warns": all_warns,
        "objects": results,
    }
