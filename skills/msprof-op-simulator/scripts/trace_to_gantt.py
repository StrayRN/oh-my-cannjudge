#!/usr/bin/env python3
"""
Ascend 910B4 0.6 ns Camodel Trace Microscope & Interactive HTML SVG Gantt Generator.

Converts one or more `msprof op simulator --soc-version=Ascend910B4` trace.json files
(or simulator output directories containing `OPPROF_*/simulator/trace.json`) into:
  1. `<stem>_report.json`   — Strict wall-clock union vs FIFO-sum microscope diagnostics
  2. `<stem>.html`          — Self-contained zoomable interactive HTML SVG Gantt chart
  3. `<stem>_perfetto.json` — Optional Perfetto/chrome://tracing JSON (--perfetto)
  4. `index.html`           — Master comparison dashboard across all processed traces

Key anti-distortion safeguards baked in:
  - Always distinguishes wall-clock interval union (`union_us`) from raw FIFO sums (`fifo_sum_us`).
  - Computes true wall-clock overlap stretch for `FIXP x MTE2` and `MTE3 x MTE2`.
  - Flags GM stack spill storms (`X30`/`SP` `ST_XD_XN_IMM` > 50) with a real-910B4 penalty warning.
  - Compares multi-SIM_CID spans on `index.html` to expose straggler cores.
"""

from __future__ import annotations

import argparse
import glob
import html
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

NS_PER_CYC = 0.6060606  # 1.65 GHz Ascend 910B4 core clock

CANONICAL_TRACKS = [
    ("core0.cubecore0", "SCALAR",    1,  "AIC_SCALAR",       "#64748b"),
    ("core0.cubecore0", "FLOWCTRL",  2,  "AIC_FLOWCTRL",     "#f59e0b"),
    ("core0.cubecore0", "MTE2",      3,  "AIC_MTE2",         "#3b82f6"),
    ("core0.cubecore0", "MTE1",      4,  "AIC_MTE1",         "#06b6d4"),
    ("core0.cubecore0", "CUBE",      5,  "AIC_CUBE",         "#ef4444"),
    ("core0.cubecore0", "FIXP",      6,  "AIC_FIXP",         "#a855f7"),
    ("core0.cubecore0", "CACHEMISS", 7,  "AIC_ICACHE_MISS",  "#ec4899"),
    ("core0.veccore0",  "SCALAR",    11, "AIV0_SCALAR",      "#64748b"),
    ("core0.veccore0",  "FLOWCTRL",  12, "AIV0_FLOWCTRL",    "#f59e0b"),
    ("core0.veccore0",  "MTE2",      13, "AIV0_MTE2",        "#3b82f6"),
    ("core0.veccore0",  "VECTOR",    14, "AIV0_VECTOR",      "#10b981"),
    ("core0.veccore0",  "MTE3",      15, "AIV0_MTE3",        "#8b5cf6"),
    ("core0.veccore0",  "CACHEMISS", 16, "AIV0_ICACHE_MISS", "#ec4899"),
    ("core0.veccore1",  "SCALAR",    21, "AIV1_SCALAR",      "#64748b"),
    ("core0.veccore1",  "FLOWCTRL",  22, "AIV1_FLOWCTRL",    "#f59e0b"),
    ("core0.veccore1",  "MTE2",      23, "AIV1_MTE2",        "#3b82f6"),
    ("core0.veccore1",  "VECTOR",    24, "AIV1_VECTOR",      "#10b981"),
    ("core0.veccore1",  "MTE3",      25, "AIV1_MTE3",        "#8b5cf6"),
    ("core0.veccore1",  "CACHEMISS", 26, "AIV1_ICACHE_MISS", "#ec4899"),
]

USEFUL_PIPES = {"MTE2", "MTE1", "CUBE", "FIXP", "VECTOR", "MTE3"}
FALLBACK_COLORS = {
    "SCALAR": "#64748b",
    "FLOWCTRL": "#f59e0b",
    "MTE2": "#3b82f6",
    "MTE1": "#06b6d4",
    "CUBE": "#ef4444",
    "FIXP": "#a855f7",
    "VECTOR": "#10b981",
    "MTE3": "#8b5cf6",
    "CACHEMISS": "#ec4899",
}


def resolve_trace_path(item: str) -> Path:
    p = Path(item)
    if p.is_file():
        return p
    if p.is_dir():
        direct = p / "trace.json"
        if direct.is_file():
            return direct
        cands = sorted(glob.glob(str(p / "**" / "trace.json"), recursive=True))
        if cands:
            return Path(cands[-1])
    raise FileNotFoundError(f"Could not find trace.json under: {item}")


def union_dur(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    iv = sorted(intervals)
    tot = 0.0
    cs, ce = iv[0]
    for s, e in iv[1:]:
        if s <= ce:
            if e > ce:
                ce = e
        else:
            tot += ce - cs
            cs, ce = s, e
    return tot + (ce - cs)


def intervals_overlap_any(s: float, e: float, sorted_iv: list[tuple[float, float]]) -> bool:
    # Linear scan with early exit (lists are small per core; binary search for speed)
    lo, hi = 0, len(sorted_iv)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_iv[mid][1] <= s:
            lo = mid + 1
        else:
            hi = mid
    return lo < len(sorted_iv) and sorted_iv[lo][0] < e


def merge_scalar_events(
    events: list[tuple[float, float, float, str, str, str]], gap_tol: float = 0.015
) -> list[dict[str, Any]]:
    if not events:
        return []
    evs = sorted(events, key=lambda x: (x[0], x[1]))
    merged: list[dict[str, Any]] = []
    cur_s, cur_e, _, name0, b0, det0 = evs[0]
    names = [name0]
    cnt = 1
    first_det = det0
    for s, e, _, name, _b, det in evs[1:]:
        if s <= cur_e + gap_tol:
            if e > cur_e:
                cur_e = e
            cnt += 1
            if len(names) < 4 and name not in names:
                names.append(name)
        else:
            label = f"{','.join(names)}... (x{cnt})" if cnt > 1 else names[0]
            merged.append(
                {"s": cur_s, "e": cur_e, "dur": cur_e - cur_s, "name": label, "count": cnt, "bytes": b0 if cnt == 1 else "", "detail": first_det}
            )
            cur_s, cur_e = s, e
            names = [name]
            cnt = 1
            b0, first_det = _b, det
    label = f"{','.join(names)}... (x{cnt})" if cnt > 1 else names[0]
    merged.append(
        {"s": cur_s, "e": cur_e, "dur": cur_e - cur_s, "name": label, "count": cnt, "bytes": b0 if cnt == 1 else "", "detail": first_det}
    )
    return merged


def classify_scalar_mem(name: str, detail: str) -> str | None:
    """Classify scalar load/store into GM_STACK (X30/SP), SYS_WS, UB_SCALAR, or OTHER."""
    is_st = name.startswith(("ST_", "STP_", "ST.")) or name in ("ST", "STP")
    is_ld = name.startswith(("LD_", "LDP_", "LD.")) or name in ("LD", "LDP")
    if not (is_st or is_ld):
        return None
    kind = "ST" if is_st else "LD"
    # Check for stack pointer X30 / SP or high GM stack addr (~0x1c0000..0x1fffff)
    if re.search(r"\b(?:X30|SP)\b", detail) or "0x1c" in detail.lower():
        if "0x1c0000" in detail.lower() and kind == "ST":
            return "SYS_WS_ST"
        return f"GM_STACK_{kind}"
    # Check for UB low address (< 0x40000)
    m = re.search(r"XN:X\d+=0x([0-9a-fA-F]+)", detail)
    if m:
        addr = int(m.group(1), 16)
        if addr < 0x40000:
            return f"UB_SCALAR_{kind}"
    return f"OTHER_MEM_{kind}"


def analyze_trace(trace_path: Path, title: str, scalar_gap_tol: float = 0.015) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw = json.loads(trace_path.read_text(encoding="utf-8", errors="replace"))
    raw_evs = raw.get("traceEvents", raw) if isinstance(raw, dict) else raw
    x_evs = [e for e in raw_evs if isinstance(e, dict) and e.get("ph") == "X" and float(e.get("dur", 0.0)) > 0.0]
    if not x_evs:
        raise ValueError(f"No valid ph='X' events found in {trace_path}")

    t0 = min(float(e["ts"]) for e in x_evs)
    t_max = max(float(e["ts"]) + float(e["dur"]) for e in x_evs)
    total_us = t_max - t0

    by_core: dict[str, list[tuple[float, float, float, str, str, str, str]]] = defaultdict(list)
    by_track: dict[tuple[str, str], list[tuple[float, float, float, str, str, str]]] = defaultdict(list)

    for e in x_evs:
        pid = str(e.get("pid", "core0"))
        tid = str(e.get("tid", "UNKNOWN"))
        s = float(e["ts"]) - t0
        d = float(e["dur"])
        end = s + d
        name = str(e.get("name", ""))
        args = e.get("args") or {}
        pbytes = str(args.get("process_bytes", "")) if isinstance(args, dict) else ""
        detail = str(args.get("detail", "")) if isinstance(args, dict) else ""
        by_core[pid].append((s, end, d, tid, name, pbytes, detail))
        by_track[(pid, tid)].append((s, end, d, name, pbytes, detail))

    cores_report: dict[str, Any] = {}
    warnings: list[str] = []

    for pid, evs in sorted(by_core.items()):
        evs.sort(key=lambda x: (x[0], x[1]))
        c_start = evs[0][0]
        c_end = max(x[1] for x in evs)
        c_span = max(c_end - c_start, 1e-9)

        pipe_ivs: dict[str, list[tuple[float, float]]] = defaultdict(list)
        pipe_fifo: dict[str, float] = defaultdict(float)
        pipe_cnt: dict[str, int] = defaultdict(int)
        op_stats: dict[str, dict[str, Any]] = {}
        mem_stats: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "fifo_us": 0.0, "ivs": []})

        mte2_ivs: list[tuple[float, float]] = []
        fixp_evs: list[tuple[float, float, float, str]] = []
        mte3_evs: list[tuple[float, float, float, str]] = []

        for s, e, d, tid, name, pbytes, detail in evs:
            pipe_ivs[tid].append((s, e))
            pipe_fifo[tid] += d
            pipe_cnt[tid] += 1

            key = f"{tid}:{name}"
            st = op_stats.get(key)
            if st is None:
                st = {"count": 0, "fifo_us": 0.0, "max_us": 0.0, "ivs": []}
                op_stats[key] = st
            st["count"] += 1
            st["fifo_us"] += d
            if d > st["max_us"]:
                st["max_us"] = d
            st["ivs"].append((s, e))

            if tid == "MTE2":
                mte2_ivs.append((s, e))
            elif tid == "FIXP":
                fixp_evs.append((s, e, d, pbytes))
            elif tid == "MTE3":
                mte3_evs.append((s, e, d, pbytes))
            elif tid == "SCALAR":
                mk = classify_scalar_mem(name, detail)
                if mk:
                    ms = mem_stats[mk]
                    ms["count"] += 1
                    ms["fifo_us"] += d
                    ms["ivs"].append((s, e))

        # Useful pipe union
        useful_ivs = [iv for t in USEFUL_PIPES for iv in pipe_ivs.get(t, [])]
        useful_u = union_dur(useful_ivs)
        bubble_u = max(0.0, c_span - useful_u)

        # Prologue before 1st MTE2
        first_mte2 = min((x[0] for x in mte2_ivs), default=None)
        prologue_us = (first_mte2 - c_start) if first_mte2 is not None else 0.0
        prologue_ops: dict[str, dict[str, Any]] = defaultdict(lambda: {"count": 0, "fifo_us": 0.0})
        if first_mte2 is not None:
            for s, _e, d, tid, name, _pb, _det in evs:
                if s < first_mte2:
                    k = f"{tid}:{name}"
                    prologue_ops[k]["count"] += 1
                    prologue_ops[k]["fifo_us"] += d

        # FIXP x MTE2 and MTE3 x MTE2 overlap analysis (wall-clock union AND avg solo vs overlap)
        mte2_sorted = sorted(mte2_ivs)

        def overlap_audit(target_evs: list[tuple[float, float, float, str]]) -> dict[str, Any]:
            if not target_evs:
                return {"count": 0}
            solo_ivs, ov_ivs = [], []
            solo_durs, ov_durs = [], []
            for s, e, d, _pb in target_evs:
                if intervals_overlap_any(s, e, mte2_sorted):
                    ov_ivs.append((s, e))
                    ov_durs.append(d)
                else:
                    solo_ivs.append((s, e))
                    solo_durs.append(d)
            solo_avg = sum(solo_durs) / len(solo_durs) if solo_durs else 0.0
            ov_avg = sum(ov_durs) / len(ov_durs) if ov_durs else 0.0
            ov_wall = union_dur(ov_ivs)
            # Conservative wall-clock stretch estimate (capped by ov_wall)
            est_wall_stretch = 0.0
            if solo_durs and ov_durs and ov_avg > solo_avg:
                ratio = (ov_avg - solo_avg) / ov_avg
                est_wall_stretch = ov_wall * ratio
            return {
                "count": len(target_evs),
                "solo_count": len(solo_durs),
                "solo_avg_us": round(solo_avg, 4),
                "overlap_count": len(ov_durs),
                "overlap_avg_us": round(ov_avg, 4),
                "overlap_wall_union_us": round(ov_wall, 4),
                "stretch_factor": round(ov_avg / solo_avg, 2) if (solo_avg > 1e-6 and ov_durs) else 1.0,
                "est_wall_stretch_us": round(est_wall_stretch, 4),
            }

        fixp_ov = overlap_audit(fixp_evs)
        mte3_ov = overlap_audit(mte3_evs)

        # Summarize memory / spill stats + real-910B4 warnings
        mem_summary: dict[str, Any] = {}
        for mk, ms in sorted(mem_stats.items()):
            wall_u = union_dur(ms["ivs"])
            mem_summary[mk] = {
                "count": ms["count"],
                "wall_union_us": round(wall_u, 4),
                "fifo_sum_us": round(ms["fifo_us"], 4),
            }
        gm_st = mem_summary.get("GM_STACK_ST", {"count": 0, "fifo_sum_us": 0.0})
        if gm_st["count"] > 50:
            est_si_us = round(gm_st["count"] * 45 * NS_PER_CYC / 1000.0, 2)
            warnings.append(
                f"{pid}: {gm_st['count']}x GM_STACK_ST (camodel wall={gm_st.get('wall_union_us',0):.2f}us / "
                f"fifo={gm_st['fifo_sum_us']:.2f}us) — real 910B4 silicon pays ~40-50 cyc/spill (~+{est_si_us}us risk!)"
            )
        if mem_summary.get("SYS_WS_ST", {"count": 0})["count"] > 0:
            warnings.append(f"{pid}: SetSysWorkspaceForce ST [0x1c0000] detected (+0.17..0.30us prologue tax).")

        # Top stalls / heavy ops (sorted by wall_union_us so FIFO never misleads!)
        top_ops = []
        for k, st in op_stats.items():
            wu = union_dur(st["ivs"])
            top_ops.append(
                {
                    "op": k,
                    "count": st["count"],
                    "wall_union_us": round(wu, 4),
                    "fifo_sum_us": round(st["fifo_us"], 4),
                    "max_us": round(st["max_us"], 4),
                }
            )
        top_ops.sort(key=lambda x: (-x["wall_union_us"], -x["fifo_sum_us"]))

        pipe_union_out = {t: round(union_dur(ivs), 4) for t, ivs in sorted(pipe_ivs.items())}
        pipe_fifo_out = {t: round(pipe_fifo[t], 4) for t in sorted(pipe_ivs.keys())}
        pipe_util_out = {t: round(100.0 * pipe_union_out[t] / c_span, 2) for t in sorted(pipe_ivs.keys())}

        cores_report[pid] = {
            "start_us": round(c_start, 4),
            "end_us": round(c_end, 4),
            "span_us": round(c_span, 4),
            "span_cycles_est": round(c_span * 1000.0 / NS_PER_CYC, 1),
            "first_mte2_us": round(first_mte2, 4) if first_mte2 is not None else None,
            "prologue_before_mte2_us": round(prologue_us, 4),
            "useful_pipe_union_us": round(useful_u, 4),
            "useful_util_pct": round(100.0 * useful_u / c_span, 2),
            "bubble_us": round(bubble_u, 4),
            "pipe_union_us": pipe_union_out,
            "pipe_fifo_sum_us": pipe_fifo_out,
            "pipe_util_pct": pipe_util_out,
            "pipe_event_count": dict(sorted(pipe_cnt.items())),
            "scalar_mem_audit": mem_summary,
            "fixp_x_mte2": fixp_ov,
            "mte3_x_mte2": mte3_ov,
            "prologue_top_ops": sorted(
                [{"op": k, "count": v["count"], "fifo_us": round(v["fifo_us"], 4)} for k, v in prologue_ops.items()],
                key=lambda x: -x["fifo_us"],
            )[:12],
            "top_ops_by_wall_union": top_ops[:15],
        }

    # Build ordered track list for HTML SVG rendering
    seen_tracks: set[tuple[str, str]] = set()
    ordered_meta: list[tuple[str, str, int, str, str]] = []
    for pid, tid, sort_idx, label, color in CANONICAL_TRACKS:
        if (pid, tid) in by_track:
            ordered_meta.append((pid, tid, sort_idx, label, color))
            seen_tracks.add((pid, tid))
    extra_idx = 100
    for (pid, tid) in sorted(by_track.keys()):
        if (pid, tid) not in seen_tracks:
            short_pid = pid.replace("core0.cubecore", "AIC").replace("core0.veccore", "AIV")
            ordered_meta.append((pid, tid, extra_idx, f"{short_pid}_{tid}", FALLBACK_COLORS.get(tid, "#94a3b8")))
            extra_idx += 1

    tracks_js: list[dict[str, Any]] = []
    for pid, tid, _sidx, label, color in ordered_meta:
        tevs = by_track[(pid, tid)]
        u_us = union_dur([(x[0], x[1]) for x in tevs])
        c_span = max(cores_report[pid]["span_us"], 1e-9)
        if tid == "SCALAR":
            bars = merge_scalar_events(tevs, gap_tol=scalar_gap_tol)
        else:
            bars = [
                {"s": s, "e": e, "dur": d, "name": name, "count": 1, "bytes": pb, "detail": det}
                for s, e, d, name, pb, det in sorted(tevs, key=lambda x: (x[0], x[1]))
            ]
        tracks_js.append(
            {
                "label": label,
                "pid": pid,
                "tid": tid,
                "color": color,
                "union_us": round(u_us, 4),
                "util_pct": round(100.0 * u_us / c_span, 1),
                "bars": bars,
            }
        )

    report = {
        "title": title,
        "trace_path": str(trace_path),
        "total_us": round(total_us, 4),
        "total_cycles_est": round(total_us * 1000.0 / NS_PER_CYC, 1),
        "event_count": len(x_evs),
        "warnings": warnings,
        "cores": cores_report,
    }
    return report, tracks_js


def render_html(report: dict[str, Any], tracks_js: list[dict[str, Any]]) -> str:
    title_esc = html.escape(report["title"])
    warn_html = ""
    if report["warnings"]:
        items = "".join(f"<li>{html.escape(w)}</li>" for w in report["warnings"])
        warn_html = f'<div class="warn"><b>910B4 Silicon / Hygiene Warnings:</b><ul>{items}</ul></div>'

    cards_parts = []
    for pid, c in report["cores"].items():
        pipes_str = " | ".join(
            f"<b>{html.escape(t)}</b>: {c['pipe_union_us'][t]:.2f}µs ({c['pipe_util_pct'][t]:.1f}%, fifo={c['pipe_fifo_sum_us'][t]:.2f})"
            for t in c["pipe_union_us"]
        )
        top_html = "<br>".join(
            f"<code>{html.escape(o['op'])}</code>: {o['count']}× wall=<b>{o['wall_union_us']:.3f}µs</b> (fifo={o['fifo_sum_us']:.3f}µs, max={o['max_us']:.3f})"
            for o in c["top_ops_by_wall_union"][:10]
        )
        pro_html = "<br>".join(
            f"<code>{html.escape(o['op'])}</code>: {o['count']}× {o['fifo_us']:.3f}µs"
            for o in c["prologue_top_ops"][:8]
        ) or "<i>none</i>"

        mem_lines = []
        for mk, ms in c["scalar_mem_audit"].items():
            mem_lines.append(f"<code>{mk}</code>: {ms['count']}× wall={ms['wall_union_us']:.3f}µs (fifo={ms['fifo_sum_us']:.3f}µs)")
        for ov_lbl, ov in (("FIXP×MTE2", c["fixp_x_mte2"]), ("MTE3×MTE2", c["mte3_x_mte2"])):
            if ov.get("overlap_count", 0) > 0:
                mem_lines.append(
                    f"<code>{ov_lbl}</code>: {ov['overlap_count']}/{ov['count']} overlapped "
                    f"(solo={ov['solo_avg_us']:.3f} vs ov={ov['overlap_avg_us']:.3f}µs, "
                    f"{ov['stretch_factor']}×, est wall stretch <b>+{ov['est_wall_stretch_us']:.3f}µs</b>)"
                )
        mem_html = "<br>".join(mem_lines) or "<i>no stack spills or MTE2 overlap detected</i>"

        fm2 = f"{c['prologue_before_mte2_us']:.3f} µs (t={c['first_mte2_us']:.3f} µs)" if c["first_mte2_us"] is not None else "N/A"
        cards_parts.append(
            f"""<div class="card">
  <h3>{html.escape(pid)} &mdash; span {c['span_us']:.3f} µs (~{c['span_cycles_est']:.0f} cyc) | useful pipe union {c['useful_util_pct']:.1f}% | bubble {c['bubble_us']:.3f} µs</h3>
  <div class="meta"><b>Prologue to 1st MTE2:</b> {fm2}</div>
  <div class="meta"><b>Pipe Unions (wall vs fifo):</b> {pipes_str}</div>
  <div class="meta"><b>Spills &amp; Overlap Audits:</b><br>{mem_html}</div>
  <div class="grid2">
    <div><b>Top Ops (sorted by Wall-Clock Union):</b><br>{top_html}</div>
    <div><b>Prologue Ops (&lt; 1st MTE2):</b><br>{pro_html}</div>
  </div>
</div>"""
        )

    tracks_json = json.dumps(tracks_js, separators=(",", ":"))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{title_esc} — Ascend 910B4 0.6ns Pipeline Timeline</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, monospace; background: #0f172a; color: #e2e8f0; margin: 0; padding: 16px; }}
  h1 {{ font-size: 18px; margin: 0 0 8px 0; color: #f8fafc; }}
  .sub {{ font-size: 12px; color: #94a3b8; margin-bottom: 10px; }}
  .warn {{ background: #451a03; border: 1px solid #d97706; color: #fde68a; padding: 8px 12px; border-radius: 6px; margin-bottom: 10px; font-size: 12px; }}
  .warn ul {{ margin: 4px 0 0 18px; padding: 0; }}
  .controls {{ display: flex; gap: 10px; align-items: center; margin-bottom: 10px; background: #1e293b; padding: 8px 12px; border-radius: 6px; font-size: 12px; }}
  .controls button {{ background: #334155; color: #f8fafc; border: 1px solid #475569; border-radius: 4px; padding: 4px 10px; cursor: pointer; }}
  .controls button:hover {{ background: #475569; }}
  #gantt-wrap {{ overflow-x: auto; background: #020617; border: 1px solid #334155; border-radius: 6px; position: relative; }}
  #tooltip {{ position: fixed; display: none; background: rgba(15,23,42,0.96); border: 1px solid #64748b; color: #f1f5f9; padding: 8px 10px; border-radius: 6px; font-size: 11px; pointer-events: none; z-index: 100; max-width: 480px; white-space: pre-wrap; box-shadow: 0 4px 16px rgba(0,0,0,0.6); }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(520px, 1fr)); gap: 12px; margin-top: 14px; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 6px; padding: 12px; font-size: 12px; }}
  .card h3 {{ margin: 0 0 8px 0; font-size: 13px; color: #38bdf8; }}
  .meta {{ margin: 5px 0; line-height: 1.5; }}
  .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin: 8px 0 0 0; line-height: 1.5; }}
  code {{ background: #0f172a; padding: 1px 4px; border-radius: 3px; color: #fbbf24; font-size: 11px; }}
</style>
</head>
<body>
<h1>{title_esc} — Ascend 910B4 Cycle-Accurate Pipeline Gantt (0.6 ns camodel)</h1>
<div class="sub">Total span: <b>{report['total_us']:.3f} µs</b> (~{report['total_cycles_est']:.0f} cyc @ 1.65 GHz) | Raw X-events: {report['event_count']} | Wall-clock unions shown (not FIFO sums)</div>
{warn_html}
<div class="controls">
  <button onclick="setZoom(1)">Fit (1×)</button>
  <button onclick="setZoom(2)">2×</button>
  <button onclick="setZoom(5)">5×</button>
  <button onclick="setZoom(10)">10×</button>
  <button onclick="setZoom(25)">25×</button>
  <button onclick="setZoom(60)">60×</button>
  <span id="zoom-lbl">Zoom: 1×</span>
  <span style="margin-left:auto;color:#94a3b8;">Hover any bar for opcode, wall dur, cycles, bytes &amp; detail</span>
</div>
<div id="gantt-wrap"><svg id="gantt"></svg></div>
<div id="tooltip"></div>
<div class="cards">{"".join(cards_parts)}</div>
<script>
const TOTAL_US = {report['total_us']:.6f};
const TRACKS = {tracks_json};
const NS_PER_CYC = {NS_PER_CYC};
const LABEL_W = 195, ROW_H = 24, TOP_H = 28;
let zoom = 1;
function render() {{
  const wrap = document.getElementById('gantt-wrap');
  const baseW = Math.max(1000, wrap.clientWidth - LABEL_W - 24);
  const plotW = baseW * zoom;
  const svgW = LABEL_W + plotW + 20;
  const svgH = TOP_H + TRACKS.length * ROW_H + 12;
  const scale = plotW / Math.max(TOTAL_US, 1e-6);
  const svg = document.getElementById('gantt');
  svg.setAttribute('width', svgW);
  svg.setAttribute('height', svgH);
  let out = [`<rect x="0" y="0" width="${{svgW}}" height="${{svgH}}" fill="#020617"/>`];
  const targetTicks = Math.max(8, Math.floor(plotW / 110));
  const rawStep = TOTAL_US / targetTicks;
  const pow10 = Math.pow(10, Math.floor(Math.log10(Math.max(rawStep, 1e-6))));
  let step = pow10;
  for (const m of [1, 2, 5, 10]) {{ if (pow10 * m >= rawStep) {{ step = pow10 * m; break; }} }}
  for (let t = 0; t <= TOTAL_US + step * 0.01; t += step) {{
    const x = LABEL_W + t * scale;
    out.push(`<line x1="${{x.toFixed(1)}}" y1="${{TOP_H}}" x2="${{x.toFixed(1)}}" y2="${{svgH}}" stroke="#1e293b" stroke-width="1"/>`);
    out.push(`<text x="${{(x+3).toFixed(1)}}" y="18" fill="#94a3b8" font-size="11">${{t.toFixed(step<0.1?3:(step<1?2:1))}}µs</text>`);
  }}
  let lastPid = null;
  TRACKS.forEach((tr, i) => {{
    const y = TOP_H + i * ROW_H;
    if (lastPid && lastPid !== tr.pid) out.push(`<line x1="0" y1="${{y}}" x2="${{svgW}}" y2="${{y}}" stroke="#475569" stroke-width="1.5"/>`);
    lastPid = tr.pid;
    out.push(`<rect x="0" y="${{y}}" width="${{svgW}}" height="${{ROW_H}}" fill="${{i%2===0?'rgba(30,41,59,0.35)':'rgba(15,23,42,0.35)'}}"/>`);
    out.push(`<text x="6" y="${{y+16}}" fill="#cbd5e1" font-size="11" font-weight="600">${{tr.label}}</text>`);
    out.push(`<text x="${{LABEL_W-6}}" y="${{y+16}}" fill="#94a3b8" font-size="10" text-anchor="end">${{tr.util_pct}}%</text>`);
    tr.bars.forEach((b, j) => {{
      const bx = LABEL_W + b.s * scale;
      const bw = Math.max(1.0, b.dur * scale);
      out.push(`<rect class="bar" data-t="${{i}}" data-b="${{j}}" x="${{bx.toFixed(2)}}" y="${{y+3}}" width="${{bw.toFixed(2)}}" height="${{ROW_H-6}}" rx="2" fill="${{tr.color}}" fill-opacity="0.88"/>`);
    }});
  }});
  out.push(`<line x1="${{LABEL_W}}" y1="0" x2="${{LABEL_W}}" y2="${{svgH}}" stroke="#475569" stroke-width="1"/>`);
  svg.innerHTML = out.join('');
}}
function setZoom(z) {{ zoom = z; document.getElementById('zoom-lbl').textContent = `Zoom: ${{z}}×`; render(); }}
const tip = document.getElementById('tooltip');
document.getElementById('gantt').addEventListener('mousemove', (e) => {{
  const el = e.target;
  if (!el.classList.contains('bar')) {{ tip.style.display = 'none'; return; }}
  const tr = TRACKS[+el.dataset.t], b = tr.bars[+el.dataset.b];
  const cyc = (b.dur * 1000 / NS_PER_CYC).toFixed(1);
  let txt = `${{tr.label}} | ${{b.name}}\\nstart: ${{b.s.toFixed(4)}} µs  end: ${{b.e.toFixed(4)}} µs\\ndur:   ${{b.dur.toFixed(4)}} µs (~${{cyc}} cyc)`;
  if (b.bytes) txt += `\\nbytes: ${{b.bytes}}`;
  if (b.detail) txt += `\\ndetail: ${{b.detail}}`;
  tip.textContent = txt;
  tip.style.display = 'block';
  tip.style.left = Math.min(window.innerWidth - 490, e.clientX + 14) + 'px';
  tip.style.top = Math.min(window.innerHeight - 150, e.clientY + 14) + 'px';
}});
document.getElementById('gantt').addEventListener('mouseleave', () => {{ tip.style.display = 'none'; }});
window.addEventListener('resize', render);
render();
</script>
</body>
</html>
"""


def export_perfetto(tracks_js: list[dict[str, Any]]) -> dict[str, Any]:
    out: list[dict[str, Any]] = []
    pid_order: dict[str, int] = {}
    for idx, tr in enumerate(tracks_js):
        pid, tid = tr["pid"], tr["tid"]
        if pid not in pid_order:
            pid_order[pid] = len(pid_order) + 1
            out.append({"ph": "M", "pid": pid, "tid": 0, "name": "process_sort_index", "args": {"sort_index": pid_order[pid]}})
        out.append({"ph": "M", "pid": pid, "tid": tid, "name": "thread_sort_index", "args": {"sort_index": idx + 1}})
        for b in tr["bars"]:
            out.append(
                {
                    "ph": "X",
                    "pid": pid,
                    "tid": tid,
                    "ts": round(b["s"], 4),
                    "dur": round(b["dur"], 4),
                    "name": b["name"],
                    "args": {"bytes": b["bytes"], "detail": b["detail"], "count": b["count"]},
                }
            )
    return {"traceEvents": out}


def render_index(entries: list[dict[str, Any]]) -> str:
    rows = []
    for e in entries:
        rep = e["report"]
        core_bits = []
        warn_badge = f'<span class="badge warn">{len(rep["warnings"])} warn</span>' if rep["warnings"] else '<span class="badge ok">clean</span>'
        for pid, c in rep["cores"].items():
            short = pid.replace("core0.cubecore", "AIC").replace("core0.veccore", "AIV")
            st = c["scalar_mem_audit"].get("GM_STACK_ST", {}).get("count", 0)
            core_bits.append(f"{short}: {c['span_us']:.2f}µs (util {c['useful_util_pct']:.0f}%, stkST={st})")
        rows.append(
            f"<tr><td><a href=\"{html.escape(e['html'])}\"><b>{html.escape(rep['title'])}</b></a></td>"
            f"<td>{rep['total_us']:.3f} µs</td><td>{rep['event_count']}</td>"
            f"<td>{' ; '.join(core_bits)}</td><td>{warn_badge}</td>"
            f"<td><a href=\"{html.escape(e['json'])}\">JSON</a></td></tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"/>
<title>Ascend 910B4 Pipeline Gantt Dashboard</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, monospace; background:#0f172a; color:#e2e8f0; padding:20px; }}
  h1 {{ font-size:20px; margin:0 0 12px 0; }}
  table {{ width:100%; border-collapse:collapse; background:#1e293b; border-radius:6px; overflow:hidden; font-size:12px; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid #334155; text-align:left; }}
  th {{ background:#0f172a; color:#38bdf8; }}
  a {{ color:#60a5fa; text-decoration:none; }} a:hover {{ text-decoration:underline; }}
  .badge {{ padding:2px 6px; border-radius:4px; font-size:11px; }}
  .ok {{ background:#064e3b; color:#6ee7b7; }} .warn {{ background:#78350f; color:#fde68a; }}
</style></head><body>
<h1>Ascend 910B4 0.6 ns Camodel Pipeline Dashboard ({len(entries)} traces)</h1>
<table><thead><tr><th>Case</th><th>Total Span</th><th>X-Events</th><th>Per-Core Wall Summary</th><th>Hygiene</th><th>Report</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
</body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="Convert Ascend 910B4 msprof op simulator trace.json to HTML SVG Gantt + microscope JSON.")
    ap.add_argument("inputs", nargs="+", help="One or more trace.json files or simulator output directories.")
    ap.add_argument("--out", required=True, help="Output directory for HTML, JSON, and index.html.")
    ap.add_argument("--title", default=None, help="Override title (only valid for single input).")
    ap.add_argument("--gap-tol", type=float, default=0.015, help="SCALAR merge gap tolerance in us (default: 0.015 = 15ns).")
    ap.add_argument("--perfetto", action="store_true", help="Also emit *_perfetto.json loadable in ui.perfetto.dev.")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = []

    for raw_in in args.inputs:
        tpath = resolve_trace_path(raw_in)
        in_p = Path(raw_in)
        default_stem = in_p.stem if in_p.is_file() and in_p.stem != "trace" else in_p.name
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.title if (args.title and len(args.inputs) == 1) else default_stem)
        title = args.title if (args.title and len(args.inputs) == 1) else stem

        report, tracks_js = analyze_trace(tpath, title=title, scalar_gap_tol=args.gap_tol)
        json_name = f"{stem}_report.json"
        html_name = f"{stem}.html"
        (out_dir / json_name).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        (out_dir / html_name).write_text(render_html(report, tracks_js), encoding="utf-8")
        if args.perfetto:
            (out_dir / f"{stem}_perfetto.json").write_text(
                json.dumps(export_perfetto(tracks_js), separators=(",", ":")), encoding="utf-8"
            )
        entries.append({"html": html_name, "json": json_name, "report": report})
        print(f"[OK] {title}: span={report['total_us']:.3f}us events={report['event_count']} warnings={len(report['warnings'])} -> {out_dir / html_name}")

    (out_dir / "index.html").write_text(render_index(entries), encoding="utf-8")
    print(f"[INDEX] {out_dir / 'index.html'} ({len(entries)} traces)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
