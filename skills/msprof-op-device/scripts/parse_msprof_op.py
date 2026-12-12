#!/usr/bin/env python3
"""
On-Device `msprof op` Output Directory Parser (`parse_msprof_op.py`).

Scans an `msprof op --output=<dir>` directory (locating `OPPROF_*`), checks for
`visualize_data.bin`, and parses all generated summary CSVs to extract:
  - GM Read / Write traffic bytes & bandwidth (plus amplification ratio vs `--theo-bytes`)
  - L2 Cache Hit Rate & ICache Hit/Miss Rate
  - Roofline bound / Arithmetic Intensity / pipe utilization metrics
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any

KEY_PATTERNS = [
    ("gm_read_bytes",  re.compile(r"(gm.*read.*byte|main.*mem.*read.*byte|hbm.*read.*byte)", re.I)),
    ("gm_write_bytes", re.compile(r"(gm.*write.*byte|main.*mem.*write.*byte|hbm.*write.*byte)", re.I)),
    ("gm_read_bw",     re.compile(r"(gm.*read.*bw|gm.*read.*bandwidth|main.*mem.*read.*bw)", re.I)),
    ("gm_write_bw",    re.compile(r"(gm.*write.*bw|gm.*write.*bandwidth|main.*mem.*write.*bw)", re.I)),
    ("l2_hit_rate",    re.compile(r"(l2.*hit.*rate|l2cache.*hit)", re.I)),
    ("icache_miss",    re.compile(r"(icache.*miss)", re.I)),
    ("roofline",       re.compile(r"(roofline|bound|arithmetic.*intensity)", re.I)),
    ("pipe_ratio",     re.compile(r"(vec_ratio|mte2_ratio|mte3_ratio|scalar_ratio|mac_ratio|fixpipe_ratio|cube_ratio)", re.I)),
]


def parse_float(val: str) -> float | None:
    if val is None:
        return None
    s = val.strip().rstrip("%")
    if s in ("", "N/A", "nan", "NaN", "-"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def find_opprof_root(path_str: str) -> Path:
    p = Path(path_str)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path_str}")
    if p.name.startswith("OPPROF_"):
        return p
    cands = sorted(d for d in p.rglob("OPPROF_*") if d.is_dir())
    return cands[-1] if cands else p


def parse_opprof(root: Path, kernel_filter: str = "", theo_bytes: float | None = None) -> dict[str, Any]:
    vis_bins = sorted(str(p) for p in root.rglob("visualize_data.bin"))
    csv_files = sorted(p for p in root.rglob("*.csv") if p.is_file())

    extracted: dict[str, list[dict[str, Any]]] = {}
    gm_read_total = 0.0
    gm_write_total = 0.0
    found_gm = False

    for cf in csv_files:
        rel = str(cf.relative_to(root))
        try:
            with cf.open("r", encoding="utf-8", errors="replace", newline="") as f:
                rows = list(csv.DictReader(f))
        except Exception:
            continue
        if not rows:
            continue

        matched_rows = []
        for r in rows:
            op_name = r.get("Op Name") or r.get("OP Name") or r.get("Name") or r.get("Kernel Name") or ""
            if kernel_filter and op_name and kernel_filter not in op_name:
                continue
            hits: dict[str, Any] = {}
            if op_name:
                hits["op_name"] = op_name
            for col, val in r.items():
                if not col or val in (None, "", "N/A"):
                    continue
                for tag, rx in KEY_PATTERNS:
                    if rx.search(col):
                        hits[col] = val
                        fv = parse_float(val)
                        if tag == "gm_read_bytes" and fv is not None:
                            gm_read_total += fv
                            found_gm = True
                        elif tag == "gm_write_bytes" and fv is not None:
                            gm_write_total += fv
                            found_gm = True
                        break
            if len(hits) > (1 if "op_name" in hits else 0):
                matched_rows.append(hits)
        if matched_rows:
            extracted[rel] = matched_rows

    amp = None
    if found_gm and theo_bytes and theo_bytes > 0:
        amp = round((gm_read_total + gm_write_total) / theo_bytes, 3)

    return {
        "opprof_root": str(root),
        "visualize_data_bin": vis_bins,
        "csv_count": len(csv_files),
        "gm_read_bytes_sum": gm_read_total if found_gm else None,
        "gm_write_bytes_sum": gm_write_total if found_gm else None,
        "theo_bytes": theo_bytes,
        "gm_traffic_amplification": amp,
        "tables": extracted,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Parse on-device `msprof op` OPPROF_* directory CSVs.")
    ap.add_argument("input_dir", help="msprof op --output directory or OPPROF_* directory.")
    ap.add_argument("--kernel-filter", default="", help="Optional substring filter on Op Name.")
    ap.add_argument("--theo-bytes", type=float, default=None, help="Theoretical minimum GM read+write bytes for amplification check.")
    ap.add_argument("--json-out", default=None, help="Optional JSON summary output path.")
    args = ap.parse_args()

    root = find_opprof_root(args.input_dir)
    rep = parse_opprof(root, kernel_filter=args.kernel_filter, theo_bytes=args.theo_bytes)

    print(f"=== msprof op (device) Summary: {rep['opprof_root']} ===")
    print(f"  visualize_data.bin: {rep['visualize_data_bin'] or 'none'} | CSV files scanned: {rep['csv_count']}")
    if rep["gm_read_bytes_sum"] is not None:
        tot_mb = (rep["gm_read_bytes_sum"] + rep["gm_write_bytes_sum"]) / (1024.0 * 1024.0)
        amp_s = f" | Amplification vs theo = {rep['gm_traffic_amplification']}x" if rep["gm_traffic_amplification"] is not None else ""
        if rep["gm_traffic_amplification"] is not None and rep["gm_traffic_amplification"] > 1.2:
            amp_s += " [WARN >1.2x extra traffic!]"
        print(f"  GM Traffic: read={rep['gm_read_bytes_sum']:.0f} B, write={rep['gm_write_bytes_sum']:.0f} B (total {tot_mb:.2f} MiB){amp_s}")

    for rel, rows in rep["tables"].items():
        print(f"\n  [{rel}] ({len(rows)} row(s)):")
        for r in rows[:10]:
            kv = " | ".join(f"{k}={v}" for k, v in r.items())
            print(f"    - {kv}")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(rep, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[WROTE] {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
