"""Offline unit tests for multi-account pool, pinned/auto/disabled routing, and 183s cooldown engine."""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ohmycannjudge_cli as cli
from omcj.accounts import AccountManager, CooldownBlockedError, DEFAULT_COOLDOWN_SECONDS
from omcj.client import CANNJudgeClient, CANNJudgeError


def _seed_account(manager: AccountManager, alias: str, user_id: str, nickname: str, email: str = "a@example.com"):
    client = CANNJudgeClient()
    client.user_id = user_id
    client.user_info = {"_id": user_id, "nickname": nickname}
    client.logged_in_at = time.time()
    client.session.cookies.set("sid", f"cookie-{alias}", domain="cannjudge.cn", path="/api")
    return manager.register_login(alias, client, email)


class AccountPoolTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "omcj-home"
        self.manager = AccountManager(home=self.home)

    def run_cli(self, *args):
        buf = io.StringIO()
        with patch.object(sys, "argv", ["ohmycannjudge_cli.py", "--home", str(self.home), *args]), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main()
        return code, buf.getvalue()

    def test_default_cooldown_is_183_seconds(self):
        self.assertEqual(DEFAULT_COOLDOWN_SECONDS, 183)
        self.assertEqual(self.manager.get_config_summary()["cooldown_seconds"], 183)

    def test_auto_rotate_lru_and_cooldown_blocking(self):
        t0 = 1_700_000_000.0
        _seed_account(self.manager, "acc1", "u1", "Nick1", "u1@test.com")
        _seed_account(self.manager, "acc2", "u2", "Nick2", "u2@test.com")

        # Initially picks acc1 (alphabetical tie-break among never-submitted)
        chosen1 = self.manager.select_for_submit(now=t0)
        self.assertEqual(chosen1.alias, "acc1")
        self.manager.record_submit("acc1", "sub-1", "prob-1", submitted_at=t0)

        # Immediately after acc1 submits, auto-rotate switches to acc2
        chosen2 = self.manager.select_for_submit(now=t0 + 10)
        self.assertEqual(chosen2.alias, "acc2")
        self.manager.record_submit("acc2", "sub-2", "prob-1", submitted_at=t0 + 10)

        # Both in 183s CD -> raises CooldownBlockedError pointing to fastest ready (acc1)
        with self.assertRaises(CooldownBlockedError) as ctx:
            self.manager.select_for_submit(now=t0 + 50)
        self.assertEqual(ctx.exception.next_account.alias, "acc1")
        self.assertAlmostEqual(ctx.exception.wait_seconds, 133.0, places=2)
        self.assertEqual(len(ctx.exception.candidates), 2)

        # At t0 + 183, acc1 is ready while acc2 still has 10s left
        chosen3 = self.manager.select_for_submit(now=t0 + 183.0)
        self.assertEqual(chosen3.alias, "acc1")

        # At t0 + 250 both are ready, acc1 was submitted earlier so LRU picks acc1 again
        chosen4 = self.manager.select_for_submit(now=t0 + 250.0)
        self.assertEqual(chosen4.alias, "acc1")

    def test_pinned_mode_and_unpin(self):
        t0 = 1_700_000_000.0
        _seed_account(self.manager, "main", "u1", "Main")
        _seed_account(self.manager, "alt1", "u2", "Alt1")

        self.manager.pin("main")
        self.assertEqual(self.manager.select_for_submit(now=t0).alias, "main")
        self.manager.record_submit("main", "sub-1", "prob-1", submitted_at=t0)

        # Even though alt1 is ready, pinned mode stays locked to main and blocks on CD
        with self.assertRaises(CooldownBlockedError) as ctx:
            self.manager.select_for_submit(now=t0 + 20)
        self.assertEqual(ctx.exception.mode, "pinned")
        self.assertEqual(ctx.exception.next_account.alias, "main")
        self.assertAlmostEqual(ctx.exception.wait_seconds, 163.0, places=2)

        # Explicit override still allows submitting with alt1
        self.assertEqual(self.manager.select_for_submit("alt1", now=t0 + 20).alias, "alt1")

        # Unpinning returns to auto-rotate and immediately picks alt1
        self.manager.set_mode_auto()
        self.assertEqual(self.manager.select_for_submit(now=t0 + 20).alias, "alt1")

    def test_disabled_account_hard_lock_and_auto_unpin(self):
        t0 = 1_700_000_000.0
        _seed_account(self.manager, "main", "u1", "Main")
        _seed_account(self.manager, "alt1", "u2", "Alt1")

        self.manager.pin("main")
        state, unpinned = self.manager.disable("main")
        self.assertFalse(state.enabled)
        self.assertTrue(unpinned)
        self.assertEqual(self.manager.get_config_summary()["routing_mode"], "auto")

        # Auto-rotate skips disabled main and picks alt1
        self.assertEqual(self.manager.select_for_submit(now=t0).alias, "alt1")

        # Hard-lock: explicit submit on disabled main is rejected
        with self.assertRaises(CANNJudgeError) as ctx:
            self.manager.select_for_submit("main", now=t0)
        self.assertIn("禁用", str(ctx.exception))

        # Cannot pin a disabled account
        with self.assertRaises(CANNJudgeError):
            self.manager.pin("main")

        # Re-enabling allows both pin and submit
        self.manager.enable("main")
        self.assertEqual(self.manager.select_for_submit("main", now=t0).alias, "main")

    def test_manual_cooldown_calibration_and_reset(self):
        t0 = 1_700_000_000.0
        _seed_account(self.manager, "acc1", "u1", "Nick1")

        st = self.manager.set_manual_cooldown("acc1", 90, now=t0)
        self.assertAlmostEqual(st.cooldown_remaining, 90.0, places=1)
        with self.assertRaises(CooldownBlockedError) as ctx:
            self.manager.select_for_submit("acc1", now=t0 + 30)
        self.assertAlmostEqual(ctx.exception.wait_seconds, 60.0, places=1)

        st_reset = self.manager.set_manual_cooldown("acc1", None, now=t0 + 30)
        self.assertEqual(st_reset.cooldown_remaining, 0.0)
        self.assertEqual(self.manager.select_for_submit("acc1", now=t0 + 30).alias, "acc1")

    def test_cli_account_subcommands_and_wait_cd(self):
        _seed_account(self.manager, "main", "u1", "Main")
        _seed_account(self.manager, "alt1", "u2", "Alt1")

        code, out = self.run_cli("account", "pin", "main")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("account", "disable", "alt1")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("account", "note", "main", "主账号")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("account", "list", "--json")
        self.assertEqual(code, 0, out)
        data = json.loads(out)
        self.assertEqual(data["routing_mode"], "pinned")
        self.assertEqual(data["pinned_account"], "main")
        by_alias = {a["alias"]: a for a in data["accounts"]}
        self.assertEqual(by_alias["main"]["policy"], "PINNED")
        self.assertEqual(by_alias["main"]["note"], "主账号")
        self.assertEqual(by_alias["alt1"]["policy"], "DISABLED")

        # Verify --wait-cd waits until cooldown finishes
        self.manager.record_submit("main", "sub-0", "prob-1", submitted_at=time.time() - 180.0)
        calls = {"n": 0}
        orig_select = AccountManager.select_for_submit

        def fake_select(self_mgr, explicit=None, *, now=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return orig_select(self_mgr, explicit, now=time.time())
            return orig_select(self_mgr, explicit, now=time.time() + 200.0)

        with patch.object(AccountManager, "select_for_submit", fake_select), patch.object(cli.time, "sleep") as mock_sleep:
            chosen = cli._wait_for_cooldown(self.manager, None)
        self.assertEqual(chosen.alias, "main")
        self.assertTrue(mock_sleep.called)

    def test_cooldown_seconds_rejects_bool(self):
        with self.assertRaises(CANNJudgeError):
            self.manager.set_cooldown_seconds(True)
        with self.assertRaises(CANNJudgeError):
            self.manager.set_cooldown_seconds(False)

    def test_submit_max_wait_default_timeout_hint_and_429_cooldown_calibration(self):
        parser = cli.build_parser()
        parsed = parser.parse_args(["submit", "--problem-id", "p1", "--project-dir", "."])
        self.assertEqual(parsed.max_wait, 420)

        _seed_account(self.manager, "acc1", "u1", "Nick1", "u1@test.com")
        _seed_account(self.manager, "acc2", "u2", "Nick2", "u2@test.com")

        proj = Path(self.temp.name) / "proj"
        proj.mkdir()
        (proj / "kernel.asc").write_text("// k\n", encoding="utf-8")
        (proj / "main.asc").write_text("// f\n", encoding="utf-8")

        # 1) HTTP 429 with data.retry_after_seconds calibrates exact CD on acc1, does NOT retry, and suggests ready acc2
        resp_429 = requests.Response()
        resp_429.status_code = 429
        resp_429._content = b'{"data": {"retry_after_seconds": 67}}'
        err_429 = requests.HTTPError("429 Too Many Requests", response=resp_429)

        with patch.object(CANNJudgeClient, "prepare_submission", return_value={"problemId": "p1", "userId": "u1", "files": [{"path": "kernel.asc", "content": "// k\n"}], "_project_type": "npu_kernel_dev"}), \
                patch.object(CANNJudgeClient, "submit_payload", side_effect=err_429) as mock_sub:
            code_429, out_429 = self.run_cli("submit", "--problem-id", "p1", "--project-dir", str(proj), "--no-rank")
        self.assertEqual(code_429, 1)
        self.assertEqual(mock_sub.call_count, 1)  # never auto-retries write submit
        self.assertIn("HTTP 429", out_429)
        self.assertIn("retry_after_seconds", out_429)
        self.assertIn("acc2", out_429)
        # acc1 local cooldown is calibrated to ~67s (not 183s)
        rem_429 = self.manager.get_account("acc1").cooldown_remaining
        self.assertGreater(rem_429, 60.0)
        self.assertLess(rem_429, 72.0)

        # 2) Non-terminal wait_for_result prints query + history sync follow-up commands
        with patch.object(CANNJudgeClient, "prepare_submission", return_value={"problemId": "p1", "userId": "u2", "files": [{"path": "kernel.asc", "content": "// k\n"}], "_project_type": "npu_kernel_dev"}), \
                patch.object(CANNJudgeClient, "submit_payload", return_value="sub-slow-1"), \
                patch.object(CANNJudgeClient, "wait_for_result", return_value={"status": "Running", "result": []}):
            code_to, out_to = self.run_cli(
                "submit", "--problem-id", "p1", "--project-dir", str(proj), "--no-rank", "--max-wait", "5"
            )
        self.assertEqual(code_to, 0, out_to)
        self.assertIn("query --submission-id sub-slow-1", out_to)
        self.assertIn("history sync --problem-id p1", out_to)


if __name__ == "__main__":
    unittest.main()
