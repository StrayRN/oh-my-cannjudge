"""CANNJudge project extraction, validation, and editable source collection."""

from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

MANIFEST = ".cannjudge-project.json"
SNAPSHOT_META_DIR = ".ohmycannjudge"
PROTECTED_KERNEL_FILES = {"main.asc", "judge.asc", "data_utils.h"}
KERNEL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.(asc|h)\Z")
SINGLE_FILE_WARN_BYTES = 420 * 1024
SINGLE_FILE_MAX_BYTES = 500 * 1024
TOTAL_PAYLOAD_WARN_BYTES = 900 * 1024
TOTAL_PAYLOAD_MAX_BYTES = 1024 * 1024

_RX_CPP_LEX = re.compile(
    r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*.*?\*/',
    re.DOTALL,
)
_RX_SIM_CID_STUB = re.compile(r"\bSIM_CID\b")
_RX_ALIGNED_ATTR = re.compile(r"__attribute__\s*\(\s*\(\s*aligned\s*\(\s*(\d+)\s*\)\s*\)\s*\)")
_RX_ALIGNAS_ATTR = re.compile(r"\balignas\s*\(\s*(\d+)\s*\)")
_RX_GETENV_CALL = re.compile(r"\b(?:std::)?getenv\s*\(")


def _strip_cpp_comments(text: str) -> str:
    """Strip C/C++ comments in a single left-to-right pass while preserving string/char literals."""
    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith("//") or tok.startswith("/*"):
            return " "
        return tok

    return _RX_CPP_LEX.sub(_repl, text)


def check_source_hygiene(files: list[dict[str, str]]) -> list[str]:
    """Block simulator SIM_CID stubs and warn on >=64B aligned/alignas attributes or getenv() residue."""
    warnings_list: list[str] = []
    for item in files:
        path = str(item.get("path") or "")
        content = item.get("content")
        if not isinstance(content, str) or content == "":
            continue
        code = _strip_cpp_comments(content)
        if _RX_SIM_CID_STUB.search(code):
            raise ValueError(
                f"检测到仿真桩残留 SIM_CID: {path}（请移除单核仿真代码后再提交，避免消耗 183s 冷却）"
            )
        for m in _RX_ALIGNED_ATTR.finditer(code):
            align_val = int(m.group(1))
            if align_val >= 64:
                warnings_list.append(
                    f"检测到高对齐属性 __attribute__((aligned({align_val}))): {path}"
                    f"（若作用于函数/全局符号可能抬高 .text Al>={align_val}，建议配合 --elf-gate 确认 .o 对齐）"
                )
        for m in _RX_ALIGNAS_ATTR.finditer(code):
            align_val = int(m.group(1))
            if align_val >= 64:
                warnings_list.append(
                    f"检测到高对齐声明 alignas({align_val}): {path}"
                    f"（若抬高段对齐 Al>={align_val} 可能诱发异常，建议配合 --elf-gate 确认 .o 对齐）"
                )
        if _RX_GETENV_CALL.search(code):
            warnings_list.append(
                f"检测到环境变量读取 getenv(): {path}（请确认非本地调试/仿真残留）"
            )
    return warnings_list


def check_file_size_limits(files: list[dict[str, str]]) -> list[str]:
    """Enforce single-file 500 KB and wire JSON 1 MiB payload limits."""
    warnings_list: list[str] = []
    raw_total_bytes = 0
    non_empty: list[dict[str, str]] = []
    for item in files:
        path = str(item.get("path") or "")
        content = item.get("content")
        if not isinstance(content, str) or content == "":
            continue
        size = len(content.encode("utf-8"))
        raw_total_bytes += size
        non_empty.append({"path": path, "content": content})
        if size > SINGLE_FILE_MAX_BYTES:
            raise ValueError(
                f"单文件超过 CANNJudge 500 KB 上限: {path} ({size / 1024:.1f} KB > 500.0 KB)"
            )
        if size > SINGLE_FILE_WARN_BYTES:
            warnings_list.append(
                f"单文件接近 CANNJudge 500 KB 上限: {path} ({size / 1024:.1f} KB / 500.0 KB)"
            )
    # Match requests.post(..., json=...) wire serialization (ensure_ascii=True expands CJK/escapes)
    wire_bytes = len(json.dumps(non_empty, ensure_ascii=True).encode("utf-8")) + 128 if non_empty else 0
    if wire_bytes > TOTAL_PAYLOAD_MAX_BYTES:
        raise ValueError(
            f"总提交载荷超过 1024 KB (1 MiB) 上限: JSON 实际传输 {wire_bytes / 1024:.1f} KB "
            f"(源码原始 {raw_total_bytes / 1024:.1f} KB) > 1024.0 KB"
        )
    if wire_bytes > TOTAL_PAYLOAD_WARN_BYTES:
        warnings_list.append(
            f"总提交载荷接近 1024 KB 上限: JSON 实际传输 {wire_bytes / 1024:.1f} KB "
            f"(源码原始 {raw_total_bytes / 1024:.1f} KB) / 1024.0 KB"
        )
    return warnings_list


def validate_submission_files(files: list[dict[str, str]]) -> list[str]:
    """Run size-limit checks and source hygiene checks once, returning all non-blocking warnings."""
    return check_file_size_limits(files) + check_source_hygiene(files)


def relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value:
        raise ValueError("工程文件路径无效")
    path = PurePosixPath(value)
    if path.is_absolute() or any(p in ("", ".", "..") for p in value.split("/")):
        raise ValueError("工程文件路径必须位于工程目录中")
    return path.as_posix()


def template_files(template: dict) -> dict[str, dict]:
    data = template.get("data", template) if isinstance(template, dict) else {}
    items = data.get("files", [])
    if not isinstance(items, list):
        raise ValueError("模板 files 格式错误")
    result: dict[str, dict] = {}
    for item in items:
        path = relative_path(item.get("path") or item.get("key"))
        if path.casefold() in {key.casefold() for key in result}:
            raise ValueError("模板含重复文件路径")
        if not isinstance(item.get("content"), str):
            raise ValueError("模板文件缺少文本内容")
        result[path] = dict(item, path=path, editable=item.get("editable") is not False)
    return result


def _write_project_manifest(
    staged_project: Path,
    problem: dict,
    template: dict | None,
    problem_url: str | None = None,
) -> None:
    files = template_files(template or {})
    (staged_project / MANIFEST).write_text(
        json.dumps(
            {
                "version": 1,
                "problem_id": problem["_id"],
                "problem_title": problem.get("title") or problem.get("name") or "",
                "problem_url": problem_url or "",
                "code_template": problem.get("code_template"),
                "files": [
                    {
                        "path": path,
                        "editable": item["editable"],
                        "sha256": hashlib.sha256(item["content"].encode("utf-8")).hexdigest(),
                    }
                    for path, item in files.items()
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def _publish_package(content: bytes, package: Path, staged_project: Path, destination: Path) -> None:
    if destination.exists() or package.exists():
        raise ValueError("输出目录已有 project 或 project.zip，请选择新目录以免覆盖代码")
    created_package = False
    try:
        with package.open("xb") as stream:
            created_package = True
            stream.write(content)
        staged_project.rename(destination)
    except BaseException:
        if created_package:
            package.unlink(missing_ok=True)
        raise


def extract_package(
    content: bytes,
    output_dir: str | Path,
    problem: dict | None = None,
    template: dict | None = None,
    problem_url: str | None = None,
) -> str:
    output = Path(output_dir)
    destination = output / "project"
    package = output / "project.zip"
    if destination.exists() or package.exists():
        raise ValueError("输出目录已有 project 或 project.zip，请选择新目录以免覆盖代码")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        total = 0
        seen: set[str] = set()
        for info in archive.infolist():
            path = relative_path(info.filename.rstrip("/"))
            if path.casefold() in seen:
                raise ValueError("压缩包含重复文件路径")
            seen.add(path.casefold())
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("压缩包不允许符号链接")
            total += info.file_size
            if total > 256 * 1024 * 1024:
                raise ValueError("解压工程超过 256 MiB，请手动检查下载包")
        output.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".cannjudge-", dir=output) as staging_dir:
            staged_project = Path(staging_dir) / "project"
            staged_project.mkdir()
            archive.extractall(staged_project)
            if problem is not None:
                _write_project_manifest(staged_project, problem, template, problem_url=problem_url)
            _publish_package(content, package, staged_project, destination)
    return str(destination)


def locate_root(project_dir: str | Path, required_paths: list[str]) -> Path:
    base = Path(project_dir).resolve()
    if not base.is_dir():
        raise ValueError("工程目录不存在")
    candidates = [base, base / "code", base / "project", base / "project" / "code"]
    candidates.extend(
        p for p in base.iterdir()
        if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
    )
    matches = []
    for candidate in dict.fromkeys(candidates):
        if all((candidate / p).is_file() for p in required_paths):
            matches.append(candidate)
    if len(matches) != 1:
        raise ValueError("未找到唯一工程根目录，请指向包含所有可编辑模板文件的目录")
    return matches[0]


def read_source(root: Path, name: str) -> str:
    path = root / relative_path(name)
    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"源码文件越出工程目录: {name}")
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError(f"源码文件过大: {name}")
    return path.read_text(encoding="utf-8-sig")


def collect_kernel_files(
    project_dir: str | Path,
    template: dict,
    problem_id: str,
    *,
    validate: bool = True,
) -> list[dict[str, str]]:
    items = template_files(template)
    required = [p for p, item in items.items() if item["editable"]]
    if not required:
        raise ValueError("核函数模板没有可编辑文件，停止提交")
    base = Path(project_dir).resolve()
    for manifest in (base / MANIFEST, base.parent / MANIFEST):
        if manifest.is_file():
            if json.loads(manifest.read_text(encoding="utf-8")).get("problem_id") != problem_id:
                raise ValueError("工程所属题目与提交目标不同")
    root = locate_root(base, required)
    for name, item in items.items():
        if not item["editable"] and (root / name).is_file():
            if read_source(root, name).replace("\r\n", "\n") != item["content"].replace("\r\n", "\n"):
                raise ValueError(f"平台只读模板文件已修改: {name}")
    names = set(required)
    for path in root.iterdir():
        if path.name in items or not path.is_file():
            continue
        if path.name in PROTECTED_KERNEL_FILES:
            raise ValueError(f"禁止添加评测框架文件: {path.name}")
        if path.suffix.lower() in {".asc", ".h"}:
            if len(path.name) > 128 or not KERNEL_NAME.fullmatch(path.name):
                raise ValueError(f"不支持的核函数文件名: {path.name}")
            names.add(path.name)
    files = []
    for name in sorted(names):
        if name in PROTECTED_KERNEL_FILES:
            raise ValueError(f"禁止提交评测框架文件: {name}")
        if not KERNEL_NAME.fullmatch(name) or len(name) > 128:
            raise ValueError(f"核函数源码必须是根目录的 .asc 或 .h 文件: {name}")
        content = read_source(root, name)
        if not content.strip():
            raise ValueError(f"可编辑源码为空: {name}")
        files.append({"path": name, "content": content})
    if validate:
        validate_submission_files(files)
    return files


def collect_template_files(
    project_dir: str | Path,
    template: dict,
    problem_id: str,
    *,
    validate: bool = True,
) -> list[dict[str, str]]:
    """Collect editable files strictly matching `/template` relative paths (e.g. gitcode_template_noopapi)."""
    items = template_files(template)
    required = sorted(p for p, item in items.items() if item["editable"])
    if not required:
        raise ValueError("题目模板没有可编辑文件，停止提交")
    base = Path(project_dir).resolve()
    _check_manifest_problem_id(base, problem_id)
    root = locate_root(base, required)
    for name, item in items.items():
        if not item["editable"] and (root / name).is_file():
            if read_source(root, name).replace("\r\n", "\n") != item["content"].replace("\r\n", "\n"):
                raise ValueError(f"平台只读模板文件已修改: {name}")
    files: list[dict[str, str]] = []
    for name in required:
        content = read_source(root, name)
        if not content.strip():
            raise ValueError(f"可编辑源码为空: {name}")
        files.append({"path": name, "content": content})
    if validate:
        validate_submission_files(files)
    return files


def _check_manifest_problem_id(base: Path, problem_id: str | None) -> None:
    if not problem_id:
        return
    for manifest in (base / MANIFEST, base.parent / MANIFEST, base / "project" / MANIFEST):
        if manifest.is_file():
            if json.loads(manifest.read_text(encoding="utf-8")).get("problem_id") != problem_id:
                raise ValueError("工程所属题目与提交目标不同")


def collect_registry_submission(
    project_dir: str | Path,
    problem_id: str | None = None,
    *,
    validate: bool = True,
) -> tuple[dict[str, str], dict[str, str]]:
    """Collect traditional registry operator fields together with original relative paths."""
    base = Path(project_dir).resolve()
    if not base.is_dir():
        raise ValueError("工程目录不存在")
    _check_manifest_problem_id(base, problem_id)
    candidates = [base, base / "code", base / "project", base / "project" / "code"]
    roots = [c for c in dict.fromkeys(candidates) if (c / "op_host").is_dir() and (c / "op_kernel").is_dir()]
    if len(roots) == 1:
        root = roots[0]
    elif len(roots) > 1:
        raise ValueError("未找到唯一传统算子工程目录，请指向包含 op_host 与 op_kernel 的目录")
    else:
        root = base / "code" if (base / "code").is_dir() else base
    patterns = {
        "tiling_h": "op_kernel/*_tiling.h",
        "tiling_key_h": "op_kernel/tiling_key_*.h",
        "host_cpp": "op_host/*.cpp",
        "kernel_cpp": "op_kernel/*.cpp",
    }
    result: dict[str, str] = {}
    source_paths: dict[str, str] = {}
    size_items: list[dict[str, str]] = []
    for key, pattern in patterns.items():
        matches = sorted(root.glob(pattern))
        if key == "kernel_cpp":
            matches = [p for p in matches if "_tiling" not in p.name]
        if not matches and key == "tiling_key_h":
            result[key] = ""
        elif len(matches) != 1:
            raise ValueError(f"传统工程 {key} 必须有唯一匹配文件，实际 {len(matches)} 个")
        else:
            rel = matches[0].relative_to(root).as_posix()
            content = read_source(root, rel)
            result[key] = content
            source_paths[key] = rel
            size_items.append({"path": rel, "content": content})
    if validate:
        validate_submission_files(size_items)
    return result, source_paths


def collect_registry_files(project_dir: str | Path, problem_id: str | None = None) -> dict[str, str]:
    fields, _ = collect_registry_submission(project_dir, problem_id=problem_id)
    return fields


def resolve_snapshot_root(project_dir: str | Path) -> Path:
    """Return <project_dir>/.ohmycannjudge/snapshots and ensure .gitignore is written."""
    base = Path(project_dir).expanduser().resolve()
    if not base.is_dir():
        raise ValueError(f"工程目录不存在: {project_dir}")
    meta_dir = base / SNAPSHOT_META_DIR
    snap_root = meta_dir / "snapshots"
    snap_root.mkdir(parents=True, exist_ok=True)
    gitignore = meta_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("# oh-my-cannjudge local submission snapshots\n*\n", encoding="utf-8")
    return snap_root
