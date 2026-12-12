"""Terminal table renderers for account pool, cooldowns, results, rankings, and per-case bests."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .accounts import AccountState


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if ord(ch) > 127 else 1
    return width


def _pad_display(text: str, width: int) -> str:
    cur = _display_width(text)
    if cur > width:
        out = []
        acc = 0
        for ch in text:
            cw = 2 if ord(ch) > 127 else 1
            if acc + cw > width - 1:
                break
            out.append(ch)
            acc += cw
        text = "".join(out) + "…"
        cur = acc + 1
    return text + " " * max(0, width - cur)


def _rpad_display(text: str, width: int) -> str:
    cur = _display_width(text)
    return " " * max(0, width - cur) + text


def format_iso_time(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return "-"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%m-%d %H:%M:%S")
    except ValueError:
        return value[:19]


def format_ts(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def format_duration(seconds: float) -> str:
    secs = max(0, int(seconds + 0.999))
    if secs == 0:
        return "READY"
    mins, rem = divmod(secs, 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs:02d}:{mins:02d}:{rem:02d}"
    return f"{mins:02d}:{rem:02d} ({secs}s)"


def format_score(score: Any) -> str:
    if isinstance(score, (int, float)):
        return f"{score:.2f}"
    return "N/A" if score is None else str(score)


def format_time_val(val: Any) -> str:
    if isinstance(val, (int, float)):
        return f"{val:.2f}"
    return "-"


def extract_rank_row(row: dict[str, Any], fallback_rank: int = 0) -> dict[str, Any]:
    user = row.get("user") if isinstance(row.get("user"), dict) else {}
    submitter = row.get("submitter") if isinstance(row.get("submitter"), dict) else {}
    team = row.get("team") if isinstance(row.get("team"), dict) else {}
    submission = row.get("submission") if isinstance(row.get("submission"), dict) else {}
    uid = row.get("user_id") or user.get("_id") or row.get("submitter_id") or submitter.get("_id") or ""
    team_id = row.get("team_id") or team.get("_id") or ""
    team_name = (
        team.get("team_name")
        or team.get("name")
        or row.get("team_name")
        or row.get("teamName")
        or ""
    )
    nickname = (
        user.get("nickname")
        or user.get("group_nickname")
        or submitter.get("nickname")
        or (team_name if not uid else uid)
        or "unknown"
    )
    status = row.get("status") or submission.get("status") or "Unknown"
    sub_id = row.get("submission_id") or submission.get("_id") or ""
    create_time = row.get("create_time") or submission.get("create_time") or ""
    rank = row.get("rank") or fallback_rank
    score = row.get("score")
    return {
        "rank": rank,
        "user_id": uid or "unknown",
        "team_id": team_id,
        "nickname": nickname,
        "team_name": str(team_name).strip(),
        "status": status,
        "score": score,
        "submission_id": sub_id,
        "create_time": create_time,
        "result": row.get("result") or [],
    }


def _row_identity(item: dict[str, Any]) -> tuple[Any, ...]:
    return (item.get("rank"), item.get("team_id") or item.get("team_name") or item.get("user_id"), item.get("submission_id"))


def _row_label(item: dict[str, Any]) -> str:
    team_name = item.get("team_name") or ""
    nick = item.get("nickname") or ""
    if team_name and nick and nick != team_name:
        return f"{team_name} ({nick})"
    return team_name or nick or "unknown"


def print_accounts_overview(overview: dict[str, Any]) -> None:
    mode = overview["routing_mode"]
    pinned = overview.get("pinned_account")
    default_team = overview.get("default_team") or ""
    cd = overview["cooldown_seconds"]
    mode_desc = f"固定账号 ({pinned})" if mode == "pinned" and pinned else "自动轮换 (auto)"
    nxt_status = overview["next_submit_status"]
    nxt_acc = overview.get("next_submit_account")
    nxt_wait = overview.get("next_wait_seconds", 0)
    if nxt_status == "READY" and nxt_acc:
        ready_desc = f"立即可提交 -> {nxt_acc}"
    elif nxt_status == "COOLDOWN" and nxt_acc:
        ready_desc = f"全池冷却中，最快: {nxt_acc}（剩余 {format_duration(nxt_wait)}）"
    else:
        ready_desc = nxt_status

    team_part = f" | 默认队伍: {default_team}" if default_team else ""
    print(f"\n账号调度池  [策略: {mode_desc} | 冷却CD: {cd}s{team_part} | 就绪: {overview['ready_count']}/{overview['total_count']}]")
    print(f"下次提交: {ready_desc}")
    accounts = overview.get("accounts", [])
    if not accounts:
        print("（尚未登录任何账号，请运行 login --alias <别名>）")
        return
    width = 108
    print("=" * width)
    print(
        f"  {_pad_display('别名', 14)} {_pad_display('策略', 10)} {_pad_display('会话', 6)} "
        f"{_pad_display('183s冷却', 16)} {_pad_display('昵称/账号', 20)} {_pad_display('最近提交', 14)} 备注"
    )
    print("-" * width)
    for item in accounts:
        policy = item["policy"]
        sess = "有效" if item["session_valid"] else "失效"
        if not item["enabled"]:
            cd_str = "禁用(跳过)"
        elif not item["session_valid"]:
            cd_str = "需重登"
        elif item["cooldown_remaining"] > 0:
            cd_str = format_duration(item["cooldown_remaining"])
        else:
            cd_str = "READY"
        who = item.get("nickname") or item.get("account_hint") or item.get("user_id", "")[:12]
        last_t = format_ts(item.get("last_submit_at"))
        mark = "*" if item["alias"] == nxt_acc and nxt_status == "READY" else " "
        print(
            f"{mark} {_pad_display(item['alias'], 14)} {_pad_display(policy, 10)} {_pad_display(sess, 6)} "
            f"{_pad_display(cd_str, 16)} {_pad_display(who, 20)} {_pad_display(last_t, 14)} {item.get('note') or '-'}"
        )


def print_submission_result(
    result: dict[str, Any],
    *,
    pb_gains: list[dict[str, Any]] | None = None,
    rank_summary: dict[str, Any] | None = None,
) -> None:
    status = result.get("status", "Unknown")
    print(f"\n{'=' * 64}")
    print(f"状态: {status}")
    print(f"{'=' * 64}")

    if result.get("msg"):
        print(result["msg"])
    if isinstance(result.get("result"), list):
        print("\n测试用例结果:")
        for idx, tc in enumerate(result["result"], start=1):
            tc_status = tc.get("testcase_status", "Unknown")
            precision = tc.get("precision_ratio", "N/A")
            elapsed = tc.get("time", "N/A")
            print(f"  Case {idx:<2}: {tc_status}")
            print(f"           precision_ratio: {precision}, time（平台原值）: {elapsed}")
            if tc.get("msg"):
                print(f"           {tc['msg']}")
        passed = sum(tc.get("testcase_status") in ("Pass", "Accepted") for tc in result["result"])
        print(f"通过: {passed}/{len(result['result'])}")

    if pb_gains:
        improved = [g for g in pb_gains if g.get("prev_best") is not None]
        firsts = [g for g in pb_gains if g.get("prev_best") is None]
        if improved:
            print("\n个人最佳（PB）突破:")
            for g in improved:
                print(
                    f"  [PB] Case #{g['idx']}: {g['prev_best']:.2f} -> {g['new_time']:.2f} "
                    f"({g['delta_pct']:+.2f}%) [原纪录 {g['prev_sub_id'][:8]}]"
                )
        elif firsts:
            print(f"\n已建立 {len(firsts)} 个可见测试点的首次个人纪录。")

    if rank_summary:
        print("\n最新实时榜单变化:")
        before = rank_summary.get("before")
        after = rank_summary.get("after")
        top1 = rank_summary.get("top1")
        if after:
            rank_part = f"#{after['rank']}"
            score_part = format_score(after["score"])
            delta_str = ""
            if before:
                rd = before["rank"] - after["rank"]
                sd = (
                    (after["score"] - before["score"])
                    if isinstance(after["score"], (int, float)) and isinstance(before["score"], (int, float))
                    else None
                )
                parts = []
                if rd != 0:
                    parts.append(f"名次 {before['rank']}->{after['rank']} ({rd:+d})")
                if sd is not None and abs(sd) > 1e-6:
                    parts.append(f"分数 {sd:+.2f}")
                delta_str = f" | 变化: {', '.join(parts)}" if parts else " | 与提交前持平"
            gap_str = ""
            if top1 and isinstance(top1["score"], (int, float)) and isinstance(after["score"], (int, float)):
                if after["rank"] == 1:
                    gap_str = " (第 1 名)"
                else:
                    gap_str = f" (距 #1 {_row_label(top1)} {after['score'] - top1['score']:+.2f})"
            target_lbl = f"队伍 [{after['team_name']}]" if after.get("team_name") else f"账号 [{rank_summary.get('alias', '')}] {after['nickname']}"
            print(f"  {target_lbl}: {rank_part} | score={score_part}{gap_str}{delta_str}")
        else:
            print(f"  账号 [{rank_summary.get('alias', '')}] 暂未出现在当前榜单中")


def print_rankings(
    problem_id: str,
    page_data: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    me_row: dict[str, Any] | None = None,
    own_rows: list[tuple[AccountState, dict[str, Any]]] | None = None,
    own_user_map: dict[str, AccountState] | None = None,
    own_team_name: str | None = None,
    target_row: dict[str, Any] | None = None,
    matched_teams: list[dict[str, Any]] | None = None,
    top1_row: dict[str, Any] | None = None,
    current_user_id: str | None = None,
    show_cases: bool = False,
    problem_title: str | None = None,
    fetched_all: bool = False,
) -> None:
    total = page_data.get("total", len(rows))
    pages = page_data.get("pages", 1)
    current = page_data.get("current", 1)
    testcases = page_data.get("testcases") or []
    total_tc = page_data.get("total_testcase_count") or len(testcases)
    own_map = own_user_map or {}
    own_team_lower = (own_team_name or "").strip().lower()
    matched_team_keys = {_row_identity(extract_rank_row(r)) for r in (matched_teams or [])}

    header = f"题目 {problem_id}" + (f" ({problem_title})" if problem_title else "")
    scope = f"全量 {len(rows)}/{total} 条" if fetched_all else f"共 {total} 条 | 第 {current}/{pages} 页"
    print(f"\n{header} 实时排行榜  [{scope} | 测试点 {total_tc}]")

    extracted = [extract_rank_row(r, i + 1) for i, r in enumerate(rows)]
    has_team = any(item["team_name"] for item in extracted)
    if has_team:
        line_w = 108
        print("=" * line_w)
        print(
            f"  {_pad_display('名次', 5)} {_pad_display('队伍', 22)} {_pad_display('提交者/用户', 18)} "
            f"{_rpad_display('分数', 8)}  {_pad_display('状态', 8)} {_pad_display('提交时间', 14)} Submission ID"
        )
        print("-" * line_w)
    else:
        line_w = 86
        print("=" * line_w)
        print(
            f"  {_pad_display('名次', 5)} {_pad_display('用户', 24)} "
            f"{_rpad_display('分数', 8)}  {_pad_display('状态', 8)} {_pad_display('提交时间', 14)} Submission ID"
        )
        print("-" * line_w)

    for item in extracted:
        uid = item["user_id"]
        own_state = own_map.get(uid)
        is_own_team = bool(own_team_lower and item["team_name"] and item["team_name"].lower() == own_team_lower)
        is_target_team = _row_identity(item) in matched_team_keys
        is_current = bool((current_user_id and uid == current_user_id) or is_own_team)
        mark = ">" if is_target_team else ("*" if is_current else ("+" if own_state else " "))
        display_name = item["nickname"]
        if own_state:
            display_name = f"{display_name} [{own_state.alias}]"
        team_disp = item["team_name"] or "-"
        if is_own_team and item["team_name"]:
            team_disp = f"{item['team_name']} [本队]"
        rank_s = f"#{item['rank']}"
        score_s = format_score(item["score"])
        time_s = format_iso_time(item["create_time"])
        if has_team:
            print(
                f"{mark} {rank_s:<5} {_pad_display(team_disp, 22)} {_pad_display(display_name, 18)} "
                f"{score_s:>8}  {item['status']:<8} {time_s:<14} {item['submission_id']}"
            )
        else:
            print(
                f"{mark} {rank_s:<5} {_pad_display(display_name, 24)} "
                f"{score_s:>8}  {item['status']:<8} {time_s:<14} {item['submission_id']}"
            )

    top1 = extract_rank_row(top1_row, 1) if top1_row else (extracted[0] if extracted and extracted[0]["rank"] == 1 else None)
    focus = extract_rank_row(target_row) if target_row else (extract_rank_row(me_row) if me_row else None)

    if own_rows:
        print("-" * line_w)
        print("己方账号/队伍榜单汇总:")
        for st, raw in own_rows:
            ex = extract_rank_row(raw)
            gap_str = ""
            if top1 and isinstance(top1["score"], (int, float)) and isinstance(ex["score"], (int, float)):
                gap_str = " (榜首)" if ex["rank"] == 1 else f" (距 #1 {_row_label(top1)} {ex['score'] - top1['score']:+.2f})"
            team_part = f" [{ex['team_name']}]" if ex["team_name"] else ""
            print(
                f"  [{st.alias:<10}] #{ex['rank']:<4} {ex['nickname']}{team_part} | score={format_score(ex['score'])}{gap_str} "
                f"| sub={ex['submission_id']} | time={format_iso_time(ex['create_time'])}"
            )

    if matched_teams:
        print("-" * line_w)
        print(f"按队伍定位结果（共匹配 {len(matched_teams)} 支队伍）:")
        for raw in matched_teams:
            ex = extract_rank_row(raw)
            gap_str = ""
            if top1 and isinstance(top1["score"], (int, float)) and isinstance(ex["score"], (int, float)):
                gap_str = " (榜首)" if ex["rank"] == 1 else f" (距 #1 {_row_label(top1)} {ex['score'] - top1['score']:+.2f})"
            user_part = f" | 提交者={ex['nickname']}" if ex["nickname"] and ex["nickname"] != ex["team_name"] else ""
            print(
                f"  #{ex['rank']:<4} {ex['team_name'] or ex['nickname']}{user_part} | score={format_score(ex['score'])}{gap_str} "
                f"| status={ex['status']} | sub={ex['submission_id']} | time={format_iso_time(ex['create_time'])}"
            )
    elif target_row or (focus and not own_rows):
        ex = extract_rank_row(target_row) if target_row else focus
        label = "目标队伍" if target_row else "当前账号"
        gap_str = ""
        if top1 and isinstance(top1["score"], (int, float)) and isinstance(ex["score"], (int, float)):
            diff = ex["score"] - top1["score"]
            gap_str = " (榜首)" if ex["rank"] == 1 else f" (距 #1 {_row_label(top1)} {diff:+.2f})"
        team_part = f" [{ex['team_name']}]" if ex["team_name"] else ""
        print("-" * line_w)
        print(
            f"{label}: #{ex['rank']} {ex['nickname']}{team_part} | score={format_score(ex['score'])}{gap_str} | "
            f"status={ex['status']} | sub={ex['submission_id']} | time={format_iso_time(ex['create_time'])}"
        )

    if show_cases and extracted:
        ref_rows = []
        if top1:
            ref_rows.append((f"#1 {top1['team_name'] or top1['nickname']}", top1))
        elif extracted:
            ref_rows.append((f"#{extracted[0]['rank']} {extracted[0]['team_name'] or extracted[0]['nickname']}", extracted[0]))
        if focus and (not ref_rows or _row_identity(focus) != _row_identity(ref_rows[0][1])):
            ref_rows.append((f"#{focus['rank']} {focus['team_name'] or focus['nickname']}", focus))
        elif own_rows:
            best_own = extract_rank_row(own_rows[0][1])
            if _row_identity(best_own) != _row_identity(ref_rows[0][1]):
                ref_rows.append((f"#{best_own['rank']} {best_own['team_name'] or best_own['nickname']}", best_own))
        elif len(extracted) > 1 and len(ref_rows) == 1:
            ref_rows.append((f"#{extracted[1]['rank']} {extracted[1]['team_name'] or extracted[1]['nickname']}", extracted[1]))

        sample_res = ref_rows[0][1]["result"]
        n_cases = max(len(sample_res), len(testcases))
        visible_idx = []
        hidden_cnt = 0
        for idx in range(n_cases):
            tc = sample_res[idx] if idx < len(sample_res) else {}
            if tc.get("testcase_status") == "Hidden" or (
                tc.get("time") is None and (idx >= len(testcases) or testcases[idx].get("tbest") is None)
            ):
                hidden_cnt += 1
            else:
                visible_idx.append(idx)
        hidden_cnt = max(hidden_cnt, max(0, int(total_tc or 0) - len(visible_idx)))

        print(f"\n可见测试点耗时对比（公开 {len(visible_idx)} / 隐藏 {hidden_cnt}，数值为平台原值）:")
        has_base = any(
            isinstance((testcases[i] if i < len(testcases) else {}).get("baseline"), (int, float))
            for i in visible_idx
        )
        hdr = f"  {'Case':<6} {'tbest':>8}"
        if has_base:
            hdr += f" {'base':>8}"
        for lbl, _ in ref_rows:
            hdr += f"  {_rpad_display(_pad_display(lbl, 14).rstrip(), 14)}"
        if len(ref_rows) == 2:
            hdr += f"  {_rpad_display('Δ(后者vs前者)', 14)}"
        print(hdr)
        print("  " + "-" * (_display_width(hdr) - 2))
        for idx in visible_idx:
            tbest = testcases[idx].get("tbest") if idx < len(testcases) else None
            base = testcases[idx].get("baseline") if idx < len(testcases) else None
            line = f"  #{idx + 1:<5} {format_time_val(tbest):>8}"
            if has_base:
                line += f" {format_time_val(base):>8}"
            vals = []
            for _, rinfo in ref_rows:
                tval = rinfo["result"][idx].get("time") if idx < len(rinfo["result"]) else None
                vals.append(tval)
                line += f"  {format_time_val(tval):>14}"
            if len(vals) == 2 and isinstance(vals[0], (int, float)) and isinstance(vals[1], (int, float)) and vals[0] > 0:
                pct = (vals[1] - vals[0]) / vals[0] * 100.0
                line += f"  {pct:+13.1f}%"
            elif len(ref_rows) == 2:
                line += f"  {'-':>14}"
            print(line)

        n_total = max(int(total_tc or 0), len(visible_idx) + hidden_cnt)
        if hidden_cnt > 0 and visible_idx and n_total > len(visible_idx):
            per_case_max = 100.0 / n_total
            pub_max = per_case_max * len(visible_idx)
            hid_max = per_case_max * hidden_cnt
            breakdown: list[tuple[str, float, float, float]] = []
            for lbl, rinfo in ref_rows:
                total_sc = rinfo.get("score")
                if not isinstance(total_sc, (int, float)):
                    continue
                pub_sum = 0.0
                ok = True
                for idx in visible_idx:
                    tbest = testcases[idx].get("tbest") if idx < len(testcases) else None
                    tval = rinfo["result"][idx].get("time") if idx < len(rinfo["result"]) else None
                    if isinstance(tbest, (int, float)) and tbest > 0 and isinstance(tval, (int, float)) and tval > 0:
                        pub_sum += per_case_max * min(1.0, float(tbest) / float(tval))
                    else:
                        ok = False
                        break
                if ok:
                    breakdown.append((lbl, float(total_sc), pub_sum, float(total_sc) - pub_sum))
            if breakdown:
                print(
                    f"\n公开分 vs 反推隐藏分（共 {n_total} 点等权，公开满分 {pub_max:.2f} / 隐藏满分 {hid_max:.2f}）:"
                )
                for lbl, tot_sc, pub_sc, hid_sc in breakdown:
                    print(
                        f"  {_pad_display(lbl, 18)} 总分 {tot_sc:6.2f} = "
                        f"公开分 {pub_sc:6.2f} (/{pub_max:.2f}) + 反推隐藏分 {hid_sc:6.2f} (/{hid_max:.2f})"
                    )
                if len(breakdown) == 2:
                    d_tot = breakdown[1][1] - breakdown[0][1]
                    d_pub = breakdown[1][2] - breakdown[0][2]
                    d_hid = breakdown[1][3] - breakdown[0][3]
                    print(
                        f"  差距分解 (后者 vs 前者): Δ总分 {d_tot:+.2f} = Δ公开分 {d_pub:+.2f} + Δ隐藏分 {d_hid:+.2f}"
                    )


def print_history_list(
    submissions: list[dict[str, Any]],
    problem_id: str,
    problem_title: str = "",
    sort_by: str = "time",
) -> None:
    title = f"题目 {problem_id}" + (f" ({problem_title})" if problem_title else "")
    print(f"\n{title} 历史提交台账  [共 {len(submissions)} 条 | 排序: {sort_by}]")
    if not submissions:
        print("（暂无本地提交记录；提交或使用 history import 导入后即可查看）")
        return
    width = 110
    print("=" * width)
    print(
        f"  {_pad_display('Sub ID', 12)} {_pad_display('账号', 10)} {_pad_display('状态', 10)} "
        f"{_rpad_display('通过', 6)}  {_rpad_display('总耗时', 9)}  {_rpad_display('分数', 7)}  "
        f"{_pad_display('提交时间', 14)} {_pad_display('快照', 4)} 备注"
    )
    print("-" * width)
    for sub in submissions:
        sid = str(sub.get("submission_id") or "")
        short_id = sid[:10]
        passed = f"{sub.get('passed_count', 0)}/{sub.get('total_cases', 0)}"
        t_sum = format_time_val(sub.get("visible_total_time"))
        sc = format_score(sub.get("score")) if sub.get("score") is not None else "-"
        snap = "有" if sub.get("snapshot_dir") else "-"
        print(
            f"  {_pad_display(short_id, 12)} {_pad_display(sub.get('account_alias') or '-', 10)} "
            f"{_pad_display(sub.get('status') or '-', 10)} {passed:>6}  {t_sum:>9}  {sc:>7}  "
            f"{_pad_display(format_ts(sub.get('submitted_at')), 14)} {_pad_display(snap, 4)} {sub.get('note') or '-'}"
        )


def print_per_case_best(report: dict[str, Any]) -> None:
    title = f"题目 {report['problem_id']}" + (f" ({report['problem_title']})" if report.get("problem_title") else "")
    print(
        f"\n{title} 逐测试点 Top-{report['top_k']} 最佳提交排行  "
        f"[分析 {report['analyzed_submissions']}/{report['total_submissions']} 次提交 | "
        f"可见 {report['visible_cases']} / 隐藏 {report['hidden_cases']}]"
    )
    if report.get("used_partial_fallback"):
        print("提示: 当前无全部 Pass 提交，已自动回退为按单个测试点通过记录统计。")
    if not report["cases"]:
        print("（暂无可分析的测试点记录）")
        return

    top_k = report["top_k"]
    has_tbest = any(c.get("tbest") is not None for c in report["cases"] if not c.get("hidden"))
    hdr = f"  {'Case':<6}"
    if has_tbest:
        hdr += f" {'tbest':>8}"
    for k in range(1, top_k + 1):
        hdr += f"  {_pad_display(f'#{k} 最佳提交 (耗时)', 26)}"
    print("=" * max(88, _display_width(hdr)))
    print(hdr)
    print("-" * max(88, _display_width(hdr)))

    for case in report["cases"]:
        if case.get("hidden"):
            continue
        line = f"  #{case['idx']:<5}"
        if has_tbest:
            line += f" {format_time_val(case.get('tbest')):>8}"
        top = case.get("top") or []
        for k in range(top_k):
            if k < len(top):
                item = top[k]
                tag = item["note"] or item["submission_id"][:8]
                if len(tag) > 10:
                    tag = tag[:9] + "…"
                if k == 0:
                    if item.get("gap_to_tbest_pct") is not None:
                        cell = f"{tag} {item['time']:.2f} ({item['gap_to_tbest_pct']:+.1f}%)"
                    else:
                        cell = f"{tag} {item['time']:.2f}"
                else:
                    cell = f"{tag} {item['time']:.2f} (+{item['gap_to_best_pct']:.1f}%)"
                line += f"  {_pad_display(cell, 26)}"
            else:
                line += f"  {_pad_display('-', 26)}"
        print(line)

    dom = report.get("dominance") or []
    if dom:
        print("\n各提交最优测试点覆盖分布（按可见测试点己方第 1 名归属统计）:")
        for item in dom:
            label = f"{item['submission_id'][:10]}" + (f" [{item['note']}]" if item.get("note") else "")
            acc = f"@{item['account_alias']}" if item.get("account_alias") else ""
            case_list = ",".join(f"#{c}" for c in item["won_cases"])
            print(f"  {label} {acc}: 最优 {item['win_count']} 点 ({case_list}) | Top-{top_k} 上榜 {item['top_k_count']} 次")

    oracle = report.get("oracle") or {}
    if oracle.get("oracle_total_time") is not None:
        print("\n理论融合上限（Virtual Oracle，假设按 shape 分流拼合各点最快提交）:")
        parts = [f"理论融合总耗时 = {oracle['oracle_total_time']:.2f}"]
        best_single = oracle.get("best_single")
        if best_single:
            s_lbl = best_single["note"] or best_single["submission_id"][:8]
            parts.append(f"当前单次最佳 ({s_lbl}) = {best_single['total_time']:.2f}")
            if oracle.get("potential_gain_time") is not None and oracle["potential_gain_time"] > 0:
                parts.append(
                    f"潜在优化空间 = -{oracle['potential_gain_time']:.2f} (-{oracle['potential_gain_pct']:.2f}%)"
                )
        if oracle.get("tbest_total_time") is not None:
            parts.append(f"全榜 tbest 总和 = {oracle['tbest_total_time']:.2f}")
        print("  " + " | ".join(parts))


def print_ab_report(report: dict[str, Any]) -> None:
    sa = report["sub_a"]
    sb = report["sub_b"]
    la = f"{sa['submission_id'][:10]}" + (f" [{sa['note']}]" if sa.get("note") else "")
    lb = f"{sb['submission_id'][:10]}" + (f" [{sb['note']}]" if sb.get("note") else "")
    print(f"\n单变量 A/B 归因报告: 候选 B ({lb}) vs 基线 A ({la})")
    print(
        f"  题目: {report.get('problem_id') or '-'} | "
        f"测试点: 公开 {report['visible_cases']} / 隐藏 {report['hidden_cases']} (共 {report['n_total']})"
    )

    sd = report["score_delta"]
    tot_a = format_score(sa.get("score"))
    tot_b = format_score(sb.get("score"))
    dt_str = f"{sd['delta_total']:+.2f}" if sd.get("delta_total") is not None else "-"
    line = f"  总分: {tot_a} -> {tot_b} (Δ总分 {dt_str})"
    if sd.get("delta_pub") is not None:
        line += f" | Δ公开分 {sd['delta_pub']:+.2f} ({sd['pub_a']:.2f} -> {sd['pub_b']:.2f})"
    if sd.get("delta_hid") is not None:
        line += f" | Δ反推隐藏分 {sd['delta_hid']:+.2f} ({sd['hid_a']:.2f} -> {sd['hid_b']:.2f})"
    print(line)

    if report.get("hidden_tbest_signal"):
        print(f"  [HIDDEN SIGNAL] {report['hidden_tbest_signal']}")

    cases = report.get("cases") or []
    if cases:
        print("\n  公开测试点逐点变化:")
        print(f"    {'Case':<6} {'tbest':>8} {'基线 A':>9} {'候选 B':>9} {'Δ耗时':>10} {'Δ%':>8} {'Δ分数':>8}")
        print("    " + "-" * 64)
        for c in cases:
            dt = f"{c['delta_time']:+.2f}" if c.get("delta_time") is not None else "-"
            dp = f"{c['delta_pct']:+.1f}%" if c.get("delta_pct") is not None else "-"
            dpts = f"{c['delta_pts']:+.2f}" if c.get("delta_pts") is not None else "-"
            tag = " *TBest!" if c.get("broke_public_tbest") else ""
            print(
                f"    #{c['idx']:<5} {format_time_val(c.get('tbest')):>8} "
                f"{format_time_val(c.get('time_a')):>9} {format_time_val(c.get('time_b')):>9} "
                f"{dt:>10} {dp:>8} {dpts:>8}{tag}"
            )

    rivals = report.get("rival_deltas") or []
    if rivals:
        dropped = [r for r in rivals if r.get("tbest_hit")]
        shown = dropped or rivals[:5]
        print(f"\n  对手榜单联动（对比 B 提交前后 Top 快照，同步掉分 {len(dropped)} 人）:")
        for r in shown[:8]:
            flag = " [同提交掉分 -> 我方刷新 TBest!]" if r.get("tbest_hit") else ""
            print(
                f"    {_pad_display(r['label'], 22)} #{r.get('rank_before') or '-'}->#{r.get('rank_after') or '-'} | "
                f"{r['score_before']:.2f} -> {r['score_after']:.2f} ({r['delta_score']:+.2f}){flag}"
            )

    cs = report.get("code_summary")
    if isinstance(cs, dict):
        print(
            f"\n  源码变动规模: {len(cs['changed_files'])} 个文件 (+{cs['total_added']} / -{cs['total_removed']} 行)"
        )
        for cf in cs["changed_files"][:8]:
            print(f"    - {cf['path']} (+{cf['added']} / -{cf['removed']})")


def print_elf_report(report: dict[str, Any]) -> None:
    print(f"\nELF 静态检查总状态: [{report['status']}]（共检查 {report['object_count']} 个 .o）")
    for obj in report.get("objects", []):
        print(f"=== [{obj['status']}] {obj['object']} ({obj['file_size_kb']} KB) ===")
        print(
            f"  .text={obj['text_size_kb']} KB (Al={obj['text_align']}) | "
            f".rodata={obj['rodata_bytes']} B | FUNCs={obj['func_count']} | relocs={obj['relocs']}"
        )
        for msg in obj.get("fails", []):
            print(f"  [FAIL] {msg}")
        if obj.get("stale") and obj.get("stale_reason"):
            print(f"  [STALE] {obj['stale_reason']}")
        for msg in obj.get("warns", []):
            print(f"  [WARN] {msg}")
        if obj.get("disasm_note"):
            print(f"  [NOTE] {obj['disasm_note']}")
        for s in obj.get("top_symbols", [])[:6]:
            icp_part = (
                f"  2K_span={s['span_2k']:6d}B (icp>={s['min_icp_pages']:2d})"
                if "span_2k" in s and "min_icp_pages" in s
                else ""
            )
            print(f"    sym {s['size_kb']:6.2f} KB{icp_part}  {s['bind']:6s}  0x{s['addr']:06x}  {s['name']}")
