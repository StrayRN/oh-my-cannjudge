"""Submission ledger, project-local source snapshots, and per-testcase Top-K best analysis."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .client import CANNJudgeError
from .paths import AppPaths, validate_id_segment
from .project_files import relative_path, resolve_snapshot_root
from .session_store import load_json_file, save_json_atomic

PASS_STATUSES = frozenset({"Pass", "Accepted"})


def _parse_iso_timestamp(value: Any) -> float | None:
    """Parse ISO 8601 UTC/offset timestamp string (or positive epoch number) to Unix seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def extract_payload_files(
    payload: dict[str, Any],
    *,
    skip_empty: bool = False,
) -> list[dict[str, str]]:
    """Extract editable [{path, content}] list from submission payload or server submission response.

    Priority 1: non-empty `files` list (filtering out `editable == False` readonly template files
    and never falling through to legacy `host_cpp`/`kernel_cpp` mirrors).
    Priority 2: when `files` is absent/empty, fall back to traditional 4-field registry fields
    (preserving `_source_paths` when present and ignoring redundant `tiling_key_cpp`).
    """
    raw_files = payload.get("files")
    if isinstance(raw_files, list) and raw_files:
        out: list[dict[str, str]] = []
        for item in raw_files:
            if not isinstance(item, dict) or item.get("editable") is False:
                continue
            raw_path = item.get("path") or item.get("key")
            content = item.get("content")
            if not (isinstance(raw_path, str) and raw_path.strip() and isinstance(content, str)):
                continue
            if skip_empty and content == "":
                continue
            try:
                rel = relative_path(raw_path)
            except ValueError:
                if skip_empty:
                    continue
                raise
            out.append({"path": rel, "content": content})
        return out

    source_paths = payload.get("_source_paths") if isinstance(payload.get("_source_paths"), dict) else {}
    mapping = [
        ("tiling_h", "tiling.h"),
        ("tiling_key_h", "tiling_key.h"),
        ("host_cpp", "host.cpp"),
        ("kernel_cpp", "kernel.cpp"),
    ]
    files: list[dict[str, str]] = []
    for key, fallback_name in mapping:
        val = payload.get(key)
        if isinstance(val, str) and val != "":
            orig = source_paths.get(key)
            rel = relative_path(orig) if isinstance(orig, str) and orig.strip() else fallback_name
            files.append({"path": rel, "content": val, "field": key})
    return files


def summarize_files(files: list[dict[str, str]]) -> list[dict[str, Any]]:
    summary = []
    for item in files:
        encoded = item["content"].encode("utf-8")
        entry: dict[str, Any] = {
            "path": item["path"],
            "original_path": item["path"],
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        }
        if item.get("field"):
            entry["field"] = item["field"]
        summary.append(entry)
    return summary


def normalize_result_cases(result: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int, float | None]:
    """Parse platform submission result['result'] into normalized 1-based testcase records."""
    raw_cases = result.get("result")
    if not isinstance(raw_cases, list):
        return [], 0, 0, None
    cases: list[dict[str, Any]] = []
    passed = 0
    visible_times: list[float] = []
    for idx, tc in enumerate(raw_cases, start=1):
        if not isinstance(tc, dict):
            continue
        status = str(tc.get("testcase_status") or tc.get("status") or "Unknown")
        raw_time = tc.get("time")
        time_val = float(raw_time) if isinstance(raw_time, (int, float)) else None
        if status in PASS_STATUSES:
            passed += 1
        if time_val is not None and status != "Hidden":
            visible_times.append(time_val)
        cases.append(
            {
                "idx": idx,
                "status": status,
                "time": time_val,
                "precision_ratio": tc.get("precision_ratio"),
                "msg": str(tc.get("msg") or ""),
            }
        )
    total_time = round(sum(visible_times), 6) if visible_times else None
    return cases, passed, len(cases), total_time


class HistoryStore:
    """Stores lightweight per-problem submission indices under ~/.ohmycannjudge/history/
    while keeping editable source snapshots inside <project_dir>/.ohmycannjudge/snapshots/."""

    def __init__(self, home: str | Path | None = None):
        self.paths = AppPaths.from_home(home)

    def _read_problem_history(self, problem_id: str) -> dict[str, Any]:
        path = self.paths.history_file(problem_id)
        if not path.exists():
            return {"version": 1, "problem_id": problem_id, "problem_title": "", "submissions": []}
        data = load_json_file(path)
        if not isinstance(data, dict) or not isinstance(data.get("submissions"), list):
            return {"version": 1, "problem_id": problem_id, "problem_title": "", "submissions": []}
        return data

    def _write_problem_history(self, problem_id: str, data: dict[str, Any]) -> None:
        self.paths.ensure_dirs()
        save_json_atomic(self.paths.history_file(problem_id), data, mode=0o600)

    def _write_snapshot_dir(
        self,
        snap_dir: Path,
        submission_id: str,
        files: list[dict[str, str]],
        *,
        problem_id: str,
        project_type: str = "",
        account_alias: str = "",
        note: str = "",
        submitted_at: float | None = None,
        restrict_mode: bool = False,
    ) -> tuple[str, list[dict[str, Any]]]:
        snap_dir.mkdir(parents=True, exist_ok=True)
        if restrict_mode and os.name != "nt":
            for d in (self.paths.snapshots_dir, snap_dir.parent, snap_dir):
                try:
                    os.chmod(d, 0o700)
                except OSError:
                    pass
        summary = summarize_files(files)
        for item in files:
            rel = relative_path(item["path"])
            target = snap_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(item["content"], encoding="utf-8")
        meta = {
            "version": 1,
            "submission_id": submission_id,
            "problem_id": problem_id,
            "project_type": project_type,
            "account_alias": account_alias,
            "note": note,
            "submitted_at": submitted_at or time.time(),
            "files": summary,
        }
        (snap_dir / "snapshot.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(snap_dir.resolve()), summary

    def save_snapshot(
        self,
        project_dir: str | Path,
        submission_id: str,
        payload: dict[str, Any],
        *,
        problem_id: str,
        account_alias: str = "",
        note: str = "",
        submitted_at: float | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Save submitted editable source files to <project_dir>/.ohmycannjudge/snapshots/<submission_id>/."""
        sub_seg = validate_id_segment(submission_id, "submission_id")
        snap_root = resolve_snapshot_root(project_dir)
        snap_dir = snap_root / sub_seg
        files = extract_payload_files(payload)
        return self._write_snapshot_dir(
            snap_dir,
            submission_id,
            files,
            problem_id=problem_id,
            project_type=str(payload.get("_project_type") or ""),
            account_alias=account_alias,
            note=note,
            submitted_at=submitted_at,
        )

    def record_submission(
        self,
        *,
        problem_id: str,
        submission_id: str,
        account_alias: str = "",
        user_id: str = "",
        problem_title: str = "",
        problem_url: str = "",
        note: str = "",
        project_dir: str | Path | None = None,
        project_type: str = "",
        payload: dict[str, Any] | None = None,
        save_code_snapshot: bool = True,
        submitted_at: float | None = None,
        rank_before: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert or update a submission entry right after submit succeeds."""
        validate_id_segment(problem_id, "problem_id")
        validate_id_segment(submission_id, "submission_id")
        ts = time.time() if submitted_at is None else float(submitted_at)
        snapshot_dir = ""
        files_summary: list[dict[str, Any]] = []
        if payload is not None:
            files = extract_payload_files(payload)
            files_summary = summarize_files(files)
            if save_code_snapshot and project_dir:
                snapshot_dir, files_summary = self.save_snapshot(
                    project_dir,
                    submission_id,
                    payload,
                    problem_id=problem_id,
                    account_alias=account_alias,
                    note=note,
                    submitted_at=ts,
                )

        with self.paths.state_lock():
            doc = self._read_problem_history(problem_id)
            if problem_title:
                doc["problem_title"] = problem_title
            if problem_url:
                doc["problem_url"] = problem_url
            existing = next((s for s in doc["submissions"] if s.get("submission_id") == submission_id), None)
            if existing is None:
                entry: dict[str, Any] = {
                    "submission_id": submission_id,
                    "problem_id": problem_id,
                    "problem_title": problem_title or doc.get("problem_title", ""),
                    "problem_url": problem_url or doc.get("problem_url", ""),
                    "account_alias": account_alias,
                    "user_id": user_id,
                    "submitted_at": ts,
                    "updated_at": ts,
                    "note": note.strip() if note else "",
                    "project_dir": str(Path(project_dir).expanduser().resolve()) if project_dir else "",
                    "project_type": project_type or (payload.get("_project_type", "") if payload else ""),
                    "snapshot_dir": snapshot_dir,
                    "files": files_summary,
                    "status": "Pending",
                    "score": None,
                    "msg": "",
                    "passed_count": 0,
                    "total_cases": 0,
                    "visible_total_time": None,
                    "cases": [],
                }
                if rank_before is not None:
                    entry["rank_before"] = rank_before
                doc["submissions"].insert(0, entry)
            else:
                entry = existing
                if account_alias:
                    entry["account_alias"] = account_alias
                if user_id:
                    entry["user_id"] = user_id
                if problem_title:
                    entry["problem_title"] = problem_title
                if note:
                    entry["note"] = note.strip()
                if snapshot_dir:
                    entry["snapshot_dir"] = snapshot_dir
                if files_summary:
                    entry["files"] = files_summary
                if rank_before is not None:
                    entry["rank_before"] = rank_before
                entry["updated_at"] = time.time()
            self._write_problem_history(problem_id, doc)
            return dict(entry)

    def update_from_result(
        self,
        problem_id: str,
        submission_id: str,
        result: dict[str, Any],
        *,
        account_alias: str = "",
        user_id: str = "",
        problem_title: str = "",
        note: str | None = None,
        score: float | None = None,
        project_dir: str | Path | None = None,
        save_code_snapshot: bool = False,
        rank_after: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Update submission status/cases from judge result and detect personal-best (PB) improvements."""
        validate_id_segment(problem_id, "problem_id")
        validate_id_segment(submission_id, "submission_id")
        cases, passed, total_cases, visible_total = normalize_result_cases(result)
        status = str(result.get("status") or "Unknown")
        res_score = score if score is not None else result.get("score")
        score_val = float(res_score) if isinstance(res_score, (int, float)) else None
        sub_meta = result.get("submission") if isinstance(result.get("submission"), dict) else {}
        created_ts = (
            _parse_iso_timestamp(result.get("create_time"))
            or _parse_iso_timestamp(result.get("created_at"))
            or _parse_iso_timestamp(sub_meta.get("create_time"))
        )

        imported_snapshot_dir = ""
        imported_files_summary: list[dict[str, Any]] = []
        if save_code_snapshot:
            code_files = extract_payload_files(result, skip_empty=True)
            if code_files:
                if project_dir:
                    snap_target = resolve_snapshot_root(project_dir) / validate_id_segment(submission_id, "submission_id")
                    restrict = False
                else:
                    self.paths.ensure_dirs()
                    snap_target = self.paths.snapshot_dir(problem_id, submission_id)
                    restrict = True
                imported_snapshot_dir, imported_files_summary = self._write_snapshot_dir(
                    snap_target,
                    submission_id,
                    code_files,
                    problem_id=problem_id,
                    project_type="imported",
                    account_alias=account_alias,
                    note=note.strip() if isinstance(note, str) else "",
                    submitted_at=created_ts,
                    restrict_mode=restrict,
                )

        with self.paths.state_lock():
            doc = self._read_problem_history(problem_id)
            if problem_title:
                doc["problem_title"] = problem_title

            # Compute prior PB per testcase among other overall-Pass submissions
            prior_best: dict[int, tuple[float, str]] = {}
            for prev in doc["submissions"]:
                if prev.get("submission_id") == submission_id:
                    continue
                if prev.get("status") not in PASS_STATUSES:
                    continue
                for case in prev.get("cases", []):
                    cidx = case.get("idx")
                    ctime = case.get("time")
                    if case.get("status") in PASS_STATUSES and isinstance(cidx, int) and isinstance(ctime, (int, float)):
                        if cidx not in prior_best or ctime < prior_best[cidx][0]:
                            prior_best[cidx] = (float(ctime), str(prev.get("submission_id") or ""))

            pb_gains: list[dict[str, Any]] = []
            if status in PASS_STATUSES:
                for case in cases:
                    cidx = case["idx"]
                    ctime = case["time"]
                    if case["status"] in PASS_STATUSES and ctime is not None:
                        if cidx in prior_best:
                            prev_time, prev_sub = prior_best[cidx]
                            if ctime < prev_time - 1e-9:
                                pct = (ctime - prev_time) / prev_time * 100.0 if prev_time > 0 else 0.0
                                pb_gains.append(
                                    {
                                        "idx": cidx,
                                        "prev_best": prev_time,
                                        "prev_sub_id": prev_sub,
                                        "new_time": ctime,
                                        "delta_pct": round(pct, 2),
                                    }
                                )
                        else:
                            pb_gains.append(
                                {
                                    "idx": cidx,
                                    "prev_best": None,
                                    "prev_sub_id": "",
                                    "new_time": ctime,
                                    "delta_pct": None,
                                }
                            )

            existing = next((s for s in doc["submissions"] if s.get("submission_id") == submission_id), None)
            now_ts = time.time()
            if existing is None:
                entry = {
                    "submission_id": submission_id,
                    "problem_id": problem_id,
                    "problem_title": problem_title or doc.get("problem_title", ""),
                    "account_alias": account_alias,
                    "user_id": user_id or str(result.get("user_id") or result.get("userId") or ""),
                    "submitted_at": created_ts if created_ts is not None else now_ts,
                    "updated_at": now_ts,
                    "note": note.strip() if isinstance(note, str) else "",
                    "project_dir": str(Path(project_dir).expanduser().resolve()) if project_dir else "",
                    "project_type": "imported",
                    "snapshot_dir": imported_snapshot_dir,
                    "files": imported_files_summary,
                    "status": status,
                    "score": score_val,
                    "msg": str(result.get("msg") or ""),
                    "passed_count": passed,
                    "total_cases": total_cases,
                    "visible_total_time": visible_total,
                    "cases": cases,
                }
                if rank_after is not None:
                    entry["rank_after"] = rank_after
                doc["submissions"].insert(0, entry)
            else:
                entry = existing
                entry["status"] = status
                if score_val is not None:
                    entry["score"] = score_val
                entry["msg"] = str(result.get("msg") or "")
                entry["passed_count"] = passed
                entry["total_cases"] = total_cases
                entry["visible_total_time"] = visible_total
                entry["cases"] = cases
                if rank_after is not None:
                    entry["rank_after"] = rank_after
                if created_ts is not None and entry.get("project_type") == "imported":
                    entry["submitted_at"] = created_ts
                if imported_snapshot_dir and not entry.get("snapshot_dir"):
                    entry["snapshot_dir"] = imported_snapshot_dir
                    entry["files"] = imported_files_summary
                if project_dir and not entry.get("project_dir"):
                    entry["project_dir"] = str(Path(project_dir).expanduser().resolve())
                if account_alias and not entry.get("account_alias"):
                    entry["account_alias"] = account_alias
                if user_id and not entry.get("user_id"):
                    entry["user_id"] = user_id
                if problem_title:
                    entry["problem_title"] = problem_title
                if isinstance(note, str) and note.strip():
                    entry["note"] = note.strip()
                entry["updated_at"] = now_ts
            self._write_problem_history(problem_id, doc)
            return dict(entry), pb_gains

    def find_submission(self, submission_id: str, problem_id: str | None = None) -> dict[str, Any] | None:
        if problem_id:
            doc = self._read_problem_history(problem_id)
            return next((dict(s) for s in doc["submissions"] if s.get("submission_id") == submission_id), None)
        if not self.paths.history_dir.exists():
            return None
        for path in sorted(self.paths.history_dir.glob("*.json")):
            try:
                doc = load_json_file(path)
            except (OSError, ValueError):
                continue
            for item in doc.get("submissions", []):
                if item.get("submission_id") == submission_id:
                    return dict(item)
        return None

    def set_note(self, submission_id: str, note: str, problem_id: str | None = None) -> dict[str, Any]:
        found = self.find_submission(submission_id, problem_id=problem_id)
        if not found:
            raise CANNJudgeError(f"本地台账中未找到提交 {submission_id}")
        pid = found["problem_id"]
        with self.paths.state_lock():
            doc = self._read_problem_history(pid)
            for item in doc["submissions"]:
                if item.get("submission_id") == submission_id:
                    item["note"] = note.strip()
                    item["updated_at"] = time.time()
                    self._write_problem_history(pid, doc)
                    return dict(item)
        raise CANNJudgeError(f"本地台账中未找到提交 {submission_id}")

    def list_problems(self) -> list[dict[str, Any]]:
        if not self.paths.history_dir.exists():
            return []
        items = []
        for path in sorted(self.paths.history_dir.glob("*.json")):
            try:
                doc = load_json_file(path)
            except (OSError, ValueError):
                continue
            subs = doc.get("submissions", [])
            if not isinstance(subs, list):
                continue
            latest = max((float(s.get("submitted_at") or 0.0) for s in subs), default=0.0)
            pass_cnt = sum(1 for s in subs if s.get("status") in PASS_STATUSES)
            items.append(
                {
                    "problem_id": doc.get("problem_id") or path.stem,
                    "problem_title": doc.get("problem_title") or "",
                    "submission_count": len(subs),
                    "pass_count": pass_cnt,
                    "latest_at": latest,
                }
            )
        items.sort(key=lambda x: x["latest_at"], reverse=True)
        return items

    def list_submissions(
        self,
        problem_id: str,
        *,
        account: str | None = None,
        status: str | None = None,
        sort_by: str = "time",
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List and sort local submissions by time, score, total-time, passed, or case:N."""
        doc = self._read_problem_history(problem_id)
        subs = [dict(s) for s in doc.get("submissions", [])]
        if account:
            subs = [s for s in subs if s.get("account_alias") == account]
        if status:
            target_st = status.strip().lower()
            if target_st == "pass":
                subs = [s for s in subs if str(s.get("status") or "") in PASS_STATUSES]
            else:
                subs = [s for s in subs if str(s.get("status") or "").lower() == target_st]

        key = (sort_by or "time").strip().lower()
        if key in ("time", "submitted_at", "latest"):
            subs.sort(key=lambda s: float(s.get("submitted_at") or 0.0), reverse=True)
        elif key == "score":
            subs.sort(
                key=lambda s: (
                    0 if isinstance(s.get("score"), (int, float)) else 1,
                    -(float(s["score"]) if isinstance(s.get("score"), (int, float)) else 0.0),
                    -float(s.get("submitted_at") or 0.0),
                )
            )
        elif key in ("total-time", "total_time"):
            subs.sort(
                key=lambda s: (
                    0 if s.get("status") in PASS_STATUSES and isinstance(s.get("visible_total_time"), (int, float)) else 1,
                    float(s["visible_total_time"]) if isinstance(s.get("visible_total_time"), (int, float)) else float("inf"),
                    -float(s.get("submitted_at") or 0.0),
                )
            )
        elif key == "passed":
            subs.sort(
                key=lambda s: (
                    -int(s.get("passed_count") or 0),
                    float(s["visible_total_time"]) if isinstance(s.get("visible_total_time"), (int, float)) else float("inf"),
                )
            )
        elif key.startswith("case:"):
            try:
                case_idx = int(key.split(":", 1)[1])
                if case_idx < 1:
                    raise ValueError
            except ValueError:
                raise CANNJudgeError(f"无效的测试点排序键: {sort_by}，请使用如 case:1") from None

            def case_sort_key(sub: dict[str, Any]) -> tuple[int, float, float]:
                for c in sub.get("cases", []):
                    if c.get("idx") == case_idx and c.get("status") in PASS_STATUSES and isinstance(c.get("time"), (int, float)):
                        return (0, float(c["time"]), -float(sub.get("submitted_at") or 0.0))
                return (1, float("inf"), -float(sub.get("submitted_at") or 0.0))

            subs.sort(key=case_sort_key)
        else:
            raise CANNJudgeError(f"不支持的排序方式 '{sort_by}'；可选: time, score, total-time, passed, case:N")

        return subs[:limit] if limit and limit > 0 else subs

    def analyze_per_case_best(
        self,
        problem_id: str,
        *,
        top_k: int = 3,
        include_partial: bool = False,
        account: str | None = None,
        rank_testcases: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compute Per-Testcase Top-K best submissions, dominance map, and Virtual Oracle ceiling."""
        if top_k < 1 or top_k > 50:
            raise CANNJudgeError("top_k 必须在 1 到 50 之间")
        doc = self._read_problem_history(problem_id)
        all_subs = [dict(s) for s in doc.get("submissions", [])]
        if account:
            all_subs = [s for s in all_subs if s.get("account_alias") == account]

        eligible_subs = (
            all_subs if include_partial else [s for s in all_subs if s.get("status") in PASS_STATUSES]
        )
        used_partial_fallback = False
        if not eligible_subs and not include_partial and all_subs:
            eligible_subs = all_subs
            used_partial_fallback = True

        max_cases = max(
            [len(rank_testcases or [])] + [int(s.get("total_cases") or len(s.get("cases") or [])) for s in eligible_subs],
            default=0,
        )

        cases_report: list[dict[str, Any]] = []
        dominance_map: dict[str, dict[str, Any]] = {}
        visible_case_indices: list[int] = []
        hidden_count = 0
        oracle_sum = 0.0
        oracle_covered = 0
        tbest_sum = 0.0
        tbest_count = 0

        for idx in range(1, max_cases + 1):
            entries = []
            seen_hidden = False
            for sub in eligible_subs:
                case_obj = next((c for c in sub.get("cases", []) if c.get("idx") == idx), None)
                if not case_obj:
                    continue
                if case_obj.get("status") == "Hidden":
                    seen_hidden = True
                    continue
                ctime = case_obj.get("time")
                if case_obj.get("status") in PASS_STATUSES and isinstance(ctime, (int, float)):
                    entries.append((float(ctime), sub, case_obj))

            tc_meta = (rank_testcases[idx - 1] if rank_testcases and idx - 1 < len(rank_testcases) else {}) or {}
            tbest = tc_meta.get("tbest") if isinstance(tc_meta.get("tbest"), (int, float)) else None
            baseline = tc_meta.get("baseline") if isinstance(tc_meta.get("baseline"), (int, float)) else None

            if not entries and (seen_hidden or tbest is None):
                hidden_count += 1
                cases_report.append(
                    {
                        "idx": idx,
                        "hidden": True,
                        "tbest": tbest,
                        "baseline": baseline,
                        "top": [],
                    }
                )
                continue

            visible_case_indices.append(idx)
            entries.sort(key=lambda pair: (pair[0], -float(pair[1].get("submitted_at") or 0.0)))
            best_time = entries[0][0] if entries else None
            if best_time is not None:
                oracle_sum += best_time
                oracle_covered += 1
            if tbest is not None:
                tbest_sum += float(tbest)
                tbest_count += 1

            top_list = []
            for rank_pos, (ctime, sub, _case_obj) in enumerate(entries[:top_k], start=1):
                gap_best = ((ctime - best_time) / best_time * 100.0) if (best_time and best_time > 0) else 0.0
                gap_tbest = ((ctime - float(tbest)) / float(tbest) * 100.0) if (tbest and float(tbest) > 0) else None
                snap_dir = sub.get("snapshot_dir") or ""
                top_list.append(
                    {
                        "rank": rank_pos,
                        "submission_id": sub["submission_id"],
                        "note": sub.get("note") or "",
                        "account_alias": sub.get("account_alias") or "",
                        "status": sub.get("status") or "",
                        "score": sub.get("score"),
                        "submitted_at": sub.get("submitted_at"),
                        "time": ctime,
                        "gap_to_best_pct": round(gap_best, 2),
                        "gap_to_tbest_pct": round(gap_tbest, 2) if gap_tbest is not None else None,
                        "has_snapshot": bool(snap_dir and Path(snap_dir).is_dir()),
                    }
                )
                sid = sub["submission_id"]
                if sid not in dominance_map:
                    dominance_map[sid] = {
                        "submission_id": sid,
                        "note": sub.get("note") or "",
                        "account_alias": sub.get("account_alias") or "",
                        "score": sub.get("score"),
                        "submitted_at": sub.get("submitted_at"),
                        "win_count": 0,
                        "won_cases": [],
                        "top_k_count": 0,
                        "has_snapshot": bool(snap_dir and Path(snap_dir).is_dir()),
                    }
                dominance_map[sid]["top_k_count"] += 1
                if rank_pos == 1:
                    dominance_map[sid]["win_count"] += 1
                    dominance_map[sid]["won_cases"].append(idx)

            cases_report.append(
                {
                    "idx": idx,
                    "hidden": False,
                    "tbest": float(tbest) if tbest is not None else None,
                    "baseline": float(baseline) if baseline is not None else None,
                    "best_time": best_time,
                    "top": top_list,
                }
            )

        dominance = [d for d in dominance_map.values() if d["win_count"] > 0]
        dominance.sort(key=lambda d: (-d["win_count"], -d["top_k_count"], d["submission_id"]))

        # Find best single submission covering all visible_case_indices with numeric pass time
        best_single = None
        if visible_case_indices:
            for sub in eligible_subs:
                by_idx = {
                    c["idx"]: c["time"]
                    for c in sub.get("cases", [])
                    if c.get("status") in PASS_STATUSES and isinstance(c.get("time"), (int, float))
                }
                if all(idx in by_idx for idx in visible_case_indices):
                    s_sum = sum(by_idx[idx] for idx in visible_case_indices)
                    if best_single is None or s_sum < best_single["total_time"]:
                        best_single = {
                            "submission_id": sub["submission_id"],
                            "note": sub.get("note") or "",
                            "account_alias": sub.get("account_alias") or "",
                            "score": sub.get("score"),
                            "total_time": round(s_sum, 4),
                        }

        oracle_complete = bool(visible_case_indices) and oracle_covered == len(visible_case_indices)
        oracle_rounded = round(oracle_sum, 4) if oracle_complete else None
        gain_time = None
        gain_pct = None
        if best_single is not None and oracle_rounded is not None:
            gain_time = round(best_single["total_time"] - oracle_rounded, 4)
            if best_single["total_time"] > 0:
                gain_pct = round(gain_time / best_single["total_time"] * 100.0, 2)

        return {
            "problem_id": problem_id,
            "problem_title": doc.get("problem_title") or "",
            "total_submissions": len(all_subs),
            "analyzed_submissions": len(eligible_subs),
            "used_partial_fallback": used_partial_fallback,
            "top_k": top_k,
            "visible_cases": len(visible_case_indices),
            "hidden_cases": hidden_count,
            "cases": cases_report,
            "dominance": dominance,
            "oracle": {
                "oracle_total_time": oracle_rounded,
                "oracle_covered_cases": oracle_covered,
                "best_single": best_single,
                "potential_gain_time": gain_time,
                "potential_gain_pct": gain_pct,
                "tbest_total_time": round(tbest_sum, 4) if tbest_count == len(visible_case_indices) and tbest_count > 0 else None,
            },
        }

    def read_snapshot_files(self, submission_id: str, problem_id: str | None = None) -> dict[str, Any]:
        record = self.find_submission(submission_id, problem_id=problem_id)
        if not record:
            raise CANNJudgeError(f"未在台账中找到提交 {submission_id}")
        snap_str = record.get("snapshot_dir") or ""
        if not snap_str:
            raise CANNJudgeError(f"提交 {submission_id} 未保存本地源码快照（可能是导入或关闭了快照）")
        snap_dir = Path(snap_str).resolve()
        if not snap_dir.is_dir():
            raise CANNJudgeError(f"快照目录不存在（可能已被清理）: {snap_dir}")
        meta_path = snap_dir / "snapshot.json"
        if not meta_path.is_file():
            raise CANNJudgeError(f"快照清单缺失: {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        files = []
        for entry in meta.get("files", []):
            rel = relative_path(entry["path"])
            raw_path = snap_dir / rel
            if raw_path.is_symlink():
                continue
            fpath = raw_path.resolve()
            if not fpath.is_relative_to(snap_dir) or not fpath.is_file():
                continue
            file_info: dict[str, Any] = {
                "path": rel,
                "original_path": relative_path(entry["original_path"])
                if isinstance(entry.get("original_path"), str) and entry.get("original_path").strip()
                else rel,
                "bytes": entry.get("bytes", fpath.stat().st_size),
                "sha256": entry.get("sha256", ""),
                "content": fpath.read_text(encoding="utf-8"),
            }
            if entry.get("field"):
                file_info["field"] = entry["field"]
            files.append(file_info)
        return {"submission": record, "snapshot_dir": str(snap_dir), "files": files}

    def update_score(self, problem_id: str, submission_id: str, score: float) -> dict[str, Any]:
        """Backfill numeric score on an existing history record without modifying testcase results."""
        validate_id_segment(problem_id, "problem_id")
        validate_id_segment(submission_id, "submission_id")
        with self.paths.state_lock():
            doc = self._read_problem_history(problem_id)
            for item in doc["submissions"]:
                if item.get("submission_id") == submission_id:
                    item["score"] = float(score)
                    item["updated_at"] = time.time()
                    self._write_problem_history(problem_id, doc)
                    return dict(item)
        raise CANNJudgeError(f"本地台账中未找到提交 {submission_id}")

    @staticmethod
    def _resolve_restore_root(dest_base: Path, files: list[dict[str, Any]]) -> Path:
        rels = [str(f.get("original_path") or f["path"]) for f in files]
        is_registry = any(r.startswith(("op_host/", "op_kernel/")) for r in rels)
        candidates = [dest_base, dest_base / "code", dest_base / "project", dest_base / "project" / "code"]
        if is_registry:
            matches = [
                c for c in dict.fromkeys(candidates)
                if c.is_dir() and not c.is_symlink() and (c / "op_host").is_dir() and (c / "op_kernel").is_dir()
            ]
            if len(matches) == 1:
                return matches[0]
            if (dest_base / "code").is_dir() and not (dest_base / "code").is_symlink() and not (dest_base / "op_kernel").is_dir():
                return dest_base / "code"
            return dest_base
        matches = [
            c for c in dict.fromkeys(candidates)
            if c.is_dir() and not c.is_symlink() and ((c / "main.asc").is_file() or (c / "kernel.asc").is_file())
        ]
        return matches[0] if len(matches) == 1 else dest_base

    def restore_snapshot(
        self,
        submission_id: str,
        project_dir: str | Path,
        *,
        problem_id: str | None = None,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Restore editable source files from a saved snapshot into project_dir.

        Refuses non-Pass snapshots by default unless force=True.
        """
        snap = self.read_snapshot_files(submission_id, problem_id=problem_id)
        record = snap["submission"]
        status = str(record.get("status") or "Unknown")
        if status not in PASS_STATUSES and not force:
            raise CANNJudgeError(
                f"提交 {submission_id} 状态为 '{status}'，默认仅允许从 Pass 快照恢复；如需强制恢复请加 --force"
            )
        files = snap["files"]
        if not files:
            raise CANNJudgeError(f"提交 {submission_id} 的快照目录中不含可恢复文件")

        dest_base = Path(project_dir).expanduser().resolve()
        if not dest_base.is_dir():
            raise CANNJudgeError(f"目标工程目录不存在: {project_dir}")

        target_root = self._resolve_restore_root(dest_base, files).resolve()
        if not target_root.is_relative_to(dest_base):
            raise CANNJudgeError("目标恢复目录越出工程目录")

        # Validate every destination path before writing anything
        planned: list[tuple[dict[str, Any], str, Path]] = []
        for item in files:
            rel = relative_path(str(item.get("original_path") or item["path"]))
            target = target_root / rel
            if target.is_symlink():
                raise CANNJudgeError(f"拒绝覆写符号链接目标: {rel}")
            # Reject symlinks anywhere along existing ancestor chain under target_root
            cur = target.parent
            while cur != target_root and cur != cur.parent:
                if cur.is_symlink():
                    raise CANNJudgeError(f"目标路径包含符号链接目录: {rel}")
                cur = cur.parent
            resolved_target = target.resolve(strict=False)
            if not resolved_target.is_relative_to(dest_base):
                raise CANNJudgeError(f"恢复文件路径越出工程目录: {rel}")
            planned.append((item, rel, target))

        restored_info: list[dict[str, Any]] = []
        for item, rel, target in planned:
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".omcj-restore-", dir=target.parent)
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(item["content"])
                    os.replace(tmp_path, target)
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise
            restored_info.append(
                {
                    "path": rel,
                    "destination": str(target),
                    "bytes": item["bytes"],
                    "sha256": item["sha256"],
                }
            )
        return {
            "submission": record,
            "snapshot_dir": snap["snapshot_dir"],
            "target_root": str(target_root),
            "dry_run": dry_run,
            "files": restored_info,
        }

    def diff_submissions(
        self,
        sub_id_a: str,
        sub_id_b: str,
        problem_id: str | None = None,
    ) -> dict[str, Any]:
        snap_a = self.read_snapshot_files(sub_id_a, problem_id=problem_id)
        snap_b = self.read_snapshot_files(sub_id_b, problem_id=problem_id)
        map_a = {f["path"]: f["content"] for f in snap_a["files"]}
        map_b = {f["path"]: f["content"] for f in snap_b["files"]}
        all_paths = sorted(set(map_a) | set(map_b))
        diffs = []
        for rel in all_paths:
            lines_a = map_a.get(rel, "").splitlines(keepends=True)
            lines_b = map_b.get(rel, "").splitlines(keepends=True)
            diff_lines = list(
                difflib.unified_diff(
                    lines_a,
                    lines_b,
                    fromfile=f"{sub_id_a[:8]}/{rel}",
                    tofile=f"{sub_id_b[:8]}/{rel}",
                )
            )
            diffs.append({"path": rel, "changed": bool(diff_lines), "diff": "".join(diff_lines)})
        return {
            "sub_a": snap_a["submission"],
            "sub_b": snap_b["submission"],
            "files": diffs,
            "unified_diff": "\n".join(d["diff"] for d in diffs if d["changed"]),
        }

    def compare_ab(
        self,
        sub_id_a: str,
        sub_id_b: str,
        *,
        problem_id: str | None = None,
        rank_testcases: list[dict[str, Any]] | None = None,
        total_cases_override: int | None = None,
    ) -> dict[str, Any]:
        """Single-variable A/B attribution comparing submission B (candidate) vs A (baseline)."""
        rec_a = self.find_submission(sub_id_a, problem_id=problem_id)
        if not rec_a:
            raise CANNJudgeError(f"未在台账中找到基线提交 {sub_id_a}")
        pid = problem_id or rec_a.get("problem_id")
        rec_b = self.find_submission(sub_id_b, problem_id=pid)
        if not rec_b:
            raise CANNJudgeError(f"未在台账中找到候选提交 {sub_id_b}")

        cases_a = {c["idx"]: c for c in rec_a.get("cases") or [] if isinstance(c.get("idx"), int)}
        cases_b = {c["idx"]: c for c in rec_b.get("cases") or [] if isinstance(c.get("idx"), int)}

        def _snap_tbests(snap_src: Any) -> list[float | None]:
            if isinstance(snap_src, dict) and isinstance(snap_src.get("testcases_tbest"), list) and snap_src["testcases_tbest"]:
                return [
                    float(v) if isinstance(v, (int, float)) else None
                    for v in snap_src["testcases_tbest"]
                ]
            return []

        tbest_list: list[float | None] = []
        if rank_testcases:
            tbest_list = [
                float(tc["tbest"]) if isinstance(tc, dict) and isinstance(tc.get("tbest"), (int, float)) else None
                for tc in rank_testcases
            ]
        else:
            for snap_src in (rec_b.get("rank_after"), rec_b.get("rank_before"), rec_a.get("rank_after")):
                cand = _snap_tbests(snap_src)
                if cand:
                    tbest_list = cand
                    break

        # Historical TBest active when score_a / score_b were recorded (avoids fake hidden delta when B breaks a public TBest)
        tbest_a_hist = _snap_tbests(rec_a.get("rank_after")) or _snap_tbests(rec_b.get("rank_before")) or tbest_list
        tbest_b_hist = _snap_tbests(rec_b.get("rank_after")) or tbest_list

        snap_total_tc = 0
        for snap_src in (rec_b.get("rank_after"), rec_b.get("rank_before"), rec_a.get("rank_after")):
            if isinstance(snap_src, dict) and isinstance(snap_src.get("total_testcase_count"), int):
                snap_total_tc = max(snap_total_tc, snap_src["total_testcase_count"])

        all_indices = sorted(set(cases_a) | set(cases_b))
        visible_indices = [
            idx
            for idx in all_indices
            if (cases_a.get(idx, {}).get("status") != "Hidden" and cases_b.get(idx, {}).get("status") != "Hidden")
        ]
        n_total = max(
            int(total_cases_override or 0),
            snap_total_tc,
            len(tbest_list),
            int(rec_a.get("total_cases") or 0),
            int(rec_b.get("total_cases") or 0),
            len(all_indices),
        )
        per_case_max = (100.0 / float(n_total)) if n_total > 0 else 0.0

        case_diffs: list[dict[str, Any]] = []
        pub_score_a_same = 0.0
        pub_score_b_same = 0.0
        pub_same_complete = bool(visible_indices) and n_total > 0
        pub_score_a_hist = 0.0
        pub_score_b_hist = 0.0
        pub_a_hist_complete = bool(visible_indices) and n_total > 0
        pub_b_hist_complete = bool(visible_indices) and n_total > 0
        public_tbest_broken_cases: list[int] = []

        before_tbests = _snap_tbests(rec_b.get("rank_before") or rec_a.get("rank_after"))

        for idx in visible_indices:
            ca = cases_a.get(idx) or {}
            cb = cases_b.get(idx) or {}
            ta = float(ca["time"]) if ca.get("status") in PASS_STATUSES and isinstance(ca.get("time"), (int, float)) else None
            tb = float(cb["time"]) if cb.get("status") in PASS_STATUSES and isinstance(cb.get("time"), (int, float)) else None
            tbest = tbest_list[idx - 1] if idx - 1 < len(tbest_list) else None
            tbest_a = tbest_a_hist[idx - 1] if idx - 1 < len(tbest_a_hist) else None
            tbest_b = tbest_b_hist[idx - 1] if idx - 1 < len(tbest_b_hist) else None
            tb_before = before_tbests[idx - 1] if idx - 1 < len(before_tbests) else None

            delta_t = round(tb - ta, 4) if (ta is not None and tb is not None) else None
            delta_pct = round((tb - ta) / ta * 100.0, 2) if (ta is not None and tb is not None and ta > 0) else None

            pts_a = None
            pts_b = None
            delta_pts = None
            if tbest is not None and tbest > 0 and per_case_max > 0:
                if ta is not None and ta > 0:
                    pts_a = round(per_case_max * min(1.0, tbest / ta), 4)
                    pub_score_a_same += pts_a
                else:
                    pub_same_complete = False
                if tb is not None and tb > 0:
                    pts_b = round(per_case_max * min(1.0, tbest / tb), 4)
                    pub_score_b_same += pts_b
                else:
                    pub_same_complete = False
                if pts_a is not None and pts_b is not None:
                    delta_pts = round(pts_b - pts_a, 4)
            else:
                pub_same_complete = False

            if tbest_a is not None and tbest_a > 0 and per_case_max > 0 and ta is not None and ta > 0:
                pub_score_a_hist += round(per_case_max * min(1.0, tbest_a / ta), 4)
            else:
                pub_a_hist_complete = False

            if tbest_b is not None and tbest_b > 0 and per_case_max > 0 and tb is not None and tb > 0:
                pub_score_b_hist += round(per_case_max * min(1.0, tbest_b / tb), 4)
            else:
                pub_b_hist_complete = False

            broke_pub = False
            if tb is not None and tb_before is not None and tb < tb_before - 1e-6:
                broke_pub = True
                public_tbest_broken_cases.append(idx)

            case_diffs.append(
                {
                    "idx": idx,
                    "tbest": tbest,
                    "time_a": ta,
                    "time_b": tb,
                    "delta_time": delta_t,
                    "delta_pct": delta_pct,
                    "pts_a": pts_a,
                    "pts_b": pts_b,
                    "delta_pts": delta_pts,
                    "broke_public_tbest": broke_pub,
                }
            )

        score_a = float(rec_a["score"]) if isinstance(rec_a.get("score"), (int, float)) else None
        score_b = float(rec_b["score"]) if isinstance(rec_b.get("score"), (int, float)) else None
        delta_total = round(score_b - score_a, 4) if (score_a is not None and score_b is not None) else None

        pub_a_val = round(pub_score_a_hist, 4) if pub_a_hist_complete else (round(pub_score_a_same, 4) if pub_same_complete else None)
        pub_b_val = round(pub_score_b_hist, 4) if pub_b_hist_complete else (round(pub_score_b_same, 4) if pub_same_complete else None)
        delta_pub = round(pub_b_val - pub_a_val, 4) if (pub_a_val is not None and pub_b_val is not None) else None
        pub_a_same_val = round(pub_score_a_same, 4) if pub_same_complete else None
        pub_b_same_val = round(pub_score_b_same, 4) if pub_same_complete else None
        delta_pub_same = round(pub_b_same_val - pub_a_same_val, 4) if (pub_a_same_val is not None and pub_b_same_val is not None) else None
        hid_a_val = round(score_a - pub_a_val, 4) if (score_a is not None and pub_a_val is not None) else None
        hid_b_val = round(score_b - pub_b_val, 4) if (score_b is not None and pub_b_val is not None) else None
        delta_hid = round(hid_b_val - hid_a_val, 4) if (hid_a_val is not None and hid_b_val is not None) else None

        rival_before_snap = rec_b.get("rank_before") or rec_a.get("rank_after")
        rival_after_snap = rec_b.get("rank_after")
        rival_deltas: list[dict[str, Any]] = []
        rivals_dropped_same_sub: list[dict[str, Any]] = []
        if isinstance(rival_before_snap, dict) and isinstance(rival_after_snap, dict):
            rows_before = rival_before_snap.get("top") or []
            rows_after = rival_after_snap.get("top") or []
            own_uid = str(rec_b.get("user_id") or "")
            own_sub_b = str(rec_b.get("submission_id") or "")
            own_team = str(rival_after_snap.get("own_team") or rival_before_snap.get("own_team") or "").strip().lower()

            def _rival_key(r: dict[str, Any]) -> str:
                tname = str(r.get("team_name") or "").strip().lower()
                if tname:
                    return f"team:{tname}"
                uid = str(r.get("user_id") or "").strip()
                if uid:
                    return f"user:{uid}"
                return f"nick:{str(r.get('nickname') or '').strip().lower()}"

            before_by_key = {_rival_key(r): r for r in rows_before if isinstance(r, dict)}
            for ra in rows_after:
                if not isinstance(ra, dict):
                    continue
                if own_uid and str(ra.get("user_id") or "") == own_uid:
                    continue
                if own_sub_b and str(ra.get("submission_id") or "") == own_sub_b:
                    continue
                if own_team and str(ra.get("team_name") or "").strip().lower() == own_team:
                    continue
                key = _rival_key(ra)
                rb = before_by_key.get(key)
                if not rb:
                    continue
                sb = rb.get("score")
                sa = ra.get("score")
                if not isinstance(sb, (int, float)) or not isinstance(sa, (int, float)):
                    continue
                d_sc = round(float(sa) - float(sb), 4)
                same_sub = bool(rb.get("submission_id") and rb.get("submission_id") == ra.get("submission_id"))
                tbest_hit = same_sub and d_sc < -1e-4
                item = {
                    "label": str(ra.get("team_name") or ra.get("nickname") or ra.get("user_id") or "-"),
                    "rank_before": rb.get("rank"),
                    "rank_after": ra.get("rank"),
                    "score_before": float(sb),
                    "score_after": float(sa),
                    "delta_score": d_sc,
                    "same_submission": same_sub,
                    "tbest_hit": tbest_hit,
                }
                rival_deltas.append(item)
                if tbest_hit:
                    rivals_dropped_same_sub.append(item)

        hidden_tbest_signal = None
        if rivals_dropped_same_sub:
            if not public_tbest_broken_cases:
                hidden_tbest_signal = (
                    f"确认刷新至少 1 个隐藏点全局 TBest：{len(rivals_dropped_same_sub)} 位对手在提交未变的情况下同步掉分，"
                    f"且未刷新任何公开点 TBest"
                )
            else:
                hidden_tbest_signal = (
                    f"{len(rivals_dropped_same_sub)} 位对手在提交未变的情况下同步掉分"
                    f"（公开点 TBest 刷新: {','.join(f'#{i}' for i in public_tbest_broken_cases)}；可能同时刷新了隐藏点 TBest）"
                )

        code_summary: dict[str, Any] | None = None
        try:
            diff_res = self.diff_submissions(sub_id_a, sub_id_b, problem_id=pid)
            changed_files: list[dict[str, Any]] = []
            total_add = 0
            total_del = 0
            for f in diff_res["files"]:
                if not f["changed"]:
                    continue
                adds = sum(
                    1
                    for ln in f["diff"].splitlines()
                    if ln.startswith("+") and not ln.startswith("+++")
                )
                dels = sum(
                    1
                    for ln in f["diff"].splitlines()
                    if ln.startswith("-") and not ln.startswith("---")
                )
                total_add += adds
                total_del += dels
                changed_files.append({"path": f["path"], "added": adds, "removed": dels})
            code_summary = {
                "changed_files": changed_files,
                "total_added": total_add,
                "total_removed": total_del,
            }
        except CANNJudgeError:
            code_summary = None

        return {
            "problem_id": pid,
            "n_total": n_total,
            "visible_cases": len(visible_indices),
            "hidden_cases": max(0, n_total - len(visible_indices)),
            "sub_a": {
                "submission_id": rec_a["submission_id"],
                "note": rec_a.get("note") or "",
                "status": rec_a.get("status") or "",
                "score": score_a,
                "visible_total_time": rec_a.get("visible_total_time"),
            },
            "sub_b": {
                "submission_id": rec_b["submission_id"],
                "note": rec_b.get("note") or "",
                "status": rec_b.get("status") or "",
                "score": score_b,
                "visible_total_time": rec_b.get("visible_total_time"),
            },
            "score_delta": {
                "delta_total": delta_total,
                "pub_a": pub_a_val,
                "pub_b": pub_b_val,
                "delta_pub": delta_pub,
                "pub_a_same_tbest": pub_a_same_val,
                "pub_b_same_tbest": pub_b_same_val,
                "delta_pub_same_tbest": delta_pub_same,
                "hid_a": hid_a_val,
                "hid_b": hid_b_val,
                "delta_hid": delta_hid,
                "public_tbest_broken_cases": public_tbest_broken_cases,
            },
            "cases": case_diffs,
            "rival_deltas": rival_deltas,
            "hidden_tbest_signal": hidden_tbest_signal,
            "code_summary": code_summary,
        }
