#!/usr/bin/env python3
"""
Ascend 910B4 Per-Core `get_sys_cnt()` Dump Parser & Multi-Core Bar Chart Generator.

Reads raw `(cid, t0, t1)` or `(cid, t0, t1, dur)` CSV files OR raw little-endian binary
`uint64_t[N_cores * 3]` dumps (`t0, t1, dur` per core), converts ticks to microseconds
(default `50 MHz` -> `0.02 us/tick`), filters inactive all-zero slots, and reports:
  - Span            = max_c(end_us)
  - MeanCoreDur     = mean_c(dur_us)
  - TailGap         = Span - MeanCoreDur
  - LaunchStagger   = max_c(start_us)
  - EndSpread       = max_c(end_us) - min_c(end_us)
  - Top-5 slowest straggler cores & optional standalone HTML SVG bar chart (`--html`)
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import statistics
import struct
import sys
from pathlib import Path
from typing import Any


def load_binary(path: Path, stride_u64: int = 3) -> list[tuple[int, list[int]]]:
    if stride_u64 < 3:
        raise ValueError(f"--stride must be >= 3 uint64 slots (got {stride_u64}).")
    rec_bytes = stride_u64 * 8
    raw = path.read_bytes()
    if len(raw) % rec_bytes != 0:
        raise ValueError(
            f"Binary dump size {len(raw)} B is not a multiple of {rec_bytes} B ({stride_u64}x uint64 per core)."
        )
    n_cores = len(raw) // rec_bytes
    vals = struct.unpack(f"<{n_cores * stride_u64}Q", raw)
    rows: list[tuple[int, list[int]]] = []
    for cid in range(n_cores):
        base = cid * stride_u64
        t0, t1 = vals[base], vals[base + 1]
        if t0 == 0 and t1 == 0:
            continue
        rows.append((cid, [t0, t1]))
    return rows


def load_csv(path: Path) -> tuple[list[tuple[int, list[int]]], list[str]]:
    rows: list[tuple[int, list[int]]] = []
    header: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        for line_no, parts in enumerate(csv.reader(f)):
            parts = [p.strip() for p in parts if p.strip() != ""]
            if len(parts) < 3:
                continue
            try:
                cid = int(parts[0])
                nums = [int(p) for p in parts[1:]]
            except ValueError:
                if line_no == 0:
                    header = [p.lower() for p in parts]
                    continue  # header row
                raise
            # Distinguish legacy (cid, t0, t1, dur) vs multi-stage monotonic ticks (cid, t0, t1, t2, ...)
            has_dur_col = len(header) >= 4 and ("dur" in header[3] or "delta" in header[3])
            if len(nums) == 3 and (has_dur_col or nums[2] == nums[1] - nums[0]):
                ticks = [nums[0], nums[1]]
            elif len(nums) >= 3 and all(nums[i] >= nums[i - 1] for i in range(1, len(nums))):
                ticks = nums
            else:
                ticks = [nums[0], nums[1]]
            if ticks[0] == 0 and ticks[-1] == 0:
                continue
            rows.append((cid, ticks))
    stage_names: list[str] = []
    if rows and len(rows[0][1]) > 2:
        n_stages = len(rows[0][1]) - 1
        for i in range(n_stages):
            if header and i + 2 < len(header):
                stage_names.append(f"{header[i + 1]}->{header[i + 2]}")
            else:
                stage_names.append(f"Stage{i}")
    return rows, stage_names


def analyze(rows: list[tuple[int, list[int]]], freq_mhz: float, stage_names: list[str] | None = None) -> dict[str, Any]:
    if not rows:
        raise ValueError("No active core rows found (all slots zero or empty).")
    us_per_tick = 1.0 / freq_mhz
    min_s = min(ticks[0] for _c, ticks in rows)

    cores = []
    n_stages = min(len(ticks) - 1 for _c, ticks in rows)
    stage_buckets: list[list[float]] = [[] for _ in range(n_stages)] if n_stages > 1 else []

    for cid, ticks in sorted(rows, key=lambda x: x[0]):
        t0, t1 = ticks[0], ticks[-1]
        s_us = (t0 - min_s) * us_per_tick
        e_us = (t1 - min_s) * us_per_tick
        d_us = (t1 - t0) * us_per_tick
        rec: dict[str, Any] = {
            "cid": cid,
            "start_us": round(s_us, 4),
            "end_us": round(e_us, 4),
            "dur_us": round(d_us, 4),
        }
        if n_stages > 1:
            st_durs = [round((ticks[i + 1] - ticks[i]) * us_per_tick, 4) for i in range(n_stages)]
            rec["stages_us"] = st_durs
            for i, sd in enumerate(st_durs):
                stage_buckets[i].append(sd)
        cores.append(rec)

    span = max(c["end_us"] for c in cores)
    mean_dur = statistics.mean(c["dur_us"] for c in cores)
    stagger = max(c["start_us"] for c in cores)
    end_spread = span - min(c["end_us"] for c in cores)
    stragglers = sorted(cores, key=lambda c: (-c["end_us"], -c["dur_us"]))[:5]

    stages_summary: list[dict[str, Any]] = []
    if stage_buckets:
        labels = stage_names if (stage_names and len(stage_names) == n_stages) else [f"Stage{i}" for i in range(n_stages)]
        for lbl, vals in zip(labels, stage_buckets):
            stages_summary.append(
                {
                    "name": lbl,
                    "mean_us": round(statistics.mean(vals), 4),
                    "median_us": round(statistics.median(vals), 4),
                    "max_us": round(max(vals), 4),
                    "min_us": round(min(vals), 4),
                }
            )

    return {
        "active_cores": len(cores),
        "freq_mhz": freq_mhz,
        "us_per_tick": us_per_tick,
        "span_us": round(span, 4),
        "mean_core_dur_us": round(mean_dur, 4),
        "tail_gap_us": round(span - mean_dur, 4),
        "launch_stagger_us": round(stagger, 4),
        "end_spread_us": round(end_spread, 4),
        "stragglers_top5": stragglers,
        "stages": stages_summary,
        "cores": cores,
    }


def render_html(rep: dict[str, Any], title: str) -> str:
    cores = rep["cores"]
    span = max(rep["span_us"], 1e-6)
    strag_cids = {c["cid"] for c in rep["stragglers_top5"][:3]}
    row_h = 20
    top_h = 30
    label_w = 85
    plot_w = 960
    svg_w = label_w + plot_w + 90
    svg_h = top_h + len(cores) * row_h + 16
    scale = plot_w / span

    parts = [f'<rect x="0" y="0" width="{svg_w}" height="{svg_h}" fill="#020617"/>']
    for k in range(11):
        t = span * k / 10.0
        x = label_w + t * scale
        parts.append(f'<line x1="{x:.1f}" y1="{top_h}" x2="{x:.1f}" y2="{svg_h}" stroke="#1e293b"/>')
        parts.append(f'<text x="{x+2:.1f}" y="19" fill="#94a3b8" font-size="11">{t:.2f}µs</text>')

    for idx, c in enumerate(cores):
        y = top_h + idx * row_h
        bx = label_w + c["start_us"] * scale
        bw = max(1.5, c["dur_us"] * scale)
        col = "#ef4444" if c["cid"] in strag_cids else "#38bdf8"
        parts.append(f'<text x="8" y="{y+14}" fill="#cbd5e1" font-size="11">cid {c["cid"]:2d}</text>')
        parts.append(
            f'<rect x="{bx:.2f}" y="{y+3}" width="{bw:.2f}" height="{row_h-6}" rx="2" fill="{col}">'
            f'<title>cid={c["cid"]} start={c["start_us"]:.3f}µs end={c["end_us"]:.3f}µs dur={c["dur_us"]:.3f}µs</title></rect>'
        )
        parts.append(f'<text x="{bx+bw+4:.1f}" y="{y+14}" fill="#94a3b8" font-size="10">{c["dur_us"]:.2f}µs</text>')

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/>
<title>{html.escape(title)} — Per-Core get_sys_cnt() Timeline</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, monospace; background:#0f172a; color:#e2e8f0; padding:16px; }}
  .kpi {{ display:flex; gap:18px; margin:10px 0 14px 0; background:#1e293b; padding:10px 14px; border-radius:6px; font-size:13px; flex-wrap:wrap; }}
  .kpi b {{ color:#38bdf8; }}
  svg {{ border:1px solid #334155; border-radius:6px; }}
</style></head><body>
<h2>{html.escape(title)} — Real-Silicon Per-Core <code>get_sys_cnt()</code> ({rep['active_cores']} cores @ {rep['freq_mhz']} MHz)</h2>
<div class="kpi">
  <span>Span: <b>{rep['span_us']:.3f} µs</b></span>
  <span>MeanCoreDur: <b>{rep['mean_core_dur_us']:.3f} µs</b></span>
  <span>TailGap (Span-Mean): <b>{rep['tail_gap_us']:.3f} µs</b></span>
  <span>LaunchStagger: <b>{rep['launch_stagger_us']:.3f} µs</b></span>
  <span>EndSpread: <b>{rep['end_spread_us']:.3f} µs</b></span>
  <span style="color:#f87171;">Red = Top-3 Stragglers</span>
</div>
<svg width="{svg_w}" height="{svg_h}">{"".join(parts)}</svg>
</body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse Ascend get_sys_cnt() per-core timestamp dumps.")
    ap.add_argument("input_file", help="CSV (`cid,t0,t1[,t2...]`) or binary (`--binary`) dump.")
    ap.add_argument("--binary", action="store_true", help="Read raw little-endian uint64_t[N*stride] dump.")
    ap.add_argument(
        "--stride",
        type=int,
        default=3,
        help="uint64 slots per core in --binary mode (default: 3 = 24B legacy; use 8 = 64B cacheline-aligned).",
    )
    ap.add_argument("--freq-mhz", type=float, default=50.0, help="System counter frequency in MHz (910B4 = 50.0).")
    ap.add_argument("--html", default=None, help="Optional output HTML SVG multi-core bar chart.")
    ap.add_argument("--json-out", default=None, help="Optional JSON report path.")
    ap.add_argument("--title", default=None, help="Chart title.")
    args = ap.parse_args()

    p = Path(args.input_file)
    if args.binary:
        rows = load_binary(p, stride_u64=args.stride)
        stage_names: list[str] = []
    else:
        rows, stage_names = load_csv(p)
    rep = analyze(rows, freq_mhz=args.freq_mhz, stage_names=stage_names)

    print(f"=== get_sys_cnt() Per-Core Summary ({rep['active_cores']} active cores @ {rep['freq_mhz']} MHz) ===")
    print(f"  Span          : {rep['span_us']:.3f} µs")
    print(f"  MeanCoreDur   : {rep['mean_core_dur_us']:.3f} µs")
    print(f"  TailGap       : {rep['tail_gap_us']:.3f} µs  (Span - MeanCoreDur)")
    print(f"  LaunchStagger : {rep['launch_stagger_us']:.3f} µs")
    print(f"  EndSpread     : {rep['end_spread_us']:.3f} µs")
    if rep.get("stages"):
        print("  Stage Breakdown:")
        for st in rep["stages"]:
            print(
                f"    {st['name']:14s}  mean={st['mean_us']:7.3f} µs  med={st['median_us']:7.3f} µs  "
                f"max={st['max_us']:7.3f} µs  min={st['min_us']:7.3f} µs"
            )
    print("  Top-5 Stragglers:")
    for c in rep["stragglers_top5"]:
        print(f"    cid={c['cid']:2d}  start={c['start_us']:6.3f} µs  end={c['end_us']:6.3f} µs  dur={c['dur_us']:6.3f} µs")

    if args.html:
        Path(args.html).write_text(render_html(rep, title=args.title or p.stem), encoding="utf-8")
        print(f"[HTML] {args.html}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(rep, indent=2), encoding="utf-8")
        print(f"[JSON] {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
