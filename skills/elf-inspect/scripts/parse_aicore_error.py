#!/usr/bin/env python3
"""
Ascend 910B4 Runtime `ACL ERR 507015` / `AICORE ERROR` plog Forensic Tool (`parse_aicore_error.py`).

Pure standard-library script for fast on-device / post-mortem triage of AICORE exceptions:
  - Scans newest `~/ascend/log/debug/plog/plog-*.log` (or an explicit file/directory)
  - Extracts `fault kernel_name`, `device_id`/`stream_id`/`task_id`, `core_id`,
    `pc start`, `current` PC, unit error registers (`vec`/`mte`/`ifu`/`ccu`/`cube`/`biu`),
    `errcode`, and `errorStr`
  - Computes exact instruction offset `offset = current_pc - pc_start`
  - Optional `--obj <.o or build_dir>` reverse-maps `offset` via `llvm-readelf` / `llvm-objdump`
    to the faulting `FUNC` symbol, intra-function offset, and surrounding instructions
    (handles CANN 9.0.0 `<not available>` objdump output gracefully)
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_PLOG_DIR = Path.home() / "ascend" / "log" / "debug" / "plog"

RX_FAIL_HDR = re.compile(r"Aicore\s+kernel\s+execute\s+failed", re.IGNORECASE)
RX_KERNEL_NAME = re.compile(r"fault\s+kernel_name\s*=\s*([^,\s.;]+)")
RX_DEV_ID = re.compile(r"device_id\s*=\s*(\d+)")
RX_STREAM_ID = re.compile(r"stream_id\s*=\s*(\d+)")
RX_TASK_ID = re.compile(r"task_id\s*=\s*(\d+)")

RX_EXCEPTION = re.compile(
    r"(?:there\s+is\s+an\s+exception\s+of\s+(aivec|aicore|aic)\s+error|aicore\s+error\s+exception)",
    re.IGNORECASE,
)
RX_CORE_ID = re.compile(r"(?:core\s+id\s+is|core_id\s*[=:])\s*(\d+)", re.IGNORECASE)
RX_ERR_CODE_SHORT = re.compile(r"error\s+code\s*=\s*(0x[0-9a-fA-F]+|\d+)", re.IGNORECASE)
RX_PC_START = re.compile(r"pc[\s_]+start\s*[:=]\s*(0x[0-9a-fA-F]+)", re.IGNORECASE)
RX_PC_CURRENT = re.compile(r"current(?:\s+pc|_pc)?\s*[:=]\s*(0x[0-9a-fA-F]+)", re.IGNORECASE)
RX_UNIT_ERR = re.compile(
    r"\b(vec|mte|ifu|ccu|cube|biu)\s+error\s+info\s*[:=]\s*(0x[0-9a-fA-F]+|\d+)",
    re.IGNORECASE,
)

RX_EXT_ERRCODE = re.compile(r"errcode\s*:\s*\(([^)]+)\)", re.IGNORECASE)
RX_EXT_ERRSTR = re.compile(r"errorStr\s*:\s*([^.\r\n]+)", re.IGNORECASE)

RX_SYM = re.compile(
    r"^\s*\d+:\s+([0-9a-fA-F]+)\s+(\d+|0x[0-9a-fA-F]+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)$"
)
RX_DISASM_ADDR = re.compile(r"^\s*([0-9a-fA-F]+):\s+")


def find_tool(candidates: list[str]) -> str | None:
    for c in candidates:
        p = shutil.which(c)
        if p:
            return p
    return None


def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def diagnose_hints(event: dict[str, Any]) -> list[str]:
    hints: list[str] = []
    err_str = (event.get("error_str") or "").lower()
    units = event.get("unit_errors") or {}

    if "align" in err_str or "misalign" in err_str:
        if "instruction address" in err_str or "addr_misalign" in err_str:
            hints.append(
                "指令地址未对齐（ADDR_MISALIGN）：检查 `.text` 段对齐是否异常（用 elf_gate.py 核查 Al<=4）、"
                "确认编译目标架构与运行时匹配，并检查函数指针/间接跳转偏移。"
            )
        else:
            hints.append(
                "UB/GM 地址未对齐：重点核查 `vgather`、`copy_*_align_b8`、`vconv`、`DataCopy` 的 32B（或指令要求）对齐偏移。"
            )
    if "out of range" in err_str or "overflow" in err_str or "illegal addr" in err_str:
        hints.append(
            "访存越界：检查 UB LocalTensor 分配长度、尾块切分边界、GM `SetGlobalBuffer` 大小及 `DataCopyPad` 长度参数。"
        )
    if "illegal" in err_str and "instruction" in err_str:
        hints.append("非法指令：核对 `--npu-arch=dav-2201` / `ascend910b` 编译选项与目标芯片型号一致。")

    nonzero_units = [k.upper() for k, v in units.items() if _parse_int(v) not in (None, 0)]
    if nonzero_units:
        hints.append(f"非零硬件错误单元: {', '.join(nonzero_units)}（可结合对应单元指令与上方 offset 定位）。")
    return hints


def _parse_int(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw, 0)
    except ValueError:
        return None


def parse_plog_text(text: str, source: str = "<stdin>") -> list[dict[str, Any]]:
    """Parse CANN runtime plog text and return structured AICORE error events."""
    lines = text.splitlines()
    events: list[dict[str, Any]] = []
    exc_indices = [i for i, ln in enumerate(lines) if RX_EXCEPTION.search(ln)]

    for pos, idx in enumerate(exc_indices):
        line = lines[idx]
        m_exc = RX_EXCEPTION.search(line)
        exc_kind = (m_exc.group(1).lower() if m_exc and m_exc.group(1) else "aicore")
        m_core = RX_CORE_ID.search(line)
        m_code = RX_ERR_CODE_SHORT.search(line)
        m_pc_s = RX_PC_START.search(line)
        m_pc_c = RX_PC_CURRENT.search(line)

        unit_errors = {m.group(1).lower(): m.group(2) for m in RX_UNIT_ERR.finditer(line)}

        # Look backward (up to 15 lines, not crossing previous exception) for kernel failure header
        prev_bound = exc_indices[pos - 1] if pos > 0 else -1
        kernel_name = ""
        device_id = None
        stream_id = None
        task_id = None
        for back in range(idx - 1, max(prev_bound, idx - 16), -1):
            bln = lines[back]
            if RX_FAIL_HDR.search(bln) or RX_KERNEL_NAME.search(bln):
                mk = RX_KERNEL_NAME.search(bln)
                if mk:
                    kernel_name = mk.group(1)
                md = RX_DEV_ID.search(bln)
                if md:
                    device_id = int(md.group(1))
                ms = RX_STREAM_ID.search(bln)
                if ms:
                    stream_id = int(ms.group(1))
                mt = RX_TASK_ID.search(bln)
                if mt:
                    task_id = int(mt.group(1))
                break

        # Look forward (up to 15 lines, not crossing next exception) for extend info
        next_bound = exc_indices[pos + 1] if pos + 1 < len(exc_indices) else len(lines)
        ext_errcode = ""
        ext_errstr = ""
        for fwd in range(idx + 1, min(next_bound, idx + 16)):
            fln = lines[fwd]
            me_code = RX_EXT_ERRCODE.search(fln)
            me_str = RX_EXT_ERRSTR.search(fln)
            if me_code or me_str:
                if me_code:
                    ext_errcode = me_code.group(1).strip()
                if me_str:
                    ext_errstr = me_str.group(1).strip()
                break

        pc_start_str = m_pc_s.group(1) if m_pc_s else None
        pc_cur_str = m_pc_c.group(1) if m_pc_c else None
        pc_start_val = _parse_int(pc_start_str)
        pc_cur_val = _parse_int(pc_cur_str)
        offset_val = (
            pc_cur_val - pc_start_val
            if (pc_start_val is not None and pc_cur_val is not None and pc_cur_val >= pc_start_val)
            else None
        )

        ev: dict[str, Any] = {
            "source": source,
            "line_no": idx + 1,
            "exception_type": exc_kind,
            "kernel_name": kernel_name,
            "device_id": device_id,
            "stream_id": stream_id,
            "task_id": task_id,
            "core_id": int(m_core.group(1)) if m_core else None,
            "error_code": m_code.group(1) if m_code else None,
            "pc_start": pc_start_str,
            "current_pc": pc_cur_str,
            "offset": offset_val,
            "offset_hex": f"0x{offset_val:x}" if offset_val is not None else None,
            "unit_errors": unit_errors,
            "extend_errcode": ext_errcode,
            "error_str": ext_errstr,
        }
        ev["hints"] = diagnose_hints(ev)
        events.append(ev)

    return events


def discover_plogs(target: str | Path | None) -> list[Path]:
    """Return candidate plog file(s) sorted newest mtime first."""
    if target is None:
        base = DEFAULT_PLOG_DIR
        if not base.is_dir():
            raise FileNotFoundError(f"默认 plog 目录不存在: {base}（请显式传入日志路径）")
        files = [p for p in base.glob("plog-*.log") if p.is_file()]
        if not files:
            files = [p for p in base.glob("*.log") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files

    p = Path(target).expanduser().resolve()
    if p.is_file():
        return [p]
    if p.is_dir():
        files = [c for c in p.rglob("plog-*.log") if c.is_file()]
        if not files:
            files = [c for c in p.rglob("*.log") if c.is_file()]
        files.sort(key=lambda c: c.stat().st_mtime, reverse=True)
        return files
    raise FileNotFoundError(f"日志路径不存在: {target}")


def parse_elf_func_symbols(readelf_syms: str) -> list[dict[str, Any]]:
    syms: list[dict[str, Any]] = []
    for line in readelf_syms.splitlines():
        m = RX_SYM.match(line)
        if not m:
            continue
        val = int(m.group(1), 16)
        sz_s = m.group(2)
        sz = int(sz_s, 16) if sz_s.startswith("0x") else int(sz_s)
        stype, bind, name = m.group(3), m.group(4), m.group(7)
        if stype == "FUNC" and sz > 0:
            syms.append({"name": name, "addr": val, "size_bytes": sz, "bind": bind})
    syms.sort(key=lambda s: (s["addr"], -s["size_bytes"]))
    return syms


def match_symbol_for_offset(symbols: list[dict[str, Any]], offset: int) -> dict[str, Any] | None:
    """Find the FUNC symbol containing `offset`, or nearest preceding FUNC symbol."""
    for s in symbols:
        if s["addr"] <= offset < s["addr"] + s["size_bytes"]:
            return {
                "exact": True,
                "name": s["name"],
                "addr": s["addr"],
                "addr_hex": f"0x{s['addr']:x}",
                "size_bytes": s["size_bytes"],
                "sym_offset": offset - s["addr"],
                "sym_offset_hex": f"0x{offset - s['addr']:x}",
            }
    preceding = [s for s in symbols if s["addr"] <= offset]
    if preceding:
        best = preceding[-1]
        return {
            "exact": False,
            "name": best["name"],
            "addr": best["addr"],
            "addr_hex": f"0x{best['addr']:x}",
            "size_bytes": best["size_bytes"],
            "sym_offset": offset - best["addr"],
            "sym_offset_hex": f"0x{offset - best['addr']:x}",
        }
    return None


def extract_disasm_context(
    disasm_text: str,
    target_offset: int,
    sym_offset: int,
    context: int = 6,
) -> tuple[list[str], str | None]:
    """Slice +/- context instructions around target_offset (or sym_offset) in objdump output."""
    if "<not available>" in disasm_text:
        return [], "llvm-objdump 返回 <not available>（CANN 9.0.0 elf64-hiipu 预期现象，已保留符号与函数内偏移定位）"
    lines = disasm_text.splitlines()
    addr_lines: list[tuple[int, int]] = []  # (line_idx, parsed_addr)
    for i, ln in enumerate(lines):
        m = RX_DISASM_ADDR.match(ln)
        if m:
            addr_lines.append((i, int(m.group(1), 16)))
    if not addr_lines:
        return [], "反汇编输出中未解析到带地址的指令行"

    hit_pos: int | None = None
    for needle in (target_offset, sym_offset):
        for pos, (_li, addr) in enumerate(addr_lines):
            if addr == needle:
                hit_pos = pos
                break
        if hit_pos is not None:
            break
    if hit_pos is None:
        # Nearest preceding instruction address
        for needle in (target_offset, sym_offset):
            cand = [pos for pos, (_li, addr) in enumerate(addr_lines) if addr <= needle]
            if cand:
                hit_pos = cand[-1]
                break
    if hit_pos is None:
        return [], None

    lo = max(0, hit_pos - context)
    hi = min(len(addr_lines), hit_pos + context + 1)
    snippet: list[str] = []
    for pos in range(lo, hi):
        li, _addr = addr_lines[pos]
        prefix = ">>> " if pos == hit_pos else "    "
        snippet.append(prefix + lines[li].rstrip())
    return snippet, None


def discover_object_file(obj_target: str | Path, kernel_name: str = "") -> Path:
    p = Path(obj_target).expanduser().resolve()
    if p.is_file():
        return p
    if not p.is_dir():
        raise FileNotFoundError(f"目标 .o 或目录不存在: {obj_target}")
    preferred: list[Path] = []
    fallback: list[Path] = []
    for cand in p.rglob("*.o"):
        if not cand.is_file() or cand.is_symlink() or "_tmp_" in cand.name or ".ohmycannjudge" in cand.parts:
            continue
        low = str(cand).lower()
        if "ascend910b" in low or "dav-c220" in low:
            preferred.append(cand)
        elif "cmakefiles" not in low:
            fallback.append(cand)
    pool = preferred or fallback
    if not pool:
        raise FileNotFoundError(f"未在 {p} 下找到 `.o` 文件")
    if kernel_name:
        k_low = kernel_name.lower()
        named = [c for c in pool if c.stem.lower() in k_low or k_low.split("_")[0] in c.stem.lower()]
        if named:
            pool = named
    pool.sort(key=lambda c: c.stat().st_mtime, reverse=True)
    return pool[0]


def resolve_offset_in_obj(obj_path: Path, offset: int, context: int = 6) -> dict[str, Any]:
    readelf = find_tool(["llvm-readelf", "readelf"])
    objdump = find_tool(["llvm-objdump", "objdump"])
    if not readelf:
        return {"object": str(obj_path), "error": "PATH 中未找到 llvm-readelf 或 readelf"}

    rc_sym, out_sym, err_sym = run_cmd([readelf, "-sW", str(obj_path)])
    if rc_sym != 0:
        return {"object": str(obj_path), "error": f"readelf 失败: {err_sym.strip()}"}
    syms = parse_elf_func_symbols(out_sym)
    matched = match_symbol_for_offset(syms, offset)
    info: dict[str, Any] = {"object": str(obj_path), "symbol_match": matched, "disasm": [], "disasm_note": None}

    if matched and objdump:
        rc_d, out_d, _ = run_cmd([objdump, "-d", f"--disassemble={matched['name']}", str(obj_path)])
        if rc_d != 0 and "<not available>" not in out_d:
            info["disasm_note"] = f"objdump 返回非零退出码 ({rc_d})"
        else:
            snippet, note = extract_disasm_context(out_d, offset, matched["sym_offset"], context=context)
            info["disasm"] = snippet
            info["disasm_note"] = note
    elif matched and not objdump:
        info["disasm_note"] = "PATH 中未找到 llvm-objdump / objdump，跳过反汇编"
    return info


def self_test() -> int:
    sample_plog = """
[INFO] RUNTIME(1234,demo):2026-12-12-16:00:00.100.000 normal log line
[ERROR] RUNTIME(1234,demo):2026-12-12-16:00:01.000.000 Aicore kernel execute failed, device_id=0, stream_id=2, report_stream_id=2, task_id=15, flip_num=0, fault kernel_name=SpmmSum_0_mix_aiv, fault kernel info ext=none, program id=3, hash=123456789.
[ERROR] RUNTIME(1234,demo):2026-12-12-16:00:01.001.000 there is an exception of aivec error, core id is 10, error code = 0, dump info: pc start: 0x12c041200000, current: 0x12c041200780, vec error info: 0x10000, mte error info: 0x0, ifu error info: 0x0, ccu error info: 0x0, cube error info: 0x0, biu error info: 0x0
[ERROR] RUNTIME(1234,demo):2026-12-12-16:00:01.002.000 The extend info: errcode:(0, 0x10000, 0) errorStr: instruction address misalign(ADDR_MISALIGN).
"""
    events = parse_plog_text(sample_plog, source="self-test.log")
    assert len(events) == 1, events
    ev = events[0]
    assert ev["kernel_name"] == "SpmmSum_0_mix_aiv", ev
    assert ev["exception_type"] == "aivec", ev
    assert ev["core_id"] == 10 and ev["device_id"] == 0 and ev["stream_id"] == 2 and ev["task_id"] == 15, ev
    assert ev["offset"] == 0x780 and ev["offset_hex"] == "0x780", ev
    assert ev["extend_errcode"] == "0, 0x10000, 0", ev
    assert "ADDR_MISALIGN" in ev["error_str"], ev
    assert ev["unit_errors"]["vec"] == "0x10000", ev

    sample_syms = """
     1: 0000000000000400  2048 FUNC    GLOBAL DEFAULT    2 SpmmSum_0_mix_aiv
     2: 0000000000000c00   512 FUNC    LOCAL  DEFAULT    2 helper_fn
"""
    syms = parse_elf_func_symbols(sample_syms)
    matched = match_symbol_for_offset(syms, ev["offset"])
    assert matched is not None and matched["exact"] is True, matched
    assert matched["name"] == "SpmmSum_0_mix_aiv" and matched["sym_offset"] == 0x380, matched

    sample_disasm = """
0000000000000400 <SpmmSum_0_mix_aiv>:
     778: 11223344   vadd  v0, v1, v2
     77c: 55667788   vmul  v0, v0, v3
     780: 99aabbcc   vgather v4, v5, v6
     784: ddeeff00   pipe_barrier PIPE_V
"""
    snippet, note = extract_disasm_context(sample_disasm, ev["offset"], matched["sym_offset"], context=1)
    assert note is None and len(snippet) == 3, (snippet, note)
    assert snippet[1].startswith(">>> ") and "vgather" in snippet[1], snippet

    # Verify graceful <not available> fallback
    snippet_na, note_na = extract_disasm_context("  780: <not available>", 0x780, 0x380)
    assert not snippet_na and note_na and "<not available>" in note_na

    print("[SELF-TEST PASS] parse_aicore_error verified (plog 3-line parse, offset=0x780, symbol+disasm lookup, <not available> fallback).")
    return 0


def print_events(events: list[dict[str, Any]]) -> None:
    if not events:
        print("未在指定日志中检测到 AICORE / AIVEC 异常事件。")
        return
    print(f"\n共解析到 {len(events)} 条 AICORE 异常事件:")
    for idx, ev in enumerate(events, start=1):
        print(f"\n=== 事件 #{idx} [{ev['exception_type'].upper()}] ({ev['source']}:{ev['line_no']}) ===")
        meta_parts = []
        if ev["kernel_name"]:
            meta_parts.append(f"kernel={ev['kernel_name']}")
        if ev["device_id"] is not None:
            meta_parts.append(f"dev={ev['device_id']}")
        if ev["stream_id"] is not None:
            meta_parts.append(f"stream={ev['stream_id']}")
        if ev["task_id"] is not None:
            meta_parts.append(f"task={ev['task_id']}")
        if ev["core_id"] is not None:
            meta_parts.append(f"core={ev['core_id']}")
        if meta_parts:
            print("  " + " | ".join(meta_parts))
        print(
            f"  pc_start={ev['pc_start'] or '-'} | current_pc={ev['current_pc'] or '-'} | "
            f"offset={ev['offset_hex'] or '-'} ({ev['offset'] if ev['offset'] is not None else '-'} B)"
        )
        if ev["extend_errcode"] or ev["error_str"]:
            print(f"  errcode=({ev['extend_errcode'] or '-'}) | errorStr={ev['error_str'] or '-'}")
        if ev["unit_errors"]:
            nonzero = {k: v for k, v in ev["unit_errors"].items() if _parse_int(v) not in (None, 0)}
            shown = nonzero or ev["unit_errors"]
            print("  unit_errors: " + ", ".join(f"{k}={v}" for k, v in shown.items()))
        for h in ev.get("hints") or []:
            print(f"  [HINT] {h}")

        elf = ev.get("elf_lookup")
        if elf:
            print(f"  ELF 对象: {elf['object']}")
            if elf.get("error"):
                print(f"  [WARN] {elf['error']}")
            elif elf.get("symbol_match"):
                sm = elf["symbol_match"]
                exact_tag = "命中" if sm["exact"] else "最近前驱"
                print(
                    f"  符号反查({exact_tag}): {sm['name']} @ {sm['addr_hex']} "
                    f"(size={sm['size_bytes']} B) + {sm['sym_offset_hex']} ({sm['sym_offset']} B)"
                )
            else:
                print("  符号反查: 未找到匹配 FUNC 符号")
            if elf.get("disasm_note"):
                print(f"  [NOTE] {elf['disasm_note']}")
            for dln in elf.get("disasm") or []:
                print(f"  {dln}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Parse Ascend 910B4 plog ACL ERR 507015 / AICORE ERROR and reverse-lookup PC offset in .o."
    )
    ap.add_argument(
        "log_path",
        nargs="?",
        help=f"plog 文件或目录（默认扫描 {DEFAULT_PLOG_DIR}/plog-*.log 中最新含报错日志）",
    )
    ap.add_argument("--obj", help="可选：编译产物 .o 文件或构建目录，用于反查 offset 对应函数符号与附近指令")
    ap.add_argument("--context", type=int, default=6, help="反汇编上下文行数（默认 6）")
    ap.add_argument("--max-logs", type=int, default=10, help="目录扫描时最多检查的最新日志文件数（默认 10）")
    ap.add_argument("--all-logs", action="store_true", help="扫描目录下所有匹配日志（默认命中首个含报错的新日志后停止）")
    ap.add_argument("--json-out", help="可选：输出 JSON 报告路径")
    ap.add_argument("--self-test", action="store_true", help="运行内置离线自测")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    try:
        logs = discover_plogs(args.log_path)
    except FileNotFoundError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    if not logs:
        print("未找到任何 plog 日志文件。", file=sys.stderr)
        return 1

    all_events: list[dict[str, Any]] = []
    scan_list = logs if args.all_logs else logs[: max(1, args.max_logs)]
    for lf in scan_list:
        try:
            text = lf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        evs = parse_plog_text(text, source=str(lf))
        if evs:
            all_events.extend(evs)
            if not args.all_logs:
                break

    if args.obj and all_events:
        for ev in all_events:
            if ev["offset"] is None:
                continue
            try:
                obj_file = discover_object_file(args.obj, kernel_name=ev.get("kernel_name") or "")
                ev["elf_lookup"] = resolve_offset_in_obj(obj_file, ev["offset"], context=args.context)
            except FileNotFoundError as exc:
                ev["elf_lookup"] = {"object": str(args.obj), "error": str(exc)}

    print_events(all_events)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(all_events, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[WROTE] {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
