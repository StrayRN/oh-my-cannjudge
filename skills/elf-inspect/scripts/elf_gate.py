#!/usr/bin/env python3
"""
Ascend 910B4 Compiled `.o` / ELF Hygiene Gate (`elf_gate.py`).

CPU-only check (run in <3s after `bisheng` / `build.sh`, no NPU needed).
Checks:
  - `.text` alignment (`Al=4` PASS; `Al>=64` FAIL — avoids Al=128 MIX_AIC_1_2 WA)
  - Unwanted `ClearWorkspace` symbols
  - `g_sysWorkspaceReserved` (`SetSysWorkspaceForce`) & `g_opSystemRunCfg` & `.rodata` relocations
  - Hot symbol sizes vs 14 KB / 16 KB L1I cliff
  - Far symbol jumps (> 128 KB offset spread between entry and noinline callees)
  - Optional `--disasm` instruction counters (handles CANN 9.0.0 `<not available>` gracefully)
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


def find_tool(candidates: list[str]) -> str | None:
    for c in candidates:
        p = shutil.which(c)
        if p:
            return p
    return None


def run_cmd(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout, proc.stderr


def parse_sections(readelf_s: str) -> list[dict[str, Any]]:
    secs = []
    # Match llvm-readelf -S lines: [ 2] .text PROGBITS addr off size es flg lk inf al
    rx = re.compile(r"\[\s*\d+\]\s+(\S+)\s+(\S+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)\s+[0-9a-fA-F]+\s+\S*\s+\d+\s+\d+\s+(\d+)")
    for line in readelf_s.splitlines():
        m = rx.search(line)
        if m:
            secs.append(
                {
                    "name": m.group(1),
                    "type": m.group(2),
                    "size_bytes": int(m.group(5), 16),
                    "align": int(m.group(6)),
                }
            )
    return secs


def parse_symbols(readelf_syms: str) -> list[dict[str, Any]]:
    syms = []
    # Num: Value Size Type Bind Vis Ndx Name
    rx = re.compile(r"^\s*\d+:\s+([0-9a-fA-F]+)\s+(\d+|0x[0-9a-fA-F]+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)$")
    for line in readelf_syms.splitlines():
        m = rx.match(line)
        if not m:
            continue
        val = int(m.group(1), 16)
        sz_s = m.group(2)
        sz = int(sz_s, 16) if sz_s.startswith("0x") else int(sz_s)
        stype, bind, name = m.group(3), m.group(4), m.group(7)
        if stype == "FUNC" and sz > 0:
            off_2k = val % 2048
            span_2k = off_2k + sz
            min_icp_pages = (sz + 2044 + 2047) // 2048
            syms.append(
                {
                    "name": name,
                    "addr": val,
                    "size_bytes": sz,
                    "size_kb": round(sz / 1024.0, 2),
                    "off_2k": off_2k,
                    "span_2k": span_2k,
                    "min_icp_pages": min_icp_pages,
                    "bind": bind,
                }
            )
    syms.sort(key=lambda x: -x["size_bytes"])
    return syms


def expand_object_targets(inputs: list[str]) -> list[Path]:
    """Expand file or directory arguments into non-temporary Ascend `.o` paths."""
    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw in inputs:
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Path not found: {raw}")
        if p.is_file():
            if p not in seen:
                seen.add(p)
                resolved.append(p)
            continue
        preferred: list[Path] = []
        fallback: list[Path] = []
        for cand in p.rglob("*.o"):
            if not cand.is_file() or cand.is_symlink():
                continue
            if ".ohmycannjudge" in cand.parts or "_tmp_" in cand.name:
                continue
            low = str(cand).lower()
            if "ascend910b" in low or "dav-c220" in low:
                preferred.append(cand)
            elif "cmakefiles" not in low:
                fallback.append(cand)
        chosen = preferred or fallback
        if not chosen:
            raise FileNotFoundError(f"No compiled .o files found under directory: {raw}")
        chosen.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        for cand in chosen:
            rc = cand.resolve()
            if rc not in seen:
                seen.add(rc)
                resolved.append(rc)
    return resolved


def parse_relocs(readelf_r: str) -> dict[str, int]:
    counts = {
        "g_sysWorkspaceReserved": 0,
        "g_opSystemRunCfg": 0,
        "g_vecTPipePtr": 0,
        "rodata_refs": 0,
    }
    for line in readelf_r.splitlines():
        if "g_sysWorkspaceReserved" in line:
            counts["g_sysWorkspaceReserved"] += 1
        if "g_opSystemRunCfg" in line:
            counts["g_opSystemRunCfg"] += 1
        if "g_vecTPipePtr" in line:
            counts["g_vecTPipePtr"] += 1
        if ".rodata" in line or "switch.table" in line:
            counts["rodata_refs"] += 1
    return counts


def audit_obj(obj_path: Path, l1i_warn_kb: float = 14.0, disasm: bool = False) -> dict[str, Any]:
    readelf = find_tool(["llvm-readelf", "readelf"])
    objdump = find_tool(["llvm-objdump", "objdump"])
    if not readelf:
        raise RuntimeError("Neither llvm-readelf nor readelf found in PATH.")

    rc_sec, out_sec, _ = run_cmd([readelf, "-SW", str(obj_path)])
    if rc_sec != 0:
        _, out_sec, _ = run_cmd([readelf, "-S", str(obj_path)])
    _, out_sym, _ = run_cmd([readelf, "-sW", str(obj_path)])
    _, out_rel, _ = run_cmd([readelf, "-rW", str(obj_path)])

    sections = parse_sections(out_sec)
    symbols = parse_symbols(out_sym)
    relocs = parse_relocs(out_rel)

    text_secs = [s for s in sections if s["name"] == ".text" or s["name"].startswith(".text.")]
    rodata_secs = [s for s in sections if s["name"] == ".rodata" or s["name"].startswith(".rodata.")]
    text_size_bytes = sum(s["size_bytes"] for s in text_secs)
    text_align = max((s["align"] for s in text_secs), default=0)
    rodata_bytes = sum(s["size_bytes"] for s in rodata_secs)
    bad_text_secs = [s for s in text_secs if s["align"] >= 64]

    fails: list[str] = []
    warns: list[str] = []

    if bad_text_secs:
        detail = ", ".join(f"{s['name']}(Al={s['align']})" for s in bad_text_secs[:4])
        fails.append(f".text section alignment >= 64: {detail} (MUST be <=4; Al=128 causes MIX_AIC_1_2 WA!)")
    clear_ws = [s["name"] for s in symbols if "ClearWorkspace" in s["name"]]
    if clear_ws:
        warns.append(f"ClearWorkspace symbols present ({len(clear_ws)}): {', '.join(clear_ws[:3])}")
    if relocs["g_sysWorkspaceReserved"] > 0:
        warns.append(f"g_sysWorkspaceReserved relocs={relocs['g_sysWorkspaceReserved']} (SetSysWorkspaceForce +0.17..0.30us prologue tax)")
    if relocs["g_vecTPipePtr"] > 0:
        warns.append(f"g_vecTPipePtr relocs={relocs['g_vecTPipePtr']} (TPipe active — watch GM stack spills on small keys)")
    if rodata_bytes > 0 or relocs["rodata_refs"] > 0:
        ro_names = ", ".join(f"{s['name']}({s['size_bytes']}B)" for s in rodata_secs[:4] if s["size_bytes"] > 0)
        ro_detail = f" [{ro_names}]" if ro_names else ""
        warns.append(f".rodata total={rodata_bytes} B{ro_detail}, relocs={relocs['rodata_refs']} (verify no hot-loop DCCI stalls)")

    big_syms = [s for s in symbols if s["size_kb"] >= l1i_warn_kb]
    if big_syms:
        top_str = ", ".join(f"{s['name'][:48]}({s['size_kb']}KB)" for s in big_syms[:5])
        warns.append(f"{len(big_syms)} FUNC symbols >= {l1i_warn_kb} KB L1I cliff: {top_str}")

    if text_size_bytes > 128 * 1024 and len(symbols) > 1:
        span_kb = round((max(s["addr"] for s in symbols) - min(s["addr"] for s in symbols)) / 1024.0, 1)
        if span_kb > 256.0:
            warns.append(f"Wide .text address span ({span_kb} KB) — check far noinline jumps for ICacheMiss")

    disasm_note = None
    disasm_counts: dict[str, dict[str, int]] = {}
    if disasm and objdump:
        for s in symbols[:8]:
            rc_d, out_d, _ = run_cmd([objdump, "-d", f"--disassemble={s['name']}", str(obj_path)])
            if "<not available>" in out_d or rc_d != 0:
                disasm_note = "objdump returned <not available> (expected on CANN 9.0.0 elf64-hiipu; use msprof op simulator for dynamic opcode counts)"
                break
            c = {"st_spill": 0, "dcci": 0, "movemask": 0, "ffts": 0, "icache_preload": 0, "wait_flag": 0}
            for ln in out_d.splitlines():
                if "ST_XD_XN_IMM" in ln or "st.b64" in ln:
                    c["st_spill"] += 1
                if "DCCI" in ln or "dcci" in ln:
                    c["dcci"] += 1
                if "MOVEMASK" in ln or "set_vector_mask" in ln:
                    c["movemask"] += 1
                if "set_ffts_base_addr" in ln:
                    c["ffts"] += 1
                if "icache_preload" in ln:
                    c["icache_preload"] += 1
                if "WAIT_FLAG" in ln:
                    c["wait_flag"] += 1
            disasm_counts[s["name"]] = c

    return {
        "object": str(obj_path),
        "file_size_kb": round(obj_path.stat().st_size / 1024.0, 2),
        "status": "FAIL" if fails else ("WARN" if warns else "PASS"),
        "text_size_kb": round(text_size_bytes / 1024.0, 2),
        "text_align": text_align,
        "rodata_bytes": rodata_bytes,
        "func_count": len(symbols),
        "relocs": relocs,
        "fails": fails,
        "warns": warns,
        "top_symbols": symbols[:15],
        "disasm_note": disasm_note,
        "disasm_counts": disasm_counts,
    }


def self_test() -> int:
    sample_sec = """
  [ 2] .text             PROGBITS        0000000000000000 000080 06d8c8 00  AX  0   0 128
  [ 5] .rodata           PROGBITS        0000000000000000 06d948 000060 00   A  0   0  8
"""
    sample_sym = """
     1: 0000000000000000 18432 FUNC    GLOBAL DEFAULT    2 MyOp_0_mix_aiv
     2: 0000000000004800   512 FUNC    GLOBAL DEFAULT    2 ClearWorkspaceImpl
"""
    sample_rel = """
0000000000000050 R_AARCH64_ABS64 g_sysWorkspaceReserved
0000000000000160 R_AARCH64_ABS64 g_vecTPipePtr
"""
    secs = parse_sections(sample_sec)
    syms = parse_symbols(sample_sym)
    rels = parse_relocs(sample_rel)
    assert secs[0]["align"] == 128 and secs[1]["size_bytes"] == 96, secs
    assert len(syms) == 2 and syms[0]["size_kb"] == 18.0 and syms[0]["min_icp_pages"] == 10, syms
    assert rels["g_sysWorkspaceReserved"] == 1 and rels["g_vecTPipePtr"] == 1, rels
    print("[SELF-TEST PASS] elf_gate parsers verified (Al=128, .rodata, >14KB L1I, 2K_span, ClearWorkspace, relocs).")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Ascend 910B4 .o ELF Hygiene Gate.")
    ap.add_argument("objects", nargs="*", help="Compiled .o file(s) or build/project directory(ies) to audit.")
    ap.add_argument("--l1i-warn-kb", type=float, default=14.0, help="Warn on FUNC symbols >= KB (default: 14.0).")
    ap.add_argument("--disasm", action="store_true", help="Attempt llvm-objdump opcode counting on top symbols.")
    ap.add_argument("--json-out", default=None, help="Optional JSON report path.")
    ap.add_argument("--strict", action="store_true", help="Return non-zero on FAIL.")
    ap.add_argument("--strict-warn", action="store_true", help="Return non-zero on FAIL or WARN.")
    ap.add_argument("--self-test", action="store_true", help="Run built-in parser unit self-test.")
    args = ap.parse_args()

    if args.self_test:
        return self_test()
    if not args.objects:
        ap.error("Provide at least one .o file/directory or --self-test")

    obj_paths = expand_object_targets(args.objects)
    results = []
    any_fail = False
    any_warn = False
    for obj in obj_paths:
        res = audit_obj(obj, l1i_warn_kb=args.l1i_warn_kb, disasm=args.disasm)
        results.append(res)
        if res["status"] == "FAIL":
            any_fail = True
        elif res["status"] == "WARN":
            any_warn = True
        print(f"=== [{res['status']}] {res['object']} ({res['file_size_kb']} KB) ===")
        print(f"  .text={res['text_size_kb']} KB (Al={res['text_align']}) | .rodata={res['rodata_bytes']} B | FUNCs={res['func_count']} | relocs={res['relocs']}")
        for f in res["fails"]:
            print(f"  [FAIL] {f}")
        for w in res["warns"]:
            print(f"  [WARN] {w}")
        if res["disasm_note"]:
            print(f"  [NOTE] {res['disasm_note']}")
        for s in res["top_symbols"][:8]:
            print(
                f"    sym {s['size_kb']:6.2f} KB  2K_span={s['span_2k']:6d}B (icp>={s['min_icp_pages']:2d})  "
                f"{s['bind']:6s}  0x{s['addr']:06x}  {s['name']}"
            )

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[WROTE] {args.json_out}")
    if args.strict_warn and (any_fail or any_warn):
        return 1
    return 1 if (args.strict and any_fail) else 0


if __name__ == "__main__":
    sys.exit(main())
