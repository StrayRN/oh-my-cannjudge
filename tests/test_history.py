"""Offline unit tests for submission ledger, project-local snapshots, per-case Top-K, Oracle, and diff."""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ohmycannjudge_cli as cli
from omcj.accounts import AccountManager
from omcj.client import CANNJudgeClient
from omcj.history import HistoryStore
from omcj.project_files import collect_kernel_files


def _make_result(times, *, status="Pass", score=None, hidden=0):
    res = []
    for t in times:
        if t is None:
            res.append({"testcase_status": "Fail", "time": None, "precision_ratio": 0.0, "msg": "mismatch"})
        else:
            res.append({"testcase_status": "Pass", "time": t, "precision_ratio": 1.0, "msg": ""})
    for _ in range(hidden):
        res.append({"testcase_status": "Hidden", "time": None, "precision_ratio": None, "msg": ""})
    out = {"status": status, "result": res, "msg": ""}
    if score is not None:
        out["score"] = score
    return out


class HistoryAndPerCaseBestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "omcj-home"
        self.project_dir = self.root / "my_op_project"
        self.project_dir.mkdir()
        (self.project_dir / "kernel.asc").write_text("// v1 kernel\n", encoding="utf-8")
        (self.project_dir / "main.asc").write_text("// framework\n", encoding="utf-8")
        self.store = HistoryStore(home=self.home)

    def run_cli(self, *args):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["ohmycannjudge_cli.py", "--home", str(self.home), *args]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main()
        return code, buf.getvalue()

    def test_snapshot_lives_in_project_dir_and_does_not_pollute_collection(self):
        payload = {
            "problemId": "prob-1",
            "userId": "u1",
            "_project_type": "npu_kernel_dev",
            "files": [
                {"path": "kernel.asc", "content": "// v1 kernel\n"},
                {"path": "tiling.h", "content": "#define TILE 64\n"},
            ],
        }
        rec = self.store.record_submission(
            problem_id="prob-1",
            submission_id="sub-aaa111",
            account_alias="main",
            user_id="u1",
            problem_title="SpmmSum",
            note="tile64",
            project_dir=self.project_dir,
            payload=payload,
            save_code_snapshot=True,
        )
        expected_snap = self.project_dir / ".ohmycannjudge" / "snapshots" / "sub-aaa111"
        self.assertEqual(Path(rec["snapshot_dir"]), expected_snap.resolve())
        self.assertTrue((expected_snap / "kernel.asc").is_file())
        self.assertTrue((expected_snap / "tiling.h").is_file())
        self.assertTrue((self.project_dir / ".ohmycannjudge" / ".gitignore").is_file())
        self.assertFalse((self.home / "snapshots").exists())

        # Subsequent collect_kernel_files must ignore .ohmycannjudge/
        template = {
            "data": {
                "files": [
                    {"path": "kernel.asc", "content": "// stub", "editable": True},
                    {"path": "main.asc", "content": "// framework\n", "editable": False},
                ]
            }
        }
        collected = collect_kernel_files(self.project_dir, template, "prob-1")
        self.assertEqual([f["path"] for f in collected], ["kernel.asc"])

    def test_per_case_top_k_dominance_oracle_pb_and_diff(self):
        # Sub A wins cases 1, 2, 3; Sub B wins cases 4, 5, 6; Sub C is second-best everywhere
        p_a = {"files": [{"path": "kernel.asc", "content": "// strategy A: small shape fast\n"}]}
        p_b = {"files": [{"path": "kernel.asc", "content": "// strategy B: large shape fast\n"}]}
        p_c = {"files": [{"path": "kernel.asc", "content": "// strategy C: balanced\n"}]}

        self.store.record_submission(
            problem_id="prob-1", submission_id="sub-A", account_alias="main", user_id="u1",
            problem_title="TestOp", note="small_opt", project_dir=self.project_dir, payload=p_a, submitted_at=1000.0
        )
        _, pb_a = self.store.update_from_result(
            "prob-1", "sub-A", _make_result([1.0, 2.0, 3.0, 14.0, 15.0, 16.0], score=80.0, hidden=2)
        )
        self.assertEqual(len(pb_a), 6)  # first record establishes 6 cases

        self.store.record_submission(
            problem_id="prob-1", submission_id="sub-B", account_alias="alt1", user_id="u2",
            note="large_opt", project_dir=self.project_dir, payload=p_b, submitted_at=2000.0
        )
        _, pb_b = self.store.update_from_result(
            "prob-1", "sub-B", _make_result([4.0, 5.0, 6.0, 10.0, 11.0, 12.0], score=85.0, hidden=2)
        )
        # Sub B broke PB on cases 4, 5, 6!
        self.assertEqual([g["idx"] for g in pb_b if g["prev_best"] is not None], [4, 5, 6])

        self.store.record_submission(
            problem_id="prob-1", submission_id="sub-C", account_alias="main", user_id="u1",
            note="balanced", project_dir=self.project_dir, payload=p_c, submitted_at=3000.0
        )
        self.store.update_from_result(
            "prob-1", "sub-C", _make_result([2.0, 3.0, 4.0, 11.0, 12.0, 13.0], score=83.0, hidden=2)
        )

        rank_tcs = [
            {"tbest": 0.9}, {"tbest": 1.8}, {"tbest": 2.7},
            {"tbest": 9.5}, {"tbest": 10.5}, {"tbest": 11.5},
            {"tbest": None}, {"tbest": None},
        ]
        report = self.store.analyze_per_case_best("prob-1", top_k=3, rank_testcases=rank_tcs)
        self.assertEqual(report["visible_cases"], 6)
        self.assertEqual(report["hidden_cases"], 2)

        # Verify cases 1-3 rank order: sub-A < sub-C < sub-B
        for idx in (1, 2, 3):
            top_ids = [item["submission_id"] for item in report["cases"][idx - 1]["top"]]
            self.assertEqual(top_ids, ["sub-A", "sub-C", "sub-B"])

        # Verify cases 4-6 rank order: sub-B < sub-C < sub-A
        for idx in (4, 5, 6):
            top_ids = [item["submission_id"] for item in report["cases"][idx - 1]["top"]]
            self.assertEqual(top_ids, ["sub-B", "sub-C", "sub-A"])

        # Verify dominance ownership
        dom = {d["submission_id"]: d["won_cases"] for d in report["dominance"]}
        self.assertEqual(dom["sub-A"], [1, 2, 3])
        self.assertEqual(dom["sub-B"], [4, 5, 6])
        self.assertNotIn("sub-C", dom)

        # Verify Virtual Oracle fusion ceiling:
        # Oracle = 1+2+3 + 10+11+12 = 39.0; Best single = sub-C (2+3+4+11+12+13 = 45.0)
        oracle = report["oracle"]
        self.assertAlmostEqual(oracle["oracle_total_time"], 39.0, places=3)
        self.assertEqual(oracle["best_single"]["submission_id"], "sub-C")
        self.assertAlmostEqual(oracle["best_single"]["total_time"], 45.0, places=3)
        self.assertAlmostEqual(oracle["potential_gain_time"], 6.0, places=3)
        self.assertAlmostEqual(oracle["tbest_total_time"], 36.9, places=3)

        # Sorting by single case
        by_case4 = self.store.list_submissions("prob-1", sort_by="case:4")
        self.assertEqual([s["submission_id"] for s in by_case4], ["sub-B", "sub-C", "sub-A"])
        by_score = self.store.list_submissions("prob-1", sort_by="score")
        self.assertEqual([s["submission_id"] for s in by_score], ["sub-B", "sub-C", "sub-A"])

        # Diff between sub-A and sub-B snapshots
        diff = self.store.diff_submissions("sub-A", "sub-B", problem_id="prob-1")
        self.assertIn("-// strategy A: small shape fast", diff["unified_diff"])
        self.assertIn("+// strategy B: large shape fast", diff["unified_diff"])

        # CLI rendering smoke check
        code, out = self.run_cli("history", "best", "--problem-id", "prob-1", "--top", "2")
        self.assertEqual(code, 0, out)
        self.assertIn("small_opt", out)
        self.assertIn("large_opt", out)
        self.assertIn("理论融合上限", out)

    def test_snapshot_skips_symlink_and_incomplete_oracle_is_none(self):
        # 1) Symlink inside snapshot dir must not be read
        self.store.record_submission(
            problem_id="prob-2",
            submission_id="sub-sym",
            account_alias="main",
            project_dir=self.project_dir,
            payload={"files": [{"path": "kernel.asc", "content": "// real\n"}]},
        )
        snap_dir = self.project_dir / ".ohmycannjudge" / "snapshots" / "sub-sym"
        secret = self.root / "secret.txt"
        secret.write_text("TOP_SECRET", encoding="utf-8")
        kernel_snap = snap_dir / "kernel.asc"
        kernel_snap.unlink()
        kernel_snap.symlink_to(secret)
        snap_data = self.store.read_snapshot_files("sub-sym", problem_id="prob-2")
        self.assertEqual(snap_data["files"], [])

        # 2) When a public testcase has tbest but zero local passes, oracle_total_time must stay None
        self.store.update_from_result(
            "prob-2",
            "sub-sym",
            {
                "status": "Pass",
                "result": [
                    {"testcase_status": "Pass", "time": 2.0},
                    {"testcase_status": "Fail", "time": None},
                ],
            },
        )
        rep = self.store.analyze_per_case_best(
            "prob-2",
            rank_testcases=[{"tbest": 1.5}, {"tbest": 3.0}],
        )
        self.assertEqual(rep["visible_cases"], 2)
        self.assertEqual(rep["oracle"]["oracle_covered_cases"], 1)
        self.assertIsNone(rep["oracle"]["oracle_total_time"])

    def test_registry_snapshot_preserves_original_paths_and_history_restore(self):
        reg_proj = self.root / "reg_proj"
        code_dir = reg_proj / "code"
        (code_dir / "op_host").mkdir(parents=True)
        (code_dir / "op_kernel").mkdir(parents=True)
        (code_dir / "op_kernel" / "add_tiling.h").write_text("// tiling v1\n", encoding="utf-8")
        (code_dir / "op_host" / "add_host.cpp").write_text("// host v1\n", encoding="utf-8")
        (code_dir / "op_kernel" / "add_kernel.cpp").write_text("// kernel v1\n", encoding="utf-8")

        payload = {
            "problemId": "prob-reg",
            "userId": "u1",
            "tiling_h": "// tiling v1\n",
            "tiling_key_h": "",
            "host_cpp": "// host v1\n",
            "kernel_cpp": "// kernel v1\n",
            "_project_type": "registry",
            "_source_paths": {
                "tiling_h": "op_kernel/add_tiling.h",
                "host_cpp": "op_host/add_host.cpp",
                "kernel_cpp": "op_kernel/add_kernel.cpp",
            },
        }
        rec = self.store.record_submission(
            problem_id="prob-reg",
            submission_id="sub-reg-1",
            account_alias="main",
            project_dir=reg_proj,
            payload=payload,
        )
        snap_dir = Path(rec["snapshot_dir"])
        self.assertTrue((snap_dir / "op_kernel" / "add_kernel.cpp").is_file())
        self.assertTrue((snap_dir / "op_host" / "add_host.cpp").is_file())
        meta = json.loads((snap_dir / "snapshot.json").read_text(encoding="utf-8"))
        orig_paths = {f["original_path"] for f in meta["files"]}
        self.assertEqual(orig_paths, {"op_kernel/add_tiling.h", "op_host/add_host.cpp", "op_kernel/add_kernel.cpp"})

        # Mutate working copy to v2
        (code_dir / "op_kernel" / "add_kernel.cpp").write_text("// kernel v2 broken\n", encoding="utf-8")

        # Still Pending -> restore blocked without --force
        code_blk, out_blk = self.run_cli("history", "restore", "sub-reg-1", "--project-dir", str(reg_proj))
        self.assertEqual(code_blk, 1)
        self.assertIn("--force", out_blk)
        self.assertEqual((code_dir / "op_kernel" / "add_kernel.cpp").read_text(encoding="utf-8"), "// kernel v2 broken\n")

        # --dry-run with --force previews without writing
        code_dry, out_dry = self.run_cli(
            "history", "restore", "sub-reg-1", "--project-dir", str(reg_proj), "--force", "--dry-run"
        )
        self.assertEqual(code_dry, 0, out_dry)
        self.assertIn("预检", out_dry)
        self.assertEqual((code_dir / "op_kernel" / "add_kernel.cpp").read_text(encoding="utf-8"), "// kernel v2 broken\n")

        # Mark submission Pass -> restore works without --force and resolves code/ automatically
        self.store.update_from_result("prob-reg", "sub-reg-1", _make_result([2.0], status="Pass", score=90.0))
        code_ok, out_ok = self.run_cli("history", "restore", "sub-reg-1", "--project-dir", str(reg_proj))
        self.assertEqual(code_ok, 0, out_ok)
        self.assertEqual((code_dir / "op_kernel" / "add_kernel.cpp").read_text(encoding="utf-8"), "// kernel v1\n")

        # Symlink destination in project_dir must be rejected without clobbering target
        outside = self.root / "outside.cpp"
        outside.write_text("KEEP_SAFE", encoding="utf-8")
        (code_dir / "op_kernel" / "add_kernel.cpp").unlink()
        (code_dir / "op_kernel" / "add_kernel.cpp").symlink_to(outside)
        code_sym, out_sym = self.run_cli("history", "restore", "sub-reg-1", "--project-dir", str(reg_proj))
        self.assertEqual(code_sym, 1)
        self.assertIn("符号链接", out_sym)
        self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP_SAFE")

    def test_query_backfills_score_and_history_sync_refreshes_pending_and_missing_scores(self):
        mgr = AccountManager(home=self.home)
        c = CANNJudgeClient()
        c.user_id = "u1"
        c.user_info = {"_id": "u1", "nickname": "MyUser"}
        c.logged_in_at = time.time()
        c.session.cookies.set("sid", "tok-1", domain="cannjudge.cn", path="/api")
        mgr.register_login("main", c, "main@test.com")

        # Seed two local submissions: sub-async (Pending) and sub-noscore (Pass, score=None)
        self.store.record_submission(
            problem_id="prob-sync", submission_id="sub-async", account_alias="main", user_id="u1", note="async_v1"
        )
        self.store.record_submission(
            problem_id="prob-sync", submission_id="sub-noscore", account_alias="main", user_id="u1", note="old_pass"
        )
        self.store.update_from_result("prob-sync", "sub-noscore", _make_result([3.0], status="Pass"))

        rank_page = {
            "total": 2,
            "pages": 1,
            "current": 1,
            "size": 100,
            "total_testcase_count": 1,
            "testcases": [{"tbest": 1.8}],
            "rows": [
                {"rank": 1, "user_id": "u0", "user": {"_id": "u0", "nickname": "top1"}, "score": 98.0, "status": "Pass", "submission_id": "sub-top1"},
                {"rank": 2, "user_id": "u1", "user": {"_id": "u1", "nickname": "MyUser"}, "score": 91.25, "status": "Pass", "submission_id": "sub-async"},
            ],
        }
        # 1) `query` backfills score for sub-async directly
        with patch.object(CANNJudgeClient, "get_submission", return_value=_make_result([2.0], status="Pass")), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=rank_page):
            code_q, out_q = self.run_cli("query", "--submission-id", "sub-async")
        self.assertEqual(code_q, 0, out_q)
        sub_after_q = self.store.find_submission("sub-async", problem_id="prob-sync")
        self.assertEqual(sub_after_q["status"], "Pass")
        self.assertAlmostEqual(sub_after_q["score"], 91.25, places=2)

        # 2) `history sync` refreshes another Pending submission AND backfills missing-score Pass in one pull
        self.store.record_submission(
            problem_id="prob-sync", submission_id="sub-pend2", account_alias="main", user_id="u1", note="pend2"
        )
        rank_page_sync = {
            "total": 2,
            "pages": 1,
            "current": 1,
            "size": 100,
            "total_testcase_count": 1,
            "testcases": [{"tbest": 1.8}],
            "rows": [
                {"rank": 1, "user_id": "u1", "user": {"_id": "u1", "nickname": "MyUser"}, "score": 94.5, "status": "Pass", "submission_id": "sub-pend2"},
                {"rank": 2, "user_id": "u1", "user": {"_id": "u1", "nickname": "MyUser"}, "score": 84.0, "status": "Pass", "submission_id": "sub-noscore"},
            ],
        }
        with patch.object(CANNJudgeClient, "get_submission", return_value=_make_result([1.9], status="Pass")) as mock_get, \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=rank_page_sync) as mock_rank:
            code_s, out_s = self.run_cli("history", "sync", "--problem-id", "prob-sync", "--json")
        self.assertEqual(code_s, 0, out_s)
        # Only sub-pend2 was Pending so get_submission called once; rank fetched once for both
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(mock_rank.call_count, 1)
        sync_data = json.loads(out_s)
        self.assertEqual(sync_data["checked"], 2)
        self.assertAlmostEqual(self.store.find_submission("sub-pend2", problem_id="prob-sync")["score"], 94.5, places=2)
        self.assertAlmostEqual(self.store.find_submission("sub-noscore", problem_id="prob-sync")["score"], 84.0, places=2)

    def test_history_import_preserves_create_time_and_saves_filtered_snapshots(self):
        mgr = AccountManager(home=self.home)
        c = CANNJudgeClient()
        c.user_id = "u1"
        c.user_info = {"_id": "u1", "nickname": "MyUser"}
        c.logged_in_at = time.time()
        c.session.cookies.set("sid", "tok-1", domain="cannjudge.cn", path="/api")
        mgr.register_login("main", c, "main@test.com")

        # 1) gitcode_template_noopapi submission with 3 editable + 2 readonly files AND legacy host_cpp/kernel_cpp
        noopapi_older = {
            "status": "Pass",
            "create_time": "2026-11-26T17:15:10.801Z",
            "can_view_code": True,
            "host_cpp": "// legacy mirror must be ignored when files exists\n",
            "kernel_cpp": "// legacy mirror\n",
            "files": [
                {"path": "op_host/CMakeLists.txt", "editable": False, "content": "# readonly\n"},
                {"path": "op_host/dw_tiling.cpp", "editable": True, "content": "// tiling v1\n"},
                {"path": "op_kernel/dw.cpp", "editable": True, "content": "// kernel v1\n"},
                {"path": "build.sh", "editable": False, "content": "#!/bin/bash\n"},
            ],
            "result": [{"testcase_status": "Pass", "time": 5.0, "precision_ratio": 1.0}],
        }
        noopapi_newer = {
            "status": "Pass",
            "create_time": "2026-12-07T03:38:53.077Z",
            "can_view_code": True,
            "files": [
                {"path": "op_host/CMakeLists.txt", "editable": False, "content": "# readonly\n"},
                {"path": "op_host/dw_tiling.cpp", "editable": True, "content": "// tiling v2\n"},
                {"path": "op_kernel/dw.cpp", "editable": True, "content": "// kernel v2\n"},
            ],
            "result": [{"testcase_status": "Pass", "time": 3.0, "precision_ratio": 1.0}],
        }
        empty_rank = {"total": 0, "pages": 1, "current": 1, "size": 100, "rows": [], "total_testcase_count": 1, "testcases": []}

        # Import NEWER first (into ~/.ohmycannjudge/snapshots/), then OLDER (into --project-dir)
        dw_proj = self.root / "dw_proj"
        (dw_proj / "code" / "op_host").mkdir(parents=True)
        (dw_proj / "code" / "op_kernel").mkdir(parents=True)
        (dw_proj / "code" / "op_host" / "dw_tiling.cpp").write_text("// dirty\n", encoding="utf-8")
        (dw_proj / "code" / "op_kernel" / "dw.cpp").write_text("// dirty\n", encoding="utf-8")

        with patch.object(CANNJudgeClient, "get_submission", side_effect=[noopapi_newer, noopapi_older]), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=empty_rank):
            code1, out1 = self.run_cli("history", "import", "--problem-id", "prob-dw", "--submission-id", "sub-new", "--note", "v2")
            code2, out2 = self.run_cli(
                "history", "import", "--problem-id", "prob-dw", "--submission-id", "sub-old",
                "--project-dir", str(dw_proj), "--note", "v1"
            )
        self.assertEqual(code1, 0, out1)
        self.assertEqual(code2, 0, out2)
        self.assertIn("线上源码快照已保存", out1)

        # Sorting by time must follow server create_time (sub-new > sub-old), not import order
        ordered = self.store.list_submissions("prob-dw", sort_by="time")
        self.assertEqual([s["submission_id"] for s in ordered], ["sub-new", "sub-old"])
        self.assertGreater(ordered[0]["submitted_at"], ordered[1]["submitted_at"])

        # Snapshots contain ONLY editable files (no CMakeLists.txt, no build.sh, no flat host.cpp)
        snap_new = self.store.read_snapshot_files("sub-new", problem_id="prob-dw")
        self.assertEqual([f["path"] for f in snap_new["files"]], ["op_host/dw_tiling.cpp", "op_kernel/dw.cpp"])
        self.assertTrue(Path(snap_new["snapshot_dir"]).is_relative_to((self.home / "snapshots").resolve()))

        snap_old = self.store.read_snapshot_files("sub-old", problem_id="prob-dw")
        self.assertEqual([f["path"] for f in snap_old["files"]], ["op_host/dw_tiling.cpp", "op_kernel/dw.cpp"])
        self.assertTrue(Path(snap_old["snapshot_dir"]).is_relative_to((dw_proj / ".ohmycannjudge" / "snapshots").resolve()))

        # diff and restore work seamlessly on imported snapshots!
        diff = self.store.diff_submissions("sub-old", "sub-new", problem_id="prob-dw")
        self.assertIn("-// kernel v1", diff["unified_diff"])
        self.assertIn("+// kernel v2", diff["unified_diff"])

        code_r, out_r = self.run_cli("history", "restore", "sub-new", "--project-dir", str(dw_proj))
        self.assertEqual(code_r, 0, out_r)
        self.assertEqual((dw_proj / "code" / "op_kernel" / "dw.cpp").read_text(encoding="utf-8"), "// kernel v2\n")

        # 2) Traditional registry import (no files field; ignores redundant tiling_key_cpp)
        reg_resp = {
            "status": "Pass",
            "create_time": "2026-12-01T10:00:00Z",
            "can_view_code": True,
            "tiling_h": "// reg tiling\n",
            "tiling_key_h": "// reg key\n",
            "tiling_key_cpp": "// redundant mirror\n",
            "host_cpp": "// reg host\n",
            "kernel_cpp": "// reg kernel\n",
            "result": [{"testcase_status": "Pass", "time": 4.0}],
        }
        with patch.object(CANNJudgeClient, "get_submission", return_value=reg_resp), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=empty_rank):
            code_reg, out_reg = self.run_cli("history", "import", "--problem-id", "prob-reg2", "--submission-id", "sub-reg-imp")
        self.assertEqual(code_reg, 0, out_reg)
        snap_reg = self.store.read_snapshot_files("sub-reg-imp", problem_id="prob-reg2")
        self.assertEqual(
            [f["path"] for f in snap_reg["files"]],
            ["tiling.h", "tiling_key.h", "host.cpp", "kernel.cpp"],
        )

    def test_history_ab_attribution_and_rival_drop_hidden_tbest_signal(self):
        self.store.record_submission(
            problem_id="prob-ab",
            submission_id="sub-A",
            account_alias="main",
            user_id="u-me",
            note="base_v1",
            project_dir=self.project_dir,
            payload={"files": [{"path": "kernel.asc", "content": "// v1\n"}]},
            submitted_at=1000.0,
        )
        self.store.update_from_result(
            "prob-ab",
            "sub-A",
            _make_result([10.0, 20.0], status="Pass", score=70.0, hidden=2),
        )

        rank_before_b = {
            "own_team": "MyTeam",
            "total_testcase_count": 4,
            "testcases_tbest": [10.0, 20.0],
            "top": [
                {"rank": 1, "user_id": "u-r1", "team_name": "TopRival", "nickname": "r1", "score": 92.0, "submission_id": "sub-r1"},
                {"rank": 2, "user_id": "u-me", "team_name": "MyTeam", "nickname": "me", "score": 70.0, "submission_id": "sub-A"},
            ],
        }
        rank_after_b = {
            "own_team": "MyTeam",
            "total_testcase_count": 4,
            "testcases_tbest": [10.0, 20.0],
            "top": [
                {"rank": 1, "user_id": "u-r1", "team_name": "TopRival", "nickname": "r1", "score": 88.5, "submission_id": "sub-r1"},
                {"rank": 2, "user_id": "u-me", "team_name": "MyTeam", "nickname": "me", "score": 82.0, "submission_id": "sub-B"},
            ],
        }
        self.store.record_submission(
            problem_id="prob-ab",
            submission_id="sub-B",
            account_alias="main",
            user_id="u-me",
            note="hid_opt",
            project_dir=self.project_dir,
            payload={
                "files": [
                    {"path": "kernel.asc", "content": "// v2\n"},
                    {"path": "h1.h", "content": "// h1\n"},
                    {"path": "h2.h", "content": "// h2\n"},
                ]
            },
            submitted_at=2000.0,
            rank_before=rank_before_b,
        )
        self.store.update_from_result(
            "prob-ab",
            "sub-B",
            _make_result([10.0, 20.0], status="Pass", score=82.0, hidden=2),
            rank_after=rank_after_b,
        )

        code_j, out_j = self.run_cli("history", "ab", "sub-A", "sub-B", "--json")
        self.assertEqual(code_j, 0, out_j)
        rep = json.loads(out_j)
        self.assertAlmostEqual(rep["score_delta"]["delta_total"], 12.0, places=3)
        self.assertAlmostEqual(rep["score_delta"]["delta_pub"], 0.0, places=3)
        self.assertAlmostEqual(rep["score_delta"]["delta_hid"], 12.0, places=3)
        self.assertIn("确认刷新至少 1 个隐藏点全局 TBest", rep["hidden_tbest_signal"])
        self.assertEqual(len(rep["rival_deltas"]), 1)
        self.assertTrue(rep["rival_deltas"][0]["tbest_hit"])
        self.assertAlmostEqual(rep["rival_deltas"][0]["delta_score"], -3.5, places=3)
        self.assertEqual(len(rep["code_summary"]["changed_files"]), 3)
        self.assertNotIn("bundled_warning", rep["code_summary"])

        code_t, out_t = self.run_cli("history", "ab", "sub-A", "sub-B")
        self.assertEqual(code_t, 0, out_t)
        self.assertIn("HIDDEN SIGNAL", out_t)
        self.assertIn("TopRival", out_t)

    def test_history_ab_public_tbest_break_does_not_fabricate_hidden_regression(self):
        # A ran [10.0, 20.0] when TBest=[10.0, 20.0] -> pub=50.0, hid=20.0, total=70.0
        rank_after_a = {
            "own_team": "MyTeam",
            "total_testcase_count": 4,
            "testcases_tbest": [10.0, 20.0],
            "top": [],
        }
        self.store.record_submission(
            problem_id="prob-tbest",
            submission_id="sub-tA",
            account_alias="main",
            user_id="u-me",
            note="a",
            project_dir=self.project_dir,
            payload={"files": [{"path": "kernel.asc", "content": "// a\n"}]},
            submitted_at=1000.0,
        )
        self.store.update_from_result(
            "prob-tbest",
            "sub-tA",
            _make_result([10.0, 20.0], status="Pass", score=70.0, hidden=2),
            rank_after=rank_after_a,
        )
        # B breaks public case #1 TBest (10.0 -> 5.0); hidden is unchanged (20.0) -> total stays 70.0
        rank_after_b = {
            "own_team": "MyTeam",
            "total_testcase_count": 4,
            "testcases_tbest": [5.0, 20.0],
            "top": [],
        }
        self.store.record_submission(
            problem_id="prob-tbest",
            submission_id="sub-tB",
            account_alias="main",
            user_id="u-me",
            note="b",
            project_dir=self.project_dir,
            payload={"files": [{"path": "kernel.asc", "content": "// b\n"}]},
            submitted_at=2000.0,
            rank_before=rank_after_a,
        )
        self.store.update_from_result(
            "prob-tbest",
            "sub-tB",
            _make_result([5.0, 20.0], status="Pass", score=70.0, hidden=2),
            rank_after=rank_after_b,
        )

        rep = self.store.compare_ab("sub-tA", "sub-tB", problem_id="prob-tbest")
        sd = rep["score_delta"]
        self.assertEqual(sd["public_tbest_broken_cases"], [1])
        self.assertAlmostEqual(sd["hid_a"], 20.0, places=3)
        self.assertAlmostEqual(sd["hid_b"], 20.0, places=3)
        self.assertAlmostEqual(sd["delta_hid"], 0.0, places=3)
        self.assertAlmostEqual(sd["delta_pub_same_tbest"], 12.5, places=3)

    def test_no_wait_captures_rank_before_sync_saves_rank_after_and_ab_fallback_consistent(self):
        mgr = AccountManager(home=self.home)
        c = CANNJudgeClient()
        c.user_id = "u-me"
        c.user_info = {"_id": "u-me", "nickname": "Me"}
        c.logged_in_at = time.time()
        c.session.cookies.set("sid", "tok-1", domain="cannjudge.cn", path="/api")
        mgr.register_login("main", c, "me@test.com")
        mgr.set_default_team("MyTeam")

        # 1) submit --no-wait captures rank_before; subsequent history sync captures rank_after
        page_before = {
            "total": 2,
            "pages": 1,
            "current": 1,
            "size": 100,
            "total_testcase_count": 2,
            "testcases": [{"tbest": 10.0}, {"tbest": None}],
            "rows": [
                {"rank": 1, "user_id": "u-r1", "team": {"team_name": "Rival"}, "score": 90.0, "status": "Pass", "submission_id": "sub-r1"},
                {"rank": 2, "user_id": "u-me", "team": {"team_name": "MyTeam"}, "score": 70.0, "status": "Pass", "submission_id": "sub-prev"},
            ],
        }
        page_after = {
            "total": 2,
            "pages": 1,
            "current": 1,
            "size": 100,
            "total_testcase_count": 2,
            "testcases": [{"tbest": 10.0}, {"tbest": None}],
            "rows": [
                {"rank": 1, "user_id": "u-r1", "team": {"team_name": "Rival"}, "score": 86.0, "status": "Pass", "submission_id": "sub-r1"},
                {"rank": 2, "user_id": "u-me", "team": {"team_name": "MyTeam"}, "score": 80.0, "status": "Pass", "submission_id": "sub-nw"},
            ],
        }
        tpl = {
            "data": {
                "files": [
                    {"path": "kernel.asc", "content": "// stub", "editable": True},
                    {"path": "main.asc", "content": "// framework\n", "editable": False},
                ]
            }
        }
        with patch.object(CANNJudgeClient, "get_problem", return_value={"_id": "prob-nw", "title": "Op", "code_template": "npu_kernel_dev"}), \
                patch.object(CANNJudgeClient, "get_template", return_value=tpl), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=page_before) as mock_rp, \
                patch.object(CANNJudgeClient, "submit_payload", return_value="sub-nw"):
            code_sub, out_sub = self.run_cli(
                "submit", "--problem-id", "prob-nw", "--project-dir", str(self.project_dir), "--no-wait"
            )
        self.assertEqual(code_sub, 0, out_sub)
        # --no-wait must only fetch a lightweight 10-row page, not 100 rows
        mock_rp.assert_called_once_with("prob-nw", page=1, size=10)
        rec_nw = self.store.find_submission("sub-nw", problem_id="prob-nw")
        self.assertIsNotNone(rec_nw.get("rank_before"))
        self.assertEqual(rec_nw["rank_before"]["top"][0]["score"], 90.0)

        with patch.object(CANNJudgeClient, "get_submission", return_value=_make_result([10.0], status="Pass", hidden=1)), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=page_after):
            code_sy, out_sy = self.run_cli("history", "sync", "--problem-id", "prob-nw")
        self.assertEqual(code_sy, 0, out_sy)
        rec_nw_after = self.store.find_submission("sub-nw", problem_id="prob-nw")
        self.assertIsNotNone(rec_nw_after.get("rank_after"))
        self.assertEqual(rec_nw_after["rank_after"]["top"][0]["score"], 86.0)

        # Batch-syncing >= 2 pending submissions at once must backfill scores WITHOUT stamping a shared delayed rank_after
        self.store.record_submission(problem_id="prob-batch", submission_id="sub-b1", account_alias="main", user_id="u-me")
        self.store.record_submission(problem_id="prob-batch", submission_id="sub-b2", account_alias="main", user_id="u-me")
        page_batch = {
            "total": 2,
            "pages": 1,
            "current": 1,
            "size": 100,
            "total_testcase_count": 2,
            "testcases": [{"tbest": 10.0}, {"tbest": None}],
            "rows": [
                {"rank": 1, "user_id": "u-me", "team": {"team_name": "MyTeam"}, "score": 88.0, "status": "Pass", "submission_id": "sub-b2"},
                {"rank": 2, "user_id": "u-me", "team": {"team_name": "MyTeam"}, "score": 81.0, "status": "Pass", "submission_id": "sub-b1"},
            ],
        }
        with patch.object(CANNJudgeClient, "get_submission", return_value=_make_result([10.0], status="Pass", hidden=1)), \
                patch.object(CANNJudgeClient, "get_ranking_page", return_value=page_batch):
            code_bs, out_bs = self.run_cli("history", "sync", "--problem-id", "prob-batch")
        self.assertEqual(code_bs, 0, out_bs)
        b1 = self.store.find_submission("sub-b1", problem_id="prob-batch")
        b2 = self.store.find_submission("sub-b2", problem_id="prob-batch")
        self.assertAlmostEqual(b1["score"], 81.0, places=2)
        self.assertAlmostEqual(b2["score"], 88.0, places=2)
        self.assertIsNone(b1.get("rank_after"))
        self.assertIsNone(b2.get("rank_after"))

        # 2) When rec_b lacks rank_before and falls back to rec_a.rank_after, breaking PUBLIC TBest must NOT falsely claim hidden-only TBest
        self.store.record_submission(problem_id="prob-fb", submission_id="sub-fbA", account_alias="main", user_id="u-me", submitted_at=1000.0)
        self.store.update_from_result(
            "prob-fb",
            "sub-fbA",
            _make_result([10.0], status="Pass", score=70.0, hidden=1),
            rank_after={
                "own_team": "MyTeam",
                "total_testcase_count": 2,
                "testcases_tbest": [10.0],
                "top": [{"rank": 1, "user_id": "u-r1", "team_name": "Rival", "score": 90.0, "submission_id": "sub-r1"}],
            },
        )
        self.store.record_submission(problem_id="prob-fb", submission_id="sub-fbB", account_alias="main", user_id="u-me", submitted_at=2000.0)
        self.store.update_from_result(
            "prob-fb",
            "sub-fbB",
            _make_result([5.0], status="Pass", score=75.0, hidden=1),
            rank_after={
                "own_team": "MyTeam",
                "total_testcase_count": 2,
                "testcases_tbest": [5.0],
                "top": [{"rank": 1, "user_id": "u-r1", "team_name": "Rival", "score": 78.0, "submission_id": "sub-r1"}],
            },
        )
        ab_fb = self.store.compare_ab("sub-fbA", "sub-fbB", problem_id="prob-fb")
        self.assertEqual(ab_fb["score_delta"]["public_tbest_broken_cases"], [1])
        self.assertNotIn("确认刷新至少 1 个隐藏点全局 TBest", ab_fb["hidden_tbest_signal"] or "")
        self.assertIn("公开点 TBest 刷新: #1", ab_fb["hidden_tbest_signal"] or "")


if __name__ == "__main__":
    unittest.main()
