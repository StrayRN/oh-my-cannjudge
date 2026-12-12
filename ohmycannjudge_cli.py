#!/usr/bin/env python3
"""oh-my-cannjudge CLI & SDK entry point.

Features:
  - Multi-account pool with pinned / auto-rotate / disabled (hard-lock) policies
  - 183s per-account submission cooldown timer with --wait-cd auto-wait
  - Dual project support (npu_kernel_dev & traditional registry) with dry-run & safety checks
  - Post-submit PB detection and automatic ranking delta refresh
  - Per-testcase Top-K best submissions ranking, dominance summary, Virtual Oracle & snapshot diff
  - Full leaderboard pull (rank --all) highlighting all own accounts
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

# Ensure local package directory is importable regardless of cwd
_ROOT_DIR = str(Path(__file__).resolve().parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from omcj.accounts import AccountManager, AccountState, CooldownBlockedError, DEFAULT_COOLDOWN_SECONDS
from omcj.client import CANNJudgeClient, CANNJudgeError, TERMINAL_STATUSES, save_captcha_svg
from omcj.formatters import (
    extract_rank_row,
    format_duration,
    format_score,
    print_ab_report,
    print_accounts_overview,
    print_elf_report,
    print_history_list,
    print_per_case_best,
    print_rankings,
    print_submission_result,
)
from omcj.history import HistoryStore, PASS_STATUSES, extract_payload_files, summarize_files
from omcj.paths import ENV_ACCOUNT
from omcj.profiling import run_elf_audit

__all__ = [
    "AccountManager",
    "AccountState",
    "CANNJudgeClient",
    "CANNJudgeError",
    "CooldownBlockedError",
    "DEFAULT_COOLDOWN_SECONDS",
    "HistoryStore",
    "main",
    "print_rankings",
    "print_submission_result",
    "save_captcha_svg",
]


def _resolve_problem_selector(client: CANNJudgeClient, args: argparse.Namespace) -> tuple[str, dict[str, Any] | None]:
    if getattr(args, "problem_url", None):
        meta = client.resolve_problem(args.problem_url)
        return meta["_id"], meta
    if getattr(args, "problem_id", None):
        return args.problem_id, None
    raise CANNJudgeError("请提供 --problem-url 或 --problem-id")


def _export_rankings(path_str: str, payload: dict[str, Any]) -> None:
    dest = Path(path_str).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.suffix.lower() == ".csv":
        rows = payload.get("rows", [])
        testcases = payload.get("testcases") or []
        n_cases = max(
            [len(testcases)] + [len(r.get("result") or []) for r in rows],
            default=0,
        )
        fieldnames = ["rank", "user_id", "nickname", "team_name", "score", "status", "create_time", "submission_id"]
        fieldnames.extend(f"case_{i}" for i in range(1, n_cases + 1))
        with dest.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for idx, r in enumerate(rows, start=1):
                ex = extract_rank_row(r, idx)
                row_out = {
                    "rank": ex["rank"],
                    "user_id": ex["user_id"],
                    "nickname": ex["nickname"],
                    "team_name": ex["team_name"],
                    "score": ex["score"],
                    "status": ex["status"],
                    "create_time": ex["create_time"],
                    "submission_id": ex["submission_id"],
                }
                for c_idx in range(1, n_cases + 1):
                    res_list = ex["result"]
                    tval = res_list[c_idx - 1].get("time") if c_idx - 1 < len(res_list) else None
                    row_out[f"case_{c_idx}"] = "" if tval is None else tval
                writer.writerow(row_out)
    else:
        dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _get_effective_account_arg(args: argparse.Namespace) -> str | None:
    return getattr(args, "account_alias", None) or os.environ.get(ENV_ACCOUNT) or None


def _cmd_login(args: argparse.Namespace, manager: AccountManager) -> int:
    login_account = args.login_account
    if not login_account:
        if not sys.stdin.isatty():
            raise CANNJudgeError("请在自己的交互终端运行 login，或传入 --account")
        login_account = input("CANNJudge 账号（邮箱或手机号）: ").strip()
    if not login_account:
        raise CANNJudgeError("账号不能为空")

    client = CANNJudgeClient()
    if args.password:
        print("提示: 建议省略 --password，在终端隐藏输入，避免密码进入命令历史", file=sys.stderr)
        user_info = client.login(
            login_account,
            args.password,
            login_type=args.login_type,
            captcha_id=args.captcha_id,
            captcha_code=args.captcha_code,
        )
    else:
        if args.captcha_id or args.captcha_code:
            raise CANNJudgeError("隐藏密码登录请使用 --captcha 自动获取验证码")
        user_info = client.login_interactive(
            login_account,
            captcha=args.captcha,
            login_type=args.login_type,
            captcha_display=args.captcha_display,
        )

    alias = args.alias or manager.suggest_alias(login_account, user_info)
    state = manager.register_login(alias, client, login_account, note=args.note)
    if args.pin:
        state = manager.pin(alias)

    print("登录成功")
    print(f"账号别名: {state.alias}")
    print(f"用户ID: {state.user_id}" + (f" ({state.nickname})" if state.nickname else ""))
    print(f"当前策略: {state.policy_label}")
    print(f"会话已保存于 {manager.paths.session_file(state.alias)}，后续命令将按调度策略自动复用")
    return 0


def _cmd_logout(args: argparse.Namespace, manager: AccountManager) -> int:
    if args.all:
        count = manager.logout_all()
        print(f"已清除全部 {count} 个本机登录会话")
        return 0
    alias = args.alias or _get_effective_account_arg(args)
    if not alias:
        states = manager.list_accounts()
        if len(states) == 1:
            alias = states[0].alias
        elif not states:
            print("当前没有已保存的本机登录会话")
            return 0
        else:
            raise CANNJudgeError("存在多个账号，请指定 --alias <别名> 或 --all")
    manager.remove(alias)
    print(f"已清除账号 '{alias}' 的本机登录会话")
    return 0


def _cmd_account(args: argparse.Namespace, manager: AccountManager) -> int:
    action = args.account_action
    if action in (None, "list", "status"):
        overview = manager.get_pool_overview()
        if getattr(args, "as_json", False):
            print(json.dumps(overview, ensure_ascii=False, indent=2))
        else:
            print_accounts_overview(overview)
        return 0
    if action == "pin":
        state = manager.pin(args.alias)
        print(f"已固定使用账号 '{state.alias}'（策略: PINNED）")
        return 0
    if action == "unpin":
        manager.set_mode_auto()
        print("已解除固定，切换为自动轮换模式（策略: AUTO）")
        return 0
    if action == "disable":
        state, unpinned = manager.disable(args.alias)
        extra = "（并已自动解除固定切回自动轮换）" if unpinned else ""
        print(f"已禁用账号 '{state.alias}'（策略: DISABLED，不会参与轮换且禁止提交）{extra}")
        return 0
    if action == "enable":
        state = manager.enable(args.alias)
        print(f"已重新启用账号 '{state.alias}'（策略: {state.policy_label}）")
        return 0
    if action == "note":
        state = manager.set_note(args.alias, args.note)
        print(f"已更新账号 '{state.alias}' 备注: {state.note}")
        return 0
    if action == "cooldown":
        if args.reset:
            state = manager.set_manual_cooldown(args.alias, None)
            print(f"已清零账号 '{state.alias}' 的本地冷却计时（状态: READY）")
        elif args.set_seconds is not None:
            state = manager.set_manual_cooldown(args.alias, args.set_seconds)
            print(f"已校准账号 '{state.alias}' 冷却剩余时间: {format_duration(state.cooldown_remaining)}")
        else:
            state = manager.get_account(args.alias)
            print(f"账号 '{state.alias}' 当前冷却状态: {format_duration(state.cooldown_remaining)}")
        return 0
    if action == "config":
        changed = False
        if args.cooldown is not None:
            secs = manager.set_cooldown_seconds(args.cooldown)
            print(f"全局提交冷却 CD 已更新为 {secs} 秒")
            changed = True
        if args.team is not None:
            tname = manager.set_default_team(args.team)
            if tname:
                print(f"默认己方队伍名已更新为: {tname}")
            else:
                print("已清除默认己方队伍名")
            changed = True
        if not changed:
            print(json.dumps(manager.get_config_summary(), ensure_ascii=False, indent=2))
        return 0
    raise CANNJudgeError(f"未知 account 子命令: {action}")


def _cmd_info(args: argparse.Namespace, manager: AccountManager) -> int:
    acc = manager.select_for_read(_get_effective_account_arg(args), require_login=False)
    client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
    problem_id, meta = _resolve_problem_selector(client, args)
    problem = meta if meta and meta.get("desc") is not None else client.get_problem(problem_id)
    print(json.dumps(problem, ensure_ascii=False, indent=2))
    return 0


def _cmd_download(args: argparse.Namespace, manager: AccountManager) -> int:
    acc = manager.select_for_read(_get_effective_account_arg(args), require_login=False)
    client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
    problem_id, _ = _resolve_problem_selector(client, args)
    print(f"下载题目 {problem_id} 的工程模板...")
    extract_dir = client.download_package(problem_id, args.output, include_metadata=True, problem_url=args.problem_url)
    if acc:
        client.save_session()
    print(f"工程已解压到: {extract_dir}")
    return 0


def _wait_for_cooldown(manager: AccountManager, explicit_alias: str | None) -> AccountState:
    while True:
        try:
            return manager.select_for_submit(explicit_alias)
        except CooldownBlockedError as exc:
            wait_s = exc.wait_seconds
            ready_clock = datetime.fromtimestamp(exc.next_account.ready_at).strftime("%H:%M:%S")
            print(
                f"冷却等待中 -> 目标账号 '{exc.next_account.alias}'，剩余 {int(wait_s + 0.999)}s（预计 {ready_clock} 就绪）...",
                flush=True,
            )
            step = min(5.0, max(0.2, wait_s))
            time.sleep(step)


def _compact_rank_snapshot(
    page_data: dict[str, Any] | None,
    rows: list[dict[str, Any]],
    *,
    own_team: str | None = None,
    top_n: int = 10,
) -> dict[str, Any]:
    """Capture lightweight Top-N leaderboard + testcase tbest snapshot for A/B rival attribution."""
    top_items: list[dict[str, Any]] = []
    for idx, row in enumerate(rows[:top_n], start=1):
        ex = extract_rank_row(row, idx)
        top_items.append(
            {
                "rank": ex.get("rank"),
                "user_id": ex.get("user_id") or "",
                "nickname": ex.get("nickname") or "",
                "team_name": ex.get("team_name") or "",
                "score": ex.get("score"),
                "submission_id": ex.get("submission_id") or "",
            }
        )
    tcs = (page_data or {}).get("testcases") or []
    tbests = [
        float(tc["tbest"]) if isinstance(tc, dict) and isinstance(tc.get("tbest"), (int, float)) else None
        for tc in tcs
    ]
    total_tc = int((page_data or {}).get("total_testcase_count") or len(tcs))
    return {
        "captured_at": time.time(),
        "own_team": (own_team or "").strip(),
        "total_testcase_count": total_tc,
        "testcases_tbest": tbests,
        "top": top_items,
    }


def _fetch_rank_snapshot(
    client: CANNJudgeClient,
    problem_id: str,
    user_id: str,
    *,
    team_name: str | None = None,
    submission_id: str | None = None,
) -> tuple[float | None, dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch ranking snapshot and return (matched_submission_score, me_rank, top1_rank, compact_top_snap)."""
    try:
        page_data, rows, complete = client.fetch_rankings_bundle(problem_id, limit=100, fetch_all=False)
        top1 = rows[0] if rows and rows[0].get("rank") == 1 else None
        matched_sub_row = None
        if submission_id:
            for row in rows:
                ex_row = extract_rank_row(row)
                if ex_row.get("submission_id") == submission_id:
                    matched_sub_row = ex_row
                    break

        me = None
        if team_name:
            me = client.find_team_ranking(
                problem_id,
                team_name,
                exact=False,
                prefetched_rows=rows,
                prefetched_complete=complete,
            )
        if me is None and user_id:
            me = client.find_user_ranking(
                problem_id,
                user_id=user_id,
                prefetched_rows=rows,
                prefetched_complete=complete,
            )
        me_ex = extract_rank_row(me) if me else None
        top1_ex = extract_rank_row(top1, 1) if top1 else None

        score_val = None
        if submission_id:
            if matched_sub_row and isinstance(matched_sub_row.get("score"), (int, float)):
                score_val = float(matched_sub_row["score"])
            elif me_ex and me_ex.get("submission_id") == submission_id and isinstance(me_ex.get("score"), (int, float)):
                score_val = float(me_ex["score"])
        compact = _compact_rank_snapshot(page_data, rows, own_team=team_name)
        return score_val, me_ex, top1_ex, compact
    except Exception:
        return None, None, None, None


def _run_optional_elf_gate(args: argparse.Namespace) -> dict[str, Any] | None:
    raw_gate = getattr(args, "elf_gate", None)
    if raw_gate is None:
        return None
    proj = Path(args.project_dir).expanduser().resolve()
    if raw_gate == "__AUTO__":
        # Try project_dir first; if none found and parent has build/, also inspect parent
        try:
            return run_elf_audit(proj, source_dir=proj)
        except CANNJudgeError:
            if proj.name == "project" and proj.parent.is_dir():
                return run_elf_audit(proj.parent, source_dir=proj)
            raise
    return run_elf_audit(raw_gate, source_dir=proj)


def _cmd_submit(args: argparse.Namespace, manager: AccountManager, history: HistoryStore) -> int:
    explicit_alias = _get_effective_account_arg(args)
    elf_report = _run_optional_elf_gate(args)
    elf_blocked = bool(elf_report and elf_report["status"] in ("FAIL", "STALE") and not args.force_elf)

    if args.dry_run:
        target, wait_secs, status_label = manager.preview_submit_target(explicit_alias)
        read_acc = target or manager.select_for_read(explicit_alias, require_login=False)
        client = manager.get_client(read_acc.alias) if read_acc else CANNJudgeClient()
        problem_id, meta = _resolve_problem_selector(client, args)
        payload = client.prepare_submission(problem_id, args.project_dir, args.project_type)
        files = extract_payload_files(payload)
        size_warnings = payload.get("_size_warnings") or []
        out = {
            "problemId": problem_id,
            "projectType": payload.get("_project_type", args.project_type),
            "targetAccount": target.alias if target else None,
            "targetUserId": target.user_id if target else None,
            "cooldownStatus": status_label,
            "cooldownRemainingSeconds": round(wait_secs, 1),
            "note": args.note or "",
            "files": summarize_files(files),
            "warnings": size_warnings,
        }
        if elf_report is not None:
            out["elfGate"] = elf_report
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1 if elf_blocked else 0

    if elf_report is not None:
        print_elf_report(elf_report)
        if elf_blocked:
            if elf_report["status"] == "STALE":
                raise CANNJudgeError(
                    "提交前 ELF 静态检查发现过期编译产物（STALE，源码新于 .o，已拦截以避免消耗 183s 冷却时间；"
                    "请重新编译或附加 --force-elf）"
                )
            raise CANNJudgeError("提交前 ELF 静态检查未通过（已拦截，避免消耗 183s 冷却时间；如需强制提交请附加 --force-elf）")

    if args.wait_cd:
        chosen = _wait_for_cooldown(manager, explicit_alias)
    else:
        chosen = manager.select_for_submit(explicit_alias)

    client = manager.get_client(chosen.alias)
    problem_id, meta = _resolve_problem_selector(client, args)
    problem_title = (meta or {}).get("title") or (meta or {}).get("name") or ""
    payload = client.prepare_submission(problem_id, args.project_dir, args.project_type)
    for warn_msg in payload.get("_size_warnings") or []:
        print(f"警告: {warn_msg}", file=sys.stderr)

    track_team = (args.team or "").strip() or manager.get_default_team() or None
    before_rank = None
    before_top_snap = None
    if not args.no_rank:
        if args.no_wait:
            # Lightweight single 10-row page only (avoids 100-row/cross-page lookup on fire-and-forget --no-wait)
            try:
                top_page = client.get_ranking_page(problem_id, page=1, size=10)
                before_top_snap = _compact_rank_snapshot(
                    top_page,
                    list(top_page.get("rows") or []),
                    own_team=track_team,
                )
            except Exception:
                before_top_snap = None
        else:
            _, before_rank, _, before_top_snap = _fetch_rank_snapshot(
                client, problem_id, chosen.user_id, team_name=track_team
            )

    print(f"使用账号 '{chosen.alias}' ({chosen.nickname or chosen.user_id}) 提交代码到题目 {problem_id}...")
    try:
        submission_id = client.submit_payload(payload)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429:
            retry_after: float | None = None
            try:
                body = exc.response.json()
                if isinstance(body, dict):
                    raw_ra = body.get("data", {}).get("retry_after_seconds") if isinstance(body.get("data"), dict) else None
                    if raw_ra is None:
                        raw_ra = body.get("retry_after_seconds")
                    if isinstance(raw_ra, (int, float)) and not isinstance(raw_ra, bool) and raw_ra > 0:
                        retry_after = min(86400.0, float(raw_ra))
            except Exception:
                retry_after = None
            cd_secs = manager.get_config_summary()["cooldown_seconds"]
            calib_secs = retry_after if retry_after is not None else float(cd_secs)
            manager.set_manual_cooldown(chosen.alias, calib_secs)
            overview = manager.get_pool_overview()
            other_ready = [
                a["alias"]
                for a in overview.get("accounts", [])
                if a["alias"] != chosen.alias
                and a["enabled"]
                and a["session_valid"]
                and a["cooldown_remaining"] <= 0
            ]
            calib_desc = (
                f"{int(calib_secs + 0.999)}s（依据服务端 retry_after_seconds）"
                if retry_after is not None
                else f"{cd_secs}s"
            )
            msg = (
                f"平台返回 HTTP 429：账号 '{chosen.alias}' 处于服务端冷却期（可能曾从官网或外部提交）；"
                f"已自动校准本地冷却为 {calib_desc}，未自动重试"
            )
            if other_ready:
                msg += f"。当前另有就绪账号: {', '.join(other_ready)}，可用 -a {other_ready[0]} 切换提交（或在自动轮换模式下重新执行）"
            else:
                msg += f"。可用 account cooldown {chosen.alias} --set <秒数> 微调，或追加 --wait-cd 等待冷却结束"
            raise CANNJudgeError(msg) from None
        raise
    submitted_at = time.time()
    # Start 183s cooldown timer immediately upon acceptance
    updated_acc = manager.record_submit(chosen.alias, submission_id, problem_id, submitted_at=submitted_at)
    record = history.record_submission(
        problem_id=problem_id,
        submission_id=submission_id,
        account_alias=chosen.alias,
        user_id=chosen.user_id,
        problem_title=problem_title,
        problem_url=args.problem_url or "",
        note=args.note or "",
        project_dir=args.project_dir,
        project_type=payload.get("_project_type", ""),
        payload=payload,
        save_code_snapshot=not args.no_snapshot,
        submitted_at=submitted_at,
        rank_before=before_top_snap,
    )
    print(f"提交成功，Submission ID: {submission_id}")
    print(f"账号 '{chosen.alias}' 已进入 {updated_acc.cooldown_seconds}s 冷却计时")
    if record.get("snapshot_dir"):
        print(f"源码快照已保存: {record['snapshot_dir']}")

    if not args.no_wait:
        print("\n等待评测结果...")
        result = client.wait_for_result(submission_id, max_wait=args.max_wait)
        is_terminal = result.get("status") in TERMINAL_STATUSES
        rank_summary = None
        after_top_snap = None
        after_score = result.get("score")
        if not args.no_rank and is_terminal:
            ranked_score, after_rank, top1_rank, after_top_snap = _fetch_rank_snapshot(
                client,
                problem_id,
                chosen.user_id,
                team_name=track_team,
                submission_id=submission_id,
            )
            if after_score is None and ranked_score is not None:
                after_score = ranked_score
            rank_summary = {
                "alias": chosen.alias,
                "before": before_rank,
                "after": after_rank,
                "top1": top1_rank,
            }
        _, pb_gains = history.update_from_result(
            problem_id,
            submission_id,
            result,
            account_alias=chosen.alias,
            user_id=chosen.user_id,
            problem_title=problem_title,
            score=after_score,
            rank_after=after_top_snap,
        )
        print_submission_result(result, pb_gains=pb_gains, rank_summary=rank_summary)
        if not is_terminal:
            print(f"\n提示: 评测在 {args.max_wait}s 内尚未完成（当前状态: {result.get('status') or 'Pending'}），可稍后查询并同步分数:")
            print(f"  python3 ohmycannjudge_cli.py query --submission-id {submission_id}")
            print(f"  python3 ohmycannjudge_cli.py history sync --problem-id {problem_id}")

    try:
        client.save_session()
    except (OSError, ValueError):
        pass
    return 0


def _cmd_query(args: argparse.Namespace, manager: AccountManager, history: HistoryStore) -> int:
    existing = history.find_submission(args.submission_id)
    preferred_alias = _get_effective_account_arg(args) or (existing.get("account_alias") if existing else None)
    acc = manager.select_for_read(preferred_alias, require_login=True)
    client = manager.get_client(acc.alias)
    result = client.get_submission(args.submission_id)

    problem_id = None
    problem_title = ""
    if args.problem_url or args.problem_id:
        problem_id, meta = _resolve_problem_selector(client, args)
        problem_title = (meta or {}).get("title") or (meta or {}).get("name") or ""
    elif existing:
        problem_id = existing.get("problem_id")
        problem_title = existing.get("problem_title") or ""
    else:
        problem_id = result.get("problem_id") or result.get("problemId")

    pb_gains = None
    rank_summary = None
    after_score = result.get("score")
    if problem_id:
        pid = str(problem_id)
        after_top_snap = None
        if not getattr(args, "no_rank", False) and result.get("status") in PASS_STATUSES:
            track_team = manager.get_default_team() or None
            ranked_score, after_rank, top1_rank, after_top_snap = _fetch_rank_snapshot(
                client,
                pid,
                acc.user_id,
                team_name=track_team,
                submission_id=args.submission_id,
            )
            if after_score is None and ranked_score is not None:
                after_score = ranked_score
            if after_rank or top1_rank:
                rank_summary = {
                    "alias": acc.alias,
                    "before": None,
                    "after": after_rank,
                    "top1": top1_rank,
                }
        _, pb_gains = history.update_from_result(
            pid,
            args.submission_id,
            result,
            account_alias=acc.alias,
            user_id=acc.user_id,
            problem_title=problem_title,
            note=args.note,
            score=after_score,
            rank_after=after_top_snap,
        )
    print_submission_result(result, pb_gains=pb_gains, rank_summary=rank_summary)
    return 0


def _cmd_rank(args: argparse.Namespace, manager: AccountManager) -> int:
    explicit_alias = _get_effective_account_arg(args)
    acc = manager.select_for_read(explicit_alias, require_login=bool(args.me and not manager.list_accounts()))
    if args.me and acc is None:
        raise CANNJudgeError("使用 --me 查看己方排名时请先登录至少一个账号")
    if not args.fetch_all and args.limit < 1:
        raise CANNJudgeError("--limit 必须大于等于 1")

    client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
    problem_id, meta = _resolve_problem_selector(client, args)
    problem_title = (meta or {}).get("title") or (meta or {}).get("name")

    own_map = manager.get_own_user_map()
    default_team = manager.get_default_team()
    page_data, rows, complete = client.fetch_rankings_bundle(
        problem_id,
        limit=args.limit,
        fetch_all=args.fetch_all,
    )

    own_rows: list[tuple[AccountState, dict[str, Any]]] = []
    if own_map:
        target_states = [acc] if (explicit_alias and acc) else list(own_map.values())
        for st in target_states:
            found = client.find_user_ranking(
                problem_id,
                user_id=st.user_id,
                prefetched_rows=rows,
                prefetched_complete=True,
            )
            if found is None and args.me and not complete:
                found = client.find_user_ranking(
                    problem_id,
                    user_id=st.user_id,
                    prefetched_rows=rows,
                    prefetched_complete=complete,
                )
            if found is not None:
                own_rows.append((st, found))
        own_rows.sort(key=lambda pair: int(pair[1].get("rank") or 10**9))

    matched_teams: list[dict[str, Any]] = []
    target_team = None
    if args.team:
        matched_teams = client.find_team_rankings(
            problem_id,
            args.team,
            exact=args.exact_team,
            prefetched_rows=rows,
            prefetched_complete=complete,
        )
        target_team = matched_teams[0] if matched_teams else None

    own_team_row = None
    if default_team and not args.team and (args.me or not own_rows):
        own_team_row = client.find_team_ranking(
            problem_id,
            default_team,
            exact=False,
            prefetched_rows=rows,
            prefetched_complete=complete if args.me else True,
        )

    me_row = own_rows[0][1] if own_rows else own_team_row
    top1_row = rows[0] if rows and rows[0].get("rank") == 1 else None
    if top1_row is None and (args.me or args.team or args.cases or own_rows or own_team_row):
        first_page = client.get_ranking_page(problem_id, page=1, size=1)
        if first_page.get("rows"):
            top1_row = first_page["rows"][0]

    top1_score = top1_row.get("score") if top1_row else None
    focus_row = target_team or me_row
    top1_gap = None
    if focus_row and isinstance(focus_row.get("score"), (int, float)) and isinstance(top1_score, (int, float)):
        top1_gap = round(focus_row["score"] - top1_score, 4)

    out_obj = {
        "problem_id": problem_id,
        "problem_title": problem_title,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "fetched_all": bool(args.fetch_all),
        "total": page_data.get("total", len(rows)),
        "pages": page_data.get("pages", 1),
        "current": page_data.get("current", 1),
        "size": page_data.get("size", len(rows)),
        "total_testcase_count": page_data.get("total_testcase_count", len(page_data.get("testcases") or [])),
        "testcases": page_data.get("testcases") or [],
        "rows": rows,
        "me": me_row,
        "default_team": default_team,
        "own_team": own_team_row,
        "own_accounts": [{"alias": st.alias, "row": r} for st, r in own_rows],
        "team_query": args.team or None,
        "target_team": target_team,
        "matched_teams": matched_teams,
        "target": target_team,
        "top1_gap": top1_gap,
    }

    if args.export:
        _export_rankings(args.export, out_obj)
        if not args.as_json:
            print(f"已导出榜单数据至: {args.export}")

    if args.as_json:
        print(json.dumps(out_obj, ensure_ascii=False, indent=2), flush=True)
    else:
        print_rankings(
            problem_id,
            page_data,
            rows,
            me_row=me_row,
            own_rows=own_rows if args.me or len(own_rows) > 0 else None,
            own_user_map=own_map,
            own_team_name=default_team,
            target_row=target_team,
            matched_teams=matched_teams if args.team else None,
            top1_row=top1_row,
            current_user_id=acc.user_id if acc else None,
            show_cases=args.cases,
            problem_title=problem_title,
            fetched_all=bool(args.fetch_all),
        )
        if args.team and not matched_teams:
            mode_hint = "精确" if args.exact_team else "模糊"
            print(f"未在排行榜中找到{mode_hint}匹配队伍 '{args.team}' 的记录")
        elif args.me and not own_rows and own_team_row is None:
            print("未在排行榜中找到己方账号或默认队伍（可能尚无有效 Pass 提交，或可用 --team 指定队名）")
    return 0


def _cmd_history(args: argparse.Namespace, manager: AccountManager, history: HistoryStore) -> int:
    action = args.history_action
    if action in (None, "problems"):
        items = history.list_problems()
        if getattr(args, "as_json", False):
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("暂无本地提交历史")
            return 0
        print("\n已有本地历史记录的题目:")
        for item in items:
            title = f" ({item['problem_title']})" if item.get("problem_title") else ""
            print(f"  {item['problem_id']}{title} | 提交 {item['submission_count']} 次 (Pass {item['pass_count']})")
        return 0

    if action == "list":
        acc = manager.select_for_read(_get_effective_account_arg(args), require_login=False)
        client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
        problem_id, meta = _resolve_problem_selector(client, args)
        subs = history.list_submissions(
            problem_id,
            account=args.filter_account,
            status=args.status,
            sort_by=args.sort_by,
            limit=args.limit,
        )
        if args.as_json:
            print(json.dumps(subs, ensure_ascii=False, indent=2))
        else:
            title = (meta or {}).get("title") or (subs[0].get("problem_title") if subs else "")
            print_history_list(subs, problem_id, title or "", sort_by=args.sort_by)
        return 0

    if action == "best":
        acc = manager.select_for_read(_get_effective_account_arg(args), require_login=False)
        client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
        problem_id, _ = _resolve_problem_selector(client, args)
        rank_tcs = None
        if args.with_rank:
            page_data = client.get_ranking_page(problem_id, page=1, size=1)
            rank_tcs = page_data.get("testcases") or []
        report = history.analyze_per_case_best(
            problem_id,
            top_k=args.top,
            include_partial=args.include_partial,
            account=args.filter_account,
            rank_testcases=rank_tcs,
        )
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print_per_case_best(report)
        return 0

    if action == "ab":
        acc = manager.select_for_read(_get_effective_account_arg(args), require_login=False)
        client = manager.get_client(acc.alias) if acc else CANNJudgeClient()
        problem_id = None
        if args.problem_url or args.problem_id:
            problem_id, _ = _resolve_problem_selector(client, args)
        else:
            rec_a = history.find_submission(args.sub_a)
            if rec_a:
                problem_id = rec_a.get("problem_id")
        rank_tcs = None
        rank_total_tc = None
        if args.with_rank and problem_id:
            page_data = client.get_ranking_page(problem_id, page=1, size=1)
            rank_tcs = page_data.get("testcases") or []
            rank_total_tc = page_data.get("total_testcase_count")
        ab_report = history.compare_ab(
            args.sub_a,
            args.sub_b,
            problem_id=problem_id,
            rank_testcases=rank_tcs,
            total_cases_override=rank_total_tc,
        )
        if args.as_json:
            print(json.dumps(ab_report, ensure_ascii=False, indent=2))
        else:
            print_ab_report(ab_report)
        return 0

    if action == "import":
        acc = manager.select_for_read(_get_effective_account_arg(args), require_login=True)
        client = manager.get_client(acc.alias)
        problem_id, meta = _resolve_problem_selector(client, args)
        result = client.get_submission(args.submission_id)
        imp_score = result.get("score")
        if imp_score is None and result.get("status") in PASS_STATUSES:
            ranked_score, _, _, _ = _fetch_rank_snapshot(
                client,
                problem_id,
                acc.user_id,
                team_name=manager.get_default_team() or None,
                submission_id=args.submission_id,
            )
            if ranked_score is not None:
                imp_score = ranked_score
        entry, pb_gains = history.update_from_result(
            problem_id,
            args.submission_id,
            result,
            account_alias=acc.alias,
            user_id=acc.user_id,
            problem_title=(meta or {}).get("title") or (meta or {}).get("name") or "",
            note=args.note,
            score=imp_score,
            project_dir=args.project_dir,
            save_code_snapshot=not args.no_snapshot,
        )
        print(f"已导入提交 {entry['submission_id']} -> 题目 {problem_id}（状态: {entry['status']}）")
        if entry.get("snapshot_dir"):
            print(f"线上源码快照已保存: {entry['snapshot_dir']}（共 {len(entry.get('files') or [])} 个可编辑文件）")
        print_submission_result(result, pb_gains=pb_gains)
        return 0

    if action == "note":
        entry = history.set_note(args.submission_id, args.note, problem_id=args.problem_id)
        print(f"已更新提交 {entry['submission_id']} 备注: {entry['note']}")
        return 0

    if action == "show":
        data = history.read_snapshot_files(args.submission_id, problem_id=args.problem_id)
        if args.as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        sub = data["submission"]
        print(f"提交 {sub['submission_id']} | 账号: {sub.get('account_alias') or '-'} | 状态: {sub.get('status')} | 备注: {sub.get('note') or '-'}")
        print(f"快照目录: {data['snapshot_dir']}")
        for f in data["files"]:
            print(f"\n--- {f['path']} ({f['bytes']} bytes, sha256={f['sha256'][:12]}) ---")
            print(f["content"])
        return 0

    if action == "diff":
        diff_data = history.diff_submissions(args.sub_a, args.sub_b, problem_id=args.problem_id)
        if args.as_json:
            print(json.dumps(diff_data, ensure_ascii=False, indent=2))
            return 0
        if not diff_data["unified_diff"]:
            print("两次提交的可编辑源码完全一致")
        else:
            print(diff_data["unified_diff"])
        return 0

    if action == "restore":
        sub_id = args.submission_id or args.submission_id_opt
        if not sub_id:
            raise CANNJudgeError("请指定要恢复的 submission_id")
        restored = history.restore_snapshot(
            sub_id,
            args.project_dir,
            problem_id=args.problem_id,
            force=args.force,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(restored, ensure_ascii=False, indent=2))
            return 0
        verb = "预检（未写入）" if restored["dry_run"] else "已恢复"
        sub = restored["submission"]
        print(f"{verb}提交 {sub['submission_id']} (状态: {sub.get('status')}) -> {restored['target_root']}")
        for item in restored["files"]:
            print(f"  - {item['path']} ({item['bytes']} bytes) -> {item['destination']}")
        return 0

    if action == "sync":
        explicit_alias = _get_effective_account_arg(args)
        acc = manager.select_for_read(explicit_alias, require_login=True)
        default_client = manager.get_client(acc.alias)
        problem_id, meta = _resolve_problem_selector(default_client, args)
        problem_title = (meta or {}).get("title") or (meta or {}).get("name") or ""
        subs = history.list_submissions(problem_id)
        targets = (
            subs
            if args.all_status
            else [
                s
                for s in subs
                if (s.get("status") not in TERMINAL_STATUSES)
                or (s.get("status") in PASS_STATUSES and s.get("score") is None)
            ]
        )
        if not targets:
            out = {"problem_id": problem_id, "checked": 0, "updated": []}
            if args.as_json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(f"题目 {problem_id} 没有待刷新的 Pending/Running 或缺分 Pass 记录")
            return 0

        client_cache: dict[str, CANNJudgeClient] = {acc.alias: default_client}

        def client_for(sub_rec: dict[str, Any]) -> tuple[str, str, CANNJudgeClient]:
            if explicit_alias:
                return acc.alias, acc.user_id, default_client
            rec_alias = str(sub_rec.get("account_alias") or "")
            if rec_alias and rec_alias in client_cache:
                st = manager.get_account(rec_alias)
                return rec_alias, st.user_id, client_cache[rec_alias]
            if rec_alias:
                try:
                    st = manager.get_account(rec_alias)
                    if st.session_valid:
                        c = manager.get_client(rec_alias)
                        client_cache[rec_alias] = c
                        return rec_alias, st.user_id, c
                except CANNJudgeError:
                    pass
            return acc.alias, acc.user_id, default_client

        queried_results: dict[str, tuple[str, str, dict[str, Any]]] = {}
        errors: dict[str, str] = {}
        need_rank_fetch = False

        for sub_rec in targets:
            sid = str(sub_rec["submission_id"])
            old_status = str(sub_rec.get("status") or "Unknown")
            need_query = args.all_status or (old_status not in TERMINAL_STATUSES)
            if need_query:
                c_alias, c_uid, c_inst = client_for(sub_rec)
                try:
                    res = c_inst.get_submission(sid)
                except requests.HTTPError as exc:
                    code_s = exc.response.status_code if exc.response is not None else "unknown"
                    errors[sid] = f"HTTP {code_s}"
                    continue
                queried_results[sid] = (c_alias, c_uid, res)
                if res.get("status") in PASS_STATUSES and (
                    res.get("score") is None or not sub_rec.get("rank_after")
                ):
                    need_rank_fetch = True
            elif old_status in PASS_STATUSES and sub_rec.get("score") is None:
                need_rank_fetch = True

        rank_score_by_sub: dict[str, float] = {}
        sync_top_snap: dict[str, Any] | None = None
        if need_rank_fetch and not args.no_rank:
            try:
                page_data, rank_rows, _ = default_client.fetch_rankings_bundle(problem_id, fetch_all=True)
                sync_top_snap = _compact_rank_snapshot(
                    page_data,
                    rank_rows,
                    own_team=manager.get_default_team() or None,
                )
                for row in rank_rows:
                    ex = extract_rank_row(row)
                    if ex.get("submission_id") and isinstance(ex.get("score"), (int, float)):
                        rank_score_by_sub[ex["submission_id"]] = float(ex["score"])
            except Exception:
                pass

        newly_passed_missing_snap = [
            sid
            for sid, (_a, _u, res) in queried_results.items()
            if res.get("status") in PASS_STATUSES
            and not next((s.get("rank_after") for s in targets if str(s["submission_id"]) == sid), None)
        ]
        # Only stamp current ranking as `rank_after` when exactly 1 newly-passed submission is synced;
        # batch-syncing multiple delayed submissions would otherwise attribute later rival changes to earlier ones.
        single_sync_snap_sid = newly_passed_missing_snap[0] if len(newly_passed_missing_snap) == 1 else None

        updated_rows: list[dict[str, Any]] = []
        for sub_rec in targets:
            sid = str(sub_rec["submission_id"])
            old_status = str(sub_rec.get("status") or "Unknown")
            old_score = sub_rec.get("score")
            if sid in errors:
                updated_rows.append(
                    {
                        "submission_id": sid,
                        "old_status": old_status,
                        "new_status": old_status,
                        "old_score": old_score,
                        "new_score": old_score,
                        "error": errors[sid],
                    }
                )
                continue
            if sid in queried_results:
                c_alias, c_uid, res = queried_results[sid]
                new_score = res.get("score")
                if new_score is None and sid in rank_score_by_sub:
                    new_score = rank_score_by_sub[sid]
                after_snap = sync_top_snap if (sync_top_snap is not None and sid == single_sync_snap_sid) else None
                entry, _ = history.update_from_result(
                    problem_id,
                    sid,
                    res,
                    account_alias=c_alias,
                    user_id=c_uid,
                    problem_title=problem_title,
                    score=new_score,
                    rank_after=after_snap,
                )
                updated_rows.append(
                    {
                        "submission_id": sid,
                        "old_status": old_status,
                        "new_status": entry["status"],
                        "old_score": old_score,
                        "new_score": entry.get("score"),
                        "note": entry.get("note") or "",
                    }
                )
            elif sid in rank_score_by_sub:
                entry = history.update_score(problem_id, sid, rank_score_by_sub[sid])
                updated_rows.append(
                    {
                        "submission_id": sid,
                        "old_status": old_status,
                        "new_status": entry["status"],
                        "old_score": old_score,
                        "new_score": entry.get("score"),
                        "note": entry.get("note") or "",
                    }
                )
            else:
                updated_rows.append(
                    {
                        "submission_id": sid,
                        "old_status": old_status,
                        "new_status": old_status,
                        "old_score": old_score,
                        "new_score": old_score,
                        "note": sub_rec.get("note") or "",
                    }
                )

        summary_payload = {"problem_id": problem_id, "checked": len(targets), "updated": updated_rows}
        if args.as_json:
            print(json.dumps(summary_payload, ensure_ascii=False, indent=2))
            return 0
        print(f"\n题目 {problem_id} 历史同步完成（检查 {len(targets)} 条）:")
        for item in updated_rows:
            if item.get("error"):
                print(f"  {item['submission_id'][:10]}: 查询失败 ({item['error']})")
            else:
                st_str = (
                    f"{item['old_status']} -> {item['new_status']}"
                    if item["old_status"] != item["new_status"]
                    else item["new_status"]
                )
                sc_str = (
                    f"{format_score(item['old_score'])} -> {format_score(item['new_score'])}"
                    if item["old_score"] != item["new_score"]
                    else format_score(item["new_score"])
                )
                note_part = f" [{item['note']}]" if item.get("note") else ""
                print(f"  {item['submission_id'][:10]}: 状态={st_str} | 分数={sc_str}{note_part}")
        return 0

    raise CANNJudgeError(f"未知 history 子命令: {action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ohmycannjudge_cli.py",
        description="oh-my-cannjudge: 多账号调度、183s 冷却、双工程提交、逐测试点分析与全量查榜",
    )
    parser.add_argument("--home", help="自定义数据目录（默认 ~/.ohmycannjudge，也可用 OHMYCANNJUDGE_HOME）")
    subparsers = parser.add_subparsers(dest="command", help="子命令")

    def add_problem_selector(sub: argparse.ArgumentParser, required: bool = True) -> None:
        group = sub.add_mutually_exclusive_group(required=required)
        group.add_argument("--problem-id", help="题目 ID")
        group.add_argument("--problem-url", help="包含小组/比赛/题目名称的完整链接")

    def add_account_selector(sub: argparse.ArgumentParser, help_text: str = "指定账号别名（默认遵循全局调度策略）") -> None:
        sub.add_argument("-a", "--account", dest="account_alias", help=help_text)

    # login
    login_p = subparsers.add_parser("login", help="登录账号并加入本地多账号池")
    login_p.add_argument("--alias", help="本机账号别名（省略时自动按昵称/邮箱生成）")
    login_p.add_argument("--account", "--email", dest="login_account", help="登录邮箱或手机号；省略时在终端输入")
    login_p.add_argument("--login-type", choices=["email", "phone"], help="默认按账号格式自动判断")
    login_p.add_argument("--note", help="账号备注（例如：主账号、备用账号1）")
    login_p.add_argument("--pin", action="store_true", help="登录后直接固定使用该账号")
    login_p.add_argument("--captcha", action="store_true", help="获取验证码 SVG 并由用户在终端输入")
    login_p.add_argument("--captcha-display", choices=["auto", "file", "browser"], default="auto")
    login_p.add_argument("--captcha-id", help="已有验证码 ID，与 --captcha-code 配套")
    login_p.add_argument("--captcha-code", help="用户读取的验证码，与 --captcha-id 配套")
    login_p.add_argument("--password", help="兼容方式；建议省略此参数在终端隐藏输入")

    # logout
    logout_p = subparsers.add_parser("logout", help="清除单个或全部本机登录会话")
    logout_p.add_argument("--alias", help="要登出的账号别名")
    logout_p.add_argument("--all", action="store_true", help="登出并清除所有本机账号会话")
    add_account_selector(logout_p, help_text="要登出的账号别名")

    # account
    acc_p = subparsers.add_parser("account", help="多账号池管理、固定/自动轮换/禁用与 183s CD 控制")
    acc_sub = acc_p.add_subparsers(dest="account_action", help="账号管理操作")

    acc_list = acc_sub.add_parser("list", aliases=["status"], help="查看全部账号策略与 183s 冷却倒计时")
    acc_list.add_argument("--json", dest="as_json", action="store_true", help="JSON 格式输出")

    acc_pin = acc_sub.add_parser("pin", help="固定使用指定账号")
    acc_pin.add_argument("alias", help="要固定的账号别名")

    acc_sub.add_parser("unpin", help="解除固定，切回自动轮换模式")

    acc_dis = acc_sub.add_parser("disable", help="禁用指定账号（排除出自动轮换并拦截提交）")
    acc_dis.add_argument("alias", help="要禁用的账号别名")

    acc_en = acc_sub.add_parser("enable", help="重新启用被禁用的账号")
    acc_en.add_argument("alias", help="要启用的账号别名")

    acc_note = acc_sub.add_parser("note", help="修改账号备注")
    acc_note.add_argument("alias", help="账号别名")
    acc_note.add_argument("note", help="备注文本")

    acc_cd = acc_sub.add_parser("cooldown", help="查看、校准或清零指定账号的 183s 冷却计时")
    acc_cd.add_argument("alias", help="账号别名")
    cd_grp = acc_cd.add_mutually_exclusive_group()
    cd_grp.add_argument("--set", dest="set_seconds", type=float, help="手动校准剩余冷却秒数（如官网刚提交过）")
    cd_grp.add_argument("--reset", action="store_true", help="清零本地冷却记录")

    acc_cfg = acc_sub.add_parser("config", help="查看或设置全局冷却 CD 与默认队伍名")
    acc_cfg.add_argument("--cooldown", type=int, help=f"设置同账号提交冷却秒数（默认 {DEFAULT_COOLDOWN_SECONDS}）")
    acc_cfg.add_argument("--team", help="设置默认己方队伍名称（用于团队赛自动高亮与提交后排名追踪；传空字符串清除）")

    # info
    info_p = subparsers.add_parser("info", help="读取题目描述及工程类型")
    add_problem_selector(info_p)
    add_account_selector(info_p)

    # download
    dl_p = subparsers.add_parser("download", help="下载工程模板")
    add_problem_selector(dl_p)
    dl_p.add_argument("--output", help="输出目录")
    add_account_selector(dl_p)

    # submit
    sub_p = subparsers.add_parser("submit", help="按调度策略与 183s CD 提交代码")
    add_problem_selector(sub_p)
    sub_p.add_argument("--project-dir", required=True, help="工程目录")
    sub_p.add_argument(
        "--project-type",
        choices=["auto", "npu_kernel_dev", "template", "registry"],
        default="auto",
        help="工程类型（默认 auto 自动识别 npu_kernel_dev / gitcode_template_noopapi 等多文件模板 / registry）",
    )
    add_account_selector(sub_p, help_text="临时指定本次提交账号（禁用账号将被拦截）")
    sub_p.add_argument("--note", help="本次提交备注标签（用于逐测试点排行区分策略，如 tile64）")
    sub_p.add_argument("--team", help="团队赛中用于提交后自动追踪排名的队伍名称（默认读取全局默认队伍名）")
    sub_p.add_argument("--dry-run", action="store_true", help="仅预检文件、只读模板与目标账号/CD，不实际提交")
    sub_p.add_argument("--wait-cd", action="store_true", help="若可用账号均在冷却中，自动等待至最快账号 CD 归零后提交")
    sub_p.add_argument("--no-wait", action="store_true", help="获得 submissionId 后立即返回，不等待评测结果")
    sub_p.add_argument("--max-wait", type=int, default=420, help="评测结果最大等待秒数（默认 420）")
    sub_p.add_argument("--no-rank", action="store_true", help="提交评测完成后不自动拉取榜单变动")
    sub_p.add_argument("--no-snapshot", action="store_true", help="不在项目目录内保存本次提交的源码快照")
    sub_p.add_argument(
        "--elf-gate",
        nargs="?",
        const="__AUTO__",
        metavar="OBJ_OR_DIR",
        help="提交前执行纯 CPU .o 静态 ELF 检查（默认检查全部匹配 .o 并校验相对源码的新鲜度；FAIL/STALE 时拦截）",
    )
    sub_p.add_argument("--force-elf", action="store_true", help="即使 --elf-gate 返回 FAIL/STALE 也强制继续提交")

    # query
    q_p = subparsers.add_parser("query", help="查询单次提交结果并同步至本地台账（自动补录榜单分数）")
    q_p.add_argument("--submission-id", required=True, help="提交 ID")
    add_problem_selector(q_p, required=False)
    add_account_selector(q_p)
    q_p.add_argument("--note", help="同时补充或更新提交备注")
    q_p.add_argument("--no-rank", action="store_true", help="不拉取榜单以补录分数与当前排名")

    # rank
    rank_p = subparsers.add_parser("rank", help="查看实时排行榜（支持 --all 全量、按队伍定位与公开/隐藏分反推）")
    add_problem_selector(rank_p)
    rank_p.add_argument("--all", dest="fetch_all", action="store_true", help="自动翻页拉取全量排行榜")
    rank_p.add_argument("--limit", type=int, default=20, help="显示前 N 条（默认 20；指定 --all 时忽略）")
    rank_p.add_argument("--me", action="store_true", help="定位并汇总己方全部账号及默认队伍排名与距 #1 分差")
    add_account_selector(rank_p, help_text="仅聚焦指定己方账号别名")
    rank_p.add_argument("--team", help="按队伍名称定位查榜（优先精确匹配，自动跨页查找所有匹配队伍）")
    rank_p.add_argument("--exact-team", action="store_true", help="与 --team 搭配，仅精确匹配完整队伍名称（忽略大小写）")
    rank_p.add_argument("--cases", action="store_true", help="展示公开测试点耗时与 #1 / tbest 逐点对比及隐藏分反推")
    rank_p.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")
    rank_p.add_argument("--export", help="导出榜单到指定路径（支持 .json 或 .csv）")

    # history
    hist_p = subparsers.add_parser("history", help="本地提交台账排序、逐测试点 Top-K 最佳分析与源码快照 Diff")
    hist_sub = hist_p.add_subparsers(dest="history_action", help="历史台账操作")

    hp = hist_sub.add_parser("problems", help="列出所有存在本地提交记录的题目")
    hp.add_argument("--json", dest="as_json", action="store_true")

    hl = hist_sub.add_parser("list", help="按分数/总耗时/时间/单个测试点排序历史提交")
    add_problem_selector(hl)
    hl.add_argument("--filter-account", help="仅看指定账号别名的提交")
    hl.add_argument("--status", help="按状态筛选（如 Pass）")
    hl.add_argument("--sort", dest="sort_by", default="time", help="排序方式: time | score | total-time | passed | case:N")
    hl.add_argument("--limit", type=int, help="限制返回条数")
    hl.add_argument("--json", dest="as_json", action="store_true")
    add_account_selector(hl)

    hb = hist_sub.add_parser("best", help="分析各测试点 Top-K 最优提交、最优覆盖分布与理论融合下限")
    add_problem_selector(hb)
    hb.add_argument("--top", type=int, default=3, help="每个测试点展示最好的前 K 次提交（默认 3）")
    hb.add_argument("--include-partial", action="store_true", help="也包含非整题 Pass 但该点通过的提交")
    hb.add_argument("--filter-account", help="仅统计指定账号别名的提交")
    hb.add_argument("--with-rank", action="store_true", help="联网拉取全榜 tbest 对比各点差距")
    hb.add_argument("--json", dest="as_json", action="store_true")
    add_account_selector(hb)

    hab = hist_sub.add_parser("ab", help="对比两次提交（B vs A）的 Δ公开分 / Δ反推隐藏分、对手同提交掉分归因与源码改动规模")
    hab.add_argument("sub_a", help="基线提交 ID A")
    hab.add_argument("sub_b", help="候选提交 ID B")
    add_problem_selector(hab, required=False)
    hab.add_argument("--with-rank", action="store_true", help="联网拉取最新 tbest（默认复用本地保存的提交快照）")
    hab.add_argument("--json", dest="as_json", action="store_true")
    add_account_selector(hab)

    hi = hist_sub.add_parser("import", help="导入历史 submissionId 到本地台账并补存线上源码快照")
    add_problem_selector(hi)
    hi.add_argument("--submission-id", required=True, help="提交 ID")
    hi.add_argument("--note", help="备注标签")
    hi.add_argument("--project-dir", help="可选：将线上源码快照保存到 <project_dir>/.ohmycannjudge/snapshots/（默认存至 ~/.ohmycannjudge/snapshots/）")
    hi.add_argument("--no-snapshot", action="store_true", help="仅导入评测记录，不落盘线上源码快照")
    add_account_selector(hi)

    hn = hist_sub.add_parser("note", help="给某次提交添加或修改备注标签")
    hn.add_argument("--submission-id", required=True)
    hn.add_argument("--note", required=True)
    hn.add_argument("--problem-id", help="可选：题目 ID")

    hs = hist_sub.add_parser("show", help="查看某次提交保存在项目目录内的源码快照")
    hs.add_argument("--submission-id", required=True)
    hs.add_argument("--problem-id", help="可选：题目 ID")
    hs.add_argument("--json", dest="as_json", action="store_true")

    hd = hist_sub.add_parser("diff", help="对比两次提交的源码快照差异")
    hd.add_argument("sub_a", help="提交 ID A")
    hd.add_argument("sub_b", help="提交 ID B")
    hd.add_argument("--problem-id", help="可选：题目 ID")
    hd.add_argument("--json", dest="as_json", action="store_true")

    hr = hist_sub.add_parser("restore", help="从本地源码快照恢复可编辑文件到工程目录（默认仅允许 Pass 快照）")
    hr.add_argument("submission_id", nargs="?", help="提交 ID")
    hr.add_argument("--submission-id", dest="submission_id_opt", help="提交 ID（与位置参数二选一）")
    hr.add_argument("--project-dir", required=True, help="要恢复到的目标工程目录")
    hr.add_argument("--problem-id", help="可选：题目 ID")
    hr.add_argument("--force", action="store_true", help="允许从非 Pass 状态的快照强制恢复")
    hr.add_argument("--dry-run", action="store_true", help="仅预检目标路径与文件清单，不实际写入")
    hr.add_argument("--json", dest="as_json", action="store_true")

    hsync = hist_sub.add_parser("sync", help="批量刷新 Pending/Running 提交状态并从榜单补录缺失分数")
    add_problem_selector(hsync)
    hsync.add_argument("--all-status", action="store_true", help="强制重新查询全部历史提交（默认仅刷新非终态与缺分 Pass）")
    hsync.add_argument("--no-rank", action="store_true", help="仅刷新提交状态，不拉取榜单补录分数")
    hsync.add_argument("--json", dest="as_json", action="store_true")
    add_account_selector(hsync)

    return parser


def run_command(args: argparse.Namespace) -> int:
    manager = AccountManager(home=args.home)
    history = HistoryStore(home=args.home)

    if args.command == "login":
        return _cmd_login(args, manager)
    if args.command == "logout":
        return _cmd_logout(args, manager)
    if args.command == "account":
        return _cmd_account(args, manager)
    if args.command == "info":
        return _cmd_info(args, manager)
    if args.command == "download":
        return _cmd_download(args, manager)
    if args.command == "submit":
        return _cmd_submit(args, manager, history)
    if args.command == "query":
        return _cmd_query(args, manager, history)
    if args.command == "rank":
        return _cmd_rank(args, manager)
    if args.command == "history":
        return _cmd_history(args, manager, history)
    raise CANNJudgeError(f"未知命令: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        return run_command(args)
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else "未知"
        if args.command == "login" and status in (400, 401):
            print("错误: 登录失败，请检查账号和密码；仅在平台明确要求验证码时使用 --captcha", file=sys.stderr)
        elif status == 401:
            print("错误: 登录会话已失效，请重新登录对应账号", file=sys.stderr)
        elif status == 403:
            print("错误: 平台拒绝访问，请检查账号权限或重新登录", file=sys.stderr)
        else:
            print(f"错误: 平台请求失败（HTTP {status}）", file=sys.stderr)
    except requests.RequestException:
        print("错误: 无法连接 CANNJudge，请检查网络后重试", file=sys.stderr)
    except CooldownBlockedError as exc:
        print(f"冷却拦截: {exc}", file=sys.stderr)
        if len(exc.candidates) > 1:
            print("当前轮换池冷却情况:", file=sys.stderr)
            for st in exc.candidates:
                print(f"  - {st.alias}: 剩余 {format_duration(st.cooldown_remaining)}", file=sys.stderr)
    except CANNJudgeError as exc:
        print(f"错误: {exc}", file=sys.stderr)
    except (ValueError, OSError, ImportError) as exc:
        if args.command == "login":
            print("错误: 登录或保存会话失败，请检查终端、凭据和会话文件权限", file=sys.stderr)
        else:
            print(f"错误: {exc}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\n操作已取消", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
