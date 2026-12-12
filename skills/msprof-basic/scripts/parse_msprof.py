#!/usr/bin/env python3
"""
Ascend 910B4 `msprof` op_summary_*.csv Parser & Symmetric ABBA A/B Reporter.

Combines up to 4 standard captures side-by-side:
  --off   (--ai-core=off)                       -> primary Task Duration(us) ground truth
  --pipe  (--aic-metrics=PipeUtilization)       -> AIV & AIC cycles, pipe ratios, separate AIC/AIV ICache miss
  --cflt  (--aic-metrics=ResourceConflictRatio) -> bg_cflt, bk_cflt
  --shift (--shift-icache --aic-metrics=...)    -> cold-ICache shift delta

Key features:
  - Supports `--group-by-shape` for full `aclnn` OPP multi-shape benchmarks sharing one Op Name
  - Reports FIRST (cold ICache) duration alongside steady-state median (or --agg mean)
  - Auto-switches table columns when MIX_AIC_1_2 / AIC metrics are present (never drops aic_icache_miss_rate)
  - Supports automatic Fwd+Rev (ABBA) slicing (`rows[5:10] + rows[15:20]` when len >= 20)
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def find_summary_csv(path_str: str) -> Path:
    p = Path(path_str)
    if p.is_file():
        return p
    cands = sorted(glob.glob(str(p / "**" / "op_summary_*.csv"), recursive=True))
    if not cands:
        raise FileNotFoundError(f"No op_summary_*.csv found under {path_str}")
    return Path(cands[-1])


def _row_group_key(row: dict[str, str], group_by_shape: bool) -> str:
    name = row.get("Op Name") or row.get("OP Name") or ""
    if not group_by_shape:
        return name
    shapes = (row.get("Input Shapes") or "").strip().strip('"')
    dtypes = (row.get("Input Data Types") or "").strip().strip('"')
    if shapes or dtypes:
        tag = f"{shapes} {dtypes}".strip()
        return f"{name} [{tag}]"
    return name


def load_csv(path_str: str, prefix: str = "", group_by_shape: bool = False) -> dict[str, list[dict[str, str]]]:
    csv_path = find_summary_csv(path_str)
    by_op: dict[str, list[dict[str, str]]] = defaultdict(list)
    with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            name = row.get("Op Name") or row.get("OP Name") or ""
            if prefix and not name.startswith(prefix):
                continue
            key = _row_group_key(row, group_by_shape)
            by_op[key].append(row)
    return dict(by_op)


def select_timed(rows: list[dict[str, str]], warmup: int, abba: bool) -> list[dict[str, str]]:
    n = len(rows)
    if abba and n >= 20:
        return rows[5:10] + rows[15:20]
    if n > warmup:
        return rows[warmup:]
    return rows


def _extract_vals(rows: list[dict[str, str]], candidates: list[str]) -> list[float]:
    vals: list[float] = []
    for r in rows:
        for col in candidates:
            v = r.get(col)
            if v not in (None, "", "N/A", "nan", "NaN"):
                try:
                    vals.append(float(v))
                    break
                except ValueError:
                    pass
    return vals


def col_agg(rows: list[dict[str, str]], candidates: list[str], agg: str = "median") -> float | None:
    vals = _extract_vals(rows, candidates)
    if not vals:
        return None
    if agg == "mean":
        return statistics.mean(vals)
    return statistics.median(vals)


def first_val(rows: list[dict[str, str]], candidates: list[str]) -> float | None:
    if not rows:
        return None
    vals = _extract_vals([rows[0]], candidates)
    return vals[0] if vals else None


def fmt(v: float | None, spec: str = ".3f", suffix: str = "") -> str:
    return f"{v:{spec}}{suffix}" if v is not None else "-"


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse and compare msprof op_summary_*.csv metrics.")
    ap.add_argument("--off", default=None, help="msprof --ai-core=off dir or csv (primary Task Duration truth).")
    ap.add_argument("--pipe", default=None, help="msprof --aic-metrics=PipeUtilization dir or csv.")
    ap.add_argument("--cflt", default=None, help="msprof --aic-metrics=ResourceConflictRatio dir or csv.")
    ap.add_argument("--shift", default=None, help="msprof --shift-icache dir or csv.")
    ap.add_argument("--prefix", default="", help="Filter Op Name prefix (e.g. 'k_' or 'FusedPropStep').")
    ap.add_argument("--baseline", default=None, help="Op group key to compute delta/speedup against.")
    ap.add_argument("--warmup", type=int, default=None, help="Warmup iterations to drop (default: 5; disables auto-ABBA when explicitly set).")
    ap.add_argument("--no-abba", action="store_true", help="Disable automatic 20-row Fwd+Rev ABBA slicing.")
    ap.add_argument(
        "--group-by-shape",
        action="store_true",
        help="Group by (Op Name, Input Shapes, Input Data Types) for multi-shape aclnn OPP benchmarks.",
    )
    ap.add_argument(
        "--agg",
        choices=("median", "mean"),
        default="median",
        help="Steady-state aggregation mode (default: median, resilient to DVFS spikes).",
    )
    ap.add_argument("--json-out", default=None, help="Optional JSON output path.")
    args = ap.parse_args()

    if not any([args.off, args.pipe, args.cflt, args.shift]):
        ap.error("Provide at least one of --off, --pipe, --cflt, --shift.")

    d_off = load_csv(args.off, args.prefix, args.group_by_shape) if args.off else {}
    d_pipe = load_csv(args.pipe, args.prefix, args.group_by_shape) if args.pipe else {}
    d_cflt = load_csv(args.cflt, args.prefix, args.group_by_shape) if args.cflt else {}
    d_shift = load_csv(args.shift, args.prefix, args.group_by_shape) if args.shift else {}

    all_ops: list[str] = []
    for src in (d_off, d_pipe, d_cflt, d_shift):
        for k in src:
            if k not in all_ops:
                all_ops.append(k)
    if not args.group_by_shape:
        all_ops.sort()
    warmup = 5 if args.warmup is None else args.warmup
    abba = (not args.no_abba) and (not args.group_by_shape) and (args.warmup is None)

    records: list[dict[str, Any]] = []
    for op in all_ops:
        raw_off = d_off.get(op, [])
        raw_pipe = d_pipe.get(op, [])
        raw_cflt = d_cflt.get(op, [])
        raw_shift = d_shift.get(op, [])

        r_off = select_timed(raw_off, warmup, abba)
        r_pipe = select_timed(raw_pipe, warmup, abba)
        r_cflt = select_timed(raw_cflt, warmup, abba)
        r_shift = select_timed(raw_shift, warmup, abba)

        dur_off = col_agg(r_off, ["Task Duration(us)"], args.agg)
        dur_pipe = col_agg(r_pipe, ["Task Duration(us)"], args.agg)
        dur_primary = dur_off if dur_off is not None else dur_pipe
        dur_first = first_val(raw_off, ["Task Duration(us)"])
        if dur_first is None:
            dur_first = first_val(raw_pipe, ["Task Duration(us)"])
        dur_vals = _extract_vals(r_off if r_off else r_pipe, ["Task Duration(us)"])
        dur_min = min(dur_vals) if dur_vals else None
        dur_shift = col_agg(r_shift, ["Task Duration(us)"], args.agg)

        aiv_cyc = col_agg(r_pipe, ["aiv_total_cycles"], args.agg)
        aic_cyc = col_agg(r_pipe, ["aic_total_cycles"], args.agg)
        blk_dim = col_agg(r_pipe, ["Block Dim"], args.agg)
        task_types = {(r.get("Task Type") or "").upper() for r in r_pipe if r.get("Task Type")}
        is_mix_aic = any("MIX_AIC" in tt for tt in task_types)
        eff_freq_ghz = None
        if dur_pipe and dur_pipe > 0 and blk_dim and blk_dim > 0:
            if aic_cyc and aic_cyc > 0:
                eff_freq_ghz = round((aic_cyc / blk_dim) / (dur_pipe * 1000.0), 3)
            elif aiv_cyc and aiv_cyc > 0:
                aiv_cores = blk_dim * 2.0 if is_mix_aic else blk_dim
                eff_freq_ghz = round((aiv_cyc / aiv_cores) / (dur_pipe * 1000.0), 3)

        aiv_icm = col_agg(r_pipe, ["aiv_icache_miss_rate"], args.agg)
        aic_icm = col_agg(r_pipe, ["aic_icache_miss_rate"], args.agg)
        icm_compat = aiv_icm if aiv_icm is not None else aic_icm
        if aiv_icm is not None and aic_icm is not None:
            icm_compat = max(aiv_icm, aic_icm)

        rec = {
            "op": op,
            "agg": args.agg,
            "n_off": len(r_off),
            "n_pipe": len(r_pipe),
            "task_dur_first_us": dur_first,
            "task_dur_min_us": dur_min,
            "task_dur_off_us": dur_off,
            "task_dur_pipe_us": dur_pipe,
            "task_dur_primary_us": dur_primary,
            "task_dur_shift_us": dur_shift,
            "eff_freq_ghz": eff_freq_ghz,
            "aiv_cycles": aiv_cyc,
            "aic_cycles": aic_cyc,
            "aiv_vec_ratio": col_agg(r_pipe, ["aiv_vec_ratio"], args.agg),
            "aiv_mte2_ratio": col_agg(r_pipe, ["aiv_mte2_ratio"], args.agg),
            "aiv_mte3_ratio": col_agg(r_pipe, ["aiv_mte3_ratio"], args.agg),
            "aiv_scalar_ratio": col_agg(r_pipe, ["aiv_scalar_ratio"], args.agg),
            "aic_mac_ratio": col_agg(r_pipe, ["aic_mac_ratio"], args.agg),
            "aic_mte1_ratio": col_agg(r_pipe, ["aic_mte1_ratio"], args.agg),
            "aic_mte2_ratio": col_agg(r_pipe, ["aic_mte2_ratio"], args.agg),
            "aic_fixp_ratio": col_agg(r_pipe, ["aic_fixpipe_ratio"], args.agg),
            "aic_scalar_ratio": col_agg(r_pipe, ["aic_scalar_ratio"], args.agg),
            "aiv_icache_miss": aiv_icm,
            "aic_icache_miss": aic_icm,
            "first_aiv_icache_miss": first_val(raw_pipe, ["aiv_icache_miss_rate"]),
            "first_aic_icache_miss": first_val(raw_pipe, ["aic_icache_miss_rate"]),
            "icache_miss": icm_compat,
            "bg_cflt": col_agg(r_cflt, ["aiv_vec_bankgroup_cflt_ratio"], args.agg),
            "bk_cflt": col_agg(r_cflt, ["aiv_vec_bank_cflt_ratio"], args.agg),
        }
        records.append(rec)

    base_dur = None
    if args.baseline:
        for r in records:
            if r["op"] == args.baseline:
                base_dur = r["task_dur_primary_us"]
                break

    has_aic = any(r["aic_cycles"] is not None and r["aic_cycles"] > 0 for r in records)
    max_op_len = max((len(r["op"]) for r in records), default=24)
    name_w = min(72, max(34, max_op_len)) if args.group_by_shape else min(48, max(24, max_op_len))

    if has_aic:
        hdr = (
            f"| {'Op / Case':{name_w}s} | {'1st µs':>7s} | {'Med µs':>8s} | {'Delta':>14s} | "
            f"{'AIC cyc':>9s} | {'MAC':>5s} | {'FIXP':>5s} | {'AIC_IC':>6s} | "
            f"{'AIV cyc':>9s} | {'Vec':>5s} | {'AIV_IC':>6s} | {'GHz':>5s} |"
        )
        sep = (
            "|" + "-" * (name_w + 2) + "|---------|----------|----------------|-----------|"
            "-------|-------|--------|-----------|-------|--------|-------|"
        )
        print(hdr)
        print(sep)
        for r in records:
            delta_s = "-"
            if base_dur is not None and r["task_dur_primary_us"] is not None:
                diff = r["task_dur_primary_us"] - base_dur
                sp = base_dur / max(r["task_dur_primary_us"], 1e-9)
                delta_s = f"{diff:+.3f} ({sp:.2f}x)"
            print(
                f"| {r['op'][:name_w]:{name_w}s} | {fmt(r['task_dur_first_us'], '.2f'):>7s} | "
                f"{fmt(r['task_dur_primary_us']):>8s} | {delta_s:>14s} | "
                f"{fmt(r['aic_cycles'], '.0f'):>9s} | {fmt(r['aic_mac_ratio'], '.2f'):>5s} | "
                f"{fmt(r['aic_fixp_ratio'], '.2f'):>5s} | {fmt(r['aic_icache_miss'], '.4f'):>6s} | "
                f"{fmt(r['aiv_cycles'], '.0f'):>9s} | {fmt(r['aiv_vec_ratio'], '.2f'):>5s} | "
                f"{fmt(r['aiv_icache_miss'], '.4f'):>6s} | {fmt(r['eff_freq_ghz'], '.2f'):>5s} |"
            )
    else:
        hdr = (
            f"| {'Op / Case':{name_w}s} | {'1st µs':>7s} | {'OFF µs':>8s} | {'Delta':>14s} | "
            f"{'Shift µs':>8s} | {'AIV cyc':>9s} | {'Vec':>5s} | {'MTE2':>5s} | "
            f"{'Scal':>5s} | {'BG_cf':>5s} | {'IC_ms':>6s} |"
        )
        sep = (
            "|" + "-" * (name_w + 2) + "|---------|----------|----------------|----------|"
            "-----------|-------|-------|-------|-------|--------|"
        )
        print(hdr)
        print(sep)
        for r in records:
            delta_s = "-"
            if base_dur is not None and r["task_dur_primary_us"] is not None:
                diff = r["task_dur_primary_us"] - base_dur
                sp = base_dur / max(r["task_dur_primary_us"], 1e-9)
                delta_s = f"{diff:+.3f} ({sp:.2f}x)"
            print(
                f"| {r['op'][:name_w]:{name_w}s} | {fmt(r['task_dur_first_us'], '.2f'):>7s} | "
                f"{fmt(r['task_dur_primary_us']):>8s} | {delta_s:>14s} | "
                f"{fmt(r['task_dur_shift_us']):>8s} | {fmt(r['aiv_cycles'], '.0f'):>9s} | "
                f"{fmt(r['aiv_vec_ratio'], '.2f'):>5s} | {fmt(r['aiv_mte2_ratio'], '.2f'):>5s} | "
                f"{fmt(r['aiv_scalar_ratio'], '.2f'):>5s} | {fmt(r['bg_cflt'], '.3f'):>5s} | "
                f"{fmt(r['icache_miss'], '.4f'):>6s} |"
            )

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(records, indent=2), encoding="utf-8")
        print(f"\n[WROTE] {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
