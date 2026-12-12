"""Offline unit tests for live ranking API, rank --all full pull, multi-account highlighting, and team lookup."""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ohmycannjudge_cli as cli
from omcj.accounts import AccountManager
from omcj.client import CANNJudgeClient


def _make_row(rank, uid, nickname, score, *, team_name=None, times=None, hidden=0, sub_id=None):
    res = []
    for i, t in enumerate(times or []):
        res.append(
            {
                "testcase_id": f"tc-{i + 1}",
                "time": t,
                "precision_ratio": 1,
                "testcase_status": "Pass",
                "score": 0,
            }
        )
    for j in range(hidden):
        res.append({"testcase_id": f"tc-h-{j + 1}", "time": None, "precision_ratio": None, "testcase_status": "Hidden"})
    row = {
        "rank": rank,
        "user_id": uid,
        "user": {"_id": uid, "nickname": nickname, "ID": 1000 + rank, "group_nickname": None},
        "submission_id": sub_id or f"sub-{rank}",
        "submission": {"_id": sub_id or f"sub-{rank}", "status": "Pass", "create_time": "2026-12-07T02:30:00.000Z"},
        "status": "Pass",
        "create_time": "2026-12-07T02:30:00.000Z",
        "score": score,
        "result": res,
    }
    if team_name is not None:
        row["team"] = {"_id": f"team-{rank}", "team_name": team_name}
    return row


def _sample_page(rows, *, total=None, pages=1, current=1, size=20, testcases=None):
    total = len(rows) if total is None else total
    return {
        "total": total,
        "pages": pages,
        "current": current,
        "size": size,
        "rows": rows,
        "total_testcase_count": len(testcases or []),
        "testcases": testcases or [],
    }


def _seed(home: Path, alias: str, uid: str, nickname: str):
    mgr = AccountManager(home=home)
    c = CANNJudgeClient()
    c.user_id = uid
    c.user_info = {"_id": uid, "nickname": nickname}
    c.logged_in_at = time.time()
    c.session.cookies.set("sid", f"tok-{alias}", domain="cannjudge.cn", path="/api")
    mgr.register_login(alias, c, f"{alias}@test.com")


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "omcj-home"
        self.tmp_path = Path(self.temp.name)

    def run_cli(self, *args):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["ohmycannjudge_cli.py", "--home", str(self.home), *args]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main()
        return code, buf.getvalue()

    def test_get_ranking_page_and_legacy_list_compat(self):
        client = CANNJudgeClient()
        page_resp = _sample_page([_make_row(1, "u1", "alice", 95.5)], total=42, pages=3, current=2, size=20)
        client.session.get = Mock(return_value=Mock(status_code=200, json=lambda: page_resp))

        got = client.get_ranking_page("pid-1", page=2, size=20)
        self.assertEqual(got["total"], 42)
        self.assertEqual(got["current"], 2)

        legacy = [{"user_id": "u1", "score": 88.0, "status": "Pass"}]
        client.session.get = Mock(return_value=Mock(status_code=200, json=lambda: legacy))
        wrapped = client.get_ranking_page("pid-1")
        self.assertEqual(wrapped["rows"], legacy)

    def test_rank_all_fetches_every_page_and_highlights_multiple_own_accounts(self):
        _seed(self.home, "main", "u2", "MyMain")
        _seed(self.home, "alt1", "u4", "MyAlt")

        p1 = _sample_page(
            [_make_row(1, "u1", "zqr", 95.0, times=[2.0]), _make_row(2, "u2", "MyMain", 88.0, times=[2.3])],
            total=4,
            pages=2,
            current=1,
            size=100,
            testcases=[{"tbest": 2.0}],
        )
        p2 = _sample_page(
            [_make_row(3, "u3", "bob", 82.0, times=[2.5]), _make_row(4, "u4", "MyAlt", 79.0, times=[2.8])],
            total=4,
            pages=2,
            current=2,
            size=100,
            testcases=[{"tbest": 2.0}],
        )

        export_csv = self.tmp_path / "ranks.csv"
        with patch.object(CANNJudgeClient, "get_ranking_page", side_effect=[p1, p2, p1, p2]):
            code, out = self.run_cli("rank", "--problem-id", "pid-1", "--all", "--me", "--cases", "--export", str(export_csv))
            self.assertEqual(code, 0, out)
            self.assertIn("全量 4/4 条", out)
            self.assertIn("MyMain [main]", out)
            self.assertIn("MyAlt [alt1]", out)
            self.assertIn("己方账号/队伍榜单汇总", out)
            self.assertTrue(export_csv.is_file())
            self.assertIn("MyMain", export_csv.read_text(encoding="utf-8-sig"))

            code_j, out_j = self.run_cli("rank", "--problem-id", "pid-1", "--all", "--me", "--json")
            self.assertEqual(code_j, 0, out_j)
            parsed = json.loads(out_j)
            self.assertTrue(parsed["fetched_all"])
            self.assertEqual(len(parsed["rows"]), 4)
            self.assertEqual([a["alias"] for a in parsed["own_accounts"]], ["main", "alt1"])

    def test_rank_team_lookup_exact_priority_cross_page_and_cases(self):
        # Pure team rows (no user object, only team & submitter) across 2 pages
        p1 = _sample_page(
            [
                {
                    "rank": 1,
                    "team_id": "t1",
                    "team": {"_id": "t1", "team_name": "Ascend_Top1"},
                    "submitter": {"_id": "s1", "nickname": "cap1"},
                    "score": 96.0,
                    "status": "Pass",
                    "submission_id": "sub-t1",
                    "create_time": "2026-12-12T08:00:00Z",
                    "result": [{"testcase_status": "Pass", "time": 2.0}, {"testcase_status": "Pass", "time": 5.0}],
                },
                {
                    "rank": 2,
                    "team_id": "t2",
                    "team": {"_id": "t2", "team_name": "HITSZ_Ascend_Sub"},
                    "submitter": {"_id": "s2", "nickname": "cap2"},
                    "score": 88.0,
                    "status": "Pass",
                    "submission_id": "sub-t2",
                    "create_time": "2026-12-12T08:05:00Z",
                    "result": [{"testcase_status": "Pass", "time": 2.4}, {"testcase_status": "Pass", "time": 6.0}],
                },
            ],
            total=3,
            pages=2,
            current=1,
            size=2,
            testcases=[{"tbest": 2.0}, {"tbest": 5.0}],
        )
        p2 = _sample_page(
            [
                {
                    "rank": 3,
                    "team_id": "t3",
                    "team": {"_id": "t3", "team_name": "HITSZ_Ascend"},
                    "submitter": {"_id": "s3", "nickname": "cap3"},
                    "score": 85.5,
                    "status": "Pass",
                    "submission_id": "sub-t3",
                    "create_time": "2026-12-12T08:10:00Z",
                    "result": [{"testcase_status": "Pass", "time": 2.2}, {"testcase_status": "Pass", "time": 6.5}],
                }
            ],
            total=3,
            pages=2,
            current=2,
            size=2,
            testcases=[{"tbest": 2.0}, {"tbest": 5.0}],
        )

        # Even with --limit 2 (only page 1 shown), --team scans across pages and prioritizes exact match!
        def fake_page(_pid, *, page=1, size=20):
            return p1 if page == 1 else p2

        # Also seed a logged-in account matching rank 1 to prove own_rows does NOT swallow target team output
        _seed(self.home, "main", "s1", "cap1")

        with patch.object(CANNJudgeClient, "get_ranking_page", side_effect=fake_page):
            code, out = self.run_cli("rank", "--problem-id", "pid-team", "--limit", "2", "--team", "HITSZ_Ascend", "--cases")
            self.assertEqual(code, 0, out)
            self.assertIn("按队伍定位结果（共匹配 2 支队伍）", out)
            self.assertIn("#3    HITSZ_Ascend", out)
            self.assertIn("#2    HITSZ_Ascend_Sub", out)
            self.assertIn("可见测试点耗时对比", out)

            code_j, out_j = self.run_cli("rank", "--problem-id", "pid-team", "--limit", "2", "--team", "HITSZ_Ascend", "--json")
            self.assertEqual(code_j, 0, out_j)
            parsed = json.loads(out_j)
            # Exact match HITSZ_Ascend (#3) comes first before substring match HITSZ_Ascend_Sub (#2)
            self.assertEqual(parsed["target_team"]["team"]["team_name"], "HITSZ_Ascend")
            self.assertEqual(len(parsed["matched_teams"]), 2)
            self.assertAlmostEqual(parsed["top1_gap"], -10.5, places=2)

            # With --exact-team, only exact match is returned
            code_e, out_e = self.run_cli(
                "rank", "--problem-id", "pid-team", "--limit", "2", "--team", "HITSZ_Ascend", "--exact-team", "--json"
            )
            self.assertEqual(code_e, 0, out_e)
            parsed_e = json.loads(out_e)
            self.assertEqual(len(parsed_e["matched_teams"]), 1)
            self.assertEqual(parsed_e["matched_teams"][0]["team"]["team_name"], "HITSZ_Ascend")

    def test_default_team_config_enables_me_lookup(self):
        _seed(self.home, "main", "unrelated-uid", "MyUser")
        code, out = self.run_cli("account", "config", "--team", "RocketTeam")
        self.assertEqual(code, 0, out)
        self.assertIn("RocketTeam", out)

        snap1 = _sample_page(
            [
                _make_row(1, "u1", "top1", 95.0, team_name="AlphaTeam"),
                _make_row(2, "u2", "mate", 80.0, team_name="RocketTeam"),
            ],
            total=2,
            pages=1,
            current=1,
            size=20,
        )
        with patch.object(CANNJudgeClient, "get_ranking_page", return_value=snap1):
            code_me, out_me = self.run_cli("rank", "--problem-id", "pid-1", "--me", "--json")
            self.assertEqual(code_me, 0, out_me)
            data = json.loads(out_me)
            self.assertEqual(data["default_team"], "RocketTeam")
            self.assertEqual(data["own_team"]["team"]["team_name"], "RocketTeam")
            self.assertAlmostEqual(data["top1_gap"], -15.0, places=2)

    def test_rank_cases_computes_public_vs_implied_hidden_score_breakdown(self):
        # 3 total cases: 2 public (tbest 3.5, 12.0) + 1 hidden
        # #1: score=95.0, times=[3.5, 12.0] -> public=66.67, implied hidden=28.33
        # #2: score=85.71, times=[3.78, 12.64] -> public=33.3333*(3.5/3.78 + 12/12.64)=62.51, implied hidden=23.20
        page = _sample_page(
            [
                _make_row(1, "u1", "top1", 95.0, team_name="Alpha", times=[3.5, 12.0], hidden=1),
                _make_row(2, "u2", "me", 85.71, team_name="MyTeam", times=[3.78, 12.64], hidden=1),
            ],
            total=2,
            pages=1,
            current=1,
            size=20,
            testcases=[{"tbest": 3.5}, {"tbest": 12.0}, {"tbest": None}],
        )
        with patch.object(CANNJudgeClient, "get_ranking_page", return_value=page):
            code, out = self.run_cli("rank", "--problem-id", "pid-hid", "--team", "MyTeam", "--cases")
        self.assertEqual(code, 0, out)
        self.assertIn("公开分 vs 反推隐藏分", out)
        self.assertIn("公开满分 66.67 / 隐藏满分 33.33", out)
        self.assertIn("公开分  66.67 (/66.67) + 反推隐藏分  28.33 (/33.33)", out)
        self.assertIn("公开分  62.51 (/66.67) + 反推隐藏分  23.20 (/33.33)", out)
        self.assertIn("差距分解 (后者 vs 前者): Δ总分 -9.29 = Δ公开分 -4.16 + Δ隐藏分 -5.13", out)

        # Also verify API format where result[]/testcases[] omit Hidden placeholders and only total_testcase_count reports total
        page_compact = _sample_page(
            [
                _make_row(1, "u1", "top1", 92.0, team_name="Alpha", times=[2.0, 4.0], hidden=0),
                _make_row(2, "u2", "me", 80.0, team_name="MyTeam", times=[2.5, 5.0], hidden=0),
            ],
            total=2,
            pages=1,
            current=1,
            size=20,
            testcases=[{"tbest": 2.0}, {"tbest": 4.0}],
        )
        page_compact["total_testcase_count"] = 5  # 2 public (40 pts) + 3 hidden (60 pts)
        with patch.object(CANNJudgeClient, "get_ranking_page", return_value=page_compact):
            code2, out2 = self.run_cli("rank", "--problem-id", "pid-hid2", "--team", "MyTeam", "--cases")
        self.assertEqual(code2, 0, out2)
        self.assertIn("公开 2 / 隐藏 3", out2)
        self.assertIn("公开满分 40.00 / 隐藏满分 60.00", out2)
        self.assertIn("公开分  40.00 (/40.00) + 反推隐藏分  52.00 (/60.00)", out2)
        self.assertIn("公开分  32.00 (/40.00) + 反推隐藏分  48.00 (/60.00)", out2)
        self.assertIn("差距分解 (后者 vs 前者): Δ总分 -12.00 = Δ公开分 -8.00 + Δ隐藏分 -4.00", out2)


if __name__ == "__main__":
    unittest.main()
