"""Offline authentication and session security regression tests; no real credentials or API calls."""

import contextlib
import getpass
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
import zipfile
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ohmycannjudge_cli as cli
from omcj import client as client_mod
from omcj import session_store

REAL_SESSION = client_mod.requests.Session
TEST_PASSWORD = "  fake-password-with-spaces  "
TEST_COOKIE = "fake-session-token"


class FakeAdapter(client_mod.requests.adapters.BaseAdapter):
    def __init__(self):
        self.requests = []
        self.status = 200
        self.issue_cookie = True

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = client_mod.requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = self.status
        headers = Message()
        if request.url.endswith("/api/users/login"):
            payload = json.loads(request.body)
            if payload["password"] != TEST_PASSWORD:
                raise AssertionError("password changed before transport")
            if self.issue_cookie:
                headers.add_header("Set-Cookie", f"sid={TEST_COOKIE}; Path=/api; Secure; HttpOnly")
            body = {"_id": "user-123", "nickname": "testnick", "password": TEST_PASSWORD}
        else:
            if f"sid={TEST_COOKIE}" not in request.headers.get("Cookie", ""):
                raise AssertionError("saved cookie was not sent")
            if "/package?" in request.url:
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as stream:
                    stream.writestr("code/op_kernel/test.cpp", "// test fixture")
                response._content = archive.getvalue()
                body = None
            elif request.url.endswith("/api/submissions/submit"):
                if json.loads(request.body)["userId"] != "user-123":
                    raise AssertionError("saved user ID missing")
                body = {"data": {"submissionId": "submission-1"}}
            elif request.url.split("?")[0].endswith("/ranking"):
                body = {
                    "total": 0,
                    "pages": 1,
                    "current": 1,
                    "size": 20,
                    "rows": [],
                    "total_testcase_count": 0,
                    "testcases": [],
                }
            elif request.url.split("?")[0].endswith("/template"):
                body = {"data": {"files": []}}
            elif request.url.endswith("/api/problems/problem-1"):
                body = {"_id": "problem-1", "code_template": "registry"}
            else:
                body = {"status": "Pass", "result": []}
        if body is not None:
            response._content = json.dumps(body).encode()
        response._content_consumed = True
        response.raw = SimpleNamespace(_original_response=SimpleNamespace(msg=headers))
        return response

    def close(self):
        pass


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "omcj-home"
        self.path = self.home / "sessions" / "main.json"
        self.adapter = FakeAdapter()
        self.session_patch = patch.object(client_mod.requests, "Session", self.new_session)
        self.session_patch.start()
        self.addCleanup(self.session_patch.stop)

    def new_session(self):
        session = REAL_SESSION()
        session.mount("https://", self.adapter)
        session.mount("http://", self.adapter)
        return session

    def client(self):
        return cli.CANNJudgeClient(session_file=self.path)

    def seed(self, alias="main"):
        mgr = cli.AccountManager(home=self.home)
        c = cli.CANNJudgeClient()
        c.login("test@example.com", TEST_PASSWORD)
        mgr.register_login(alias, c, "test@example.com")
        return mgr.get_client(alias)

    def command(self, *arguments):
        output = io.StringIO()
        with patch.object(sys, "argv", ["ohmycannjudge_cli.py", "--home", str(self.home), *arguments]), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = cli.main()
        self.assertNotIn(TEST_PASSWORD, output.getvalue())
        self.assertNotIn(TEST_COOKIE, output.getvalue())
        return result, output.getvalue()

    def test_direct_sdk_login_needs_no_captcha_or_terminal(self):
        for account, login_type in [("test@example.com", "email"), ("13800000000", "phone")]:
            with self.subTest(login_type=login_type):
                self.adapter.requests.clear()
                client = self.client()
                with patch.object(sys.stdin, "isatty", return_value=False), \
                        patch.object(client_mod.getpass, "getpass", side_effect=AssertionError("must not prompt")):
                    client.login(account, TEST_PASSWORD)
                client.save_session()
                self.assertEqual(len(self.adapter.requests), 1)
                request = self.adapter.requests[0]
                self.assertEqual(request.method, "POST")
                self.assertTrue(request.url.endswith("/api/users/login"))
                payload = json.loads(request.body)
                self.assertEqual(payload["account"], account)
                self.assertEqual(payload["loginType"], login_type)
                self.assertNotIn("captchaId", payload)
                self.assertNotIn("captchaCode", payload)
                self.assertNotIn(TEST_PASSWORD, json.dumps(session_store.load_session(self.path)))

    def test_interactive_login_preserves_spaces_and_restores_cookie_attributes(self):
        client = self.client()
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(client_mod.getpass, "getpass", return_value=TEST_PASSWORD):
            client.login_interactive("test@example.com")
        client.save_session()
        restored = self.client()
        self.assertTrue(restored.load_session())
        self.assertEqual(restored.user_id, "user-123")
        original_cookie = next(iter(client.session.cookies))
        self.assertEqual(vars(next(iter(restored.session.cookies))), vars(original_cookie))
        self.assertEqual(original_cookie.path, "/api")
        self.assertTrue(original_cookie.secure)
        decoded = session_store.load_session(self.path)
        self.assertEqual(set(decoded), {"version", "base_url", "user_id", "logged_in_at", "cookies"})
        self.assertNotIn(TEST_PASSWORD, json.dumps(decoded))
        self.assertNotIn("nickname", json.dumps(decoded))

    def test_login_then_download_submit_query_rank_in_separate_cli_invocations(self):
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(client_mod.getpass, "getpass", return_value=TEST_PASSWORD):
            self.assertEqual(self.command("login", "--alias", "main", "--account", "test@example.com")[0], 0)
        project = Path(self.temp.name) / "project"
        for name in ["op_kernel/test_tiling.h", "op_kernel/test.cpp", "op_host/test.cpp"]:
            file = project / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("// fixture", encoding="utf-8")
        download = Path(self.temp.name) / "download"
        self.assertEqual(self.command("download", "--problem-id", "problem-1", "--output", str(download))[0], 0)
        self.assertTrue((download / "project/code/op_kernel/test.cpp").exists())
        with patch.object(client_mod.time, "sleep"):
            code, out = self.command("submit", "--problem-id", "problem-1", "--project-dir", str(project), "--note", "r1")
            self.assertEqual(code, 0, out)
        self.assertTrue((project / ".ohmycannjudge" / "snapshots" / "submission-1").is_dir())
        self.assertEqual(self.command("query", "--submission-id", "submission-1")[0], 0)
        self.assertEqual(self.command("rank", "--problem-id", "problem-1", "--all")[0], 0)
        self.assertEqual(sum(r.url.endswith("/login") for r in self.adapter.requests), 1)

    def test_session_loads_in_new_process_from_different_working_directory(self):
        self.seed()
        script = """import sys
sys.path.insert(0, sys.argv[1])
from ohmycannjudge_cli import AccountManager
mgr = AccountManager(home=sys.argv[2])
c = mgr.get_client('main')
assert c.user_id == 'user-123'
assert len(c.session.cookies) == 1
print('restored')
"""
        result = subprocess.run(
            [sys.executable, "-c", script, str(Path(cli.__file__).parent), str(self.home)],
            cwd=self.temp.name,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "restored")

    def test_no_session_stops_before_network_request(self):
        self.assertEqual(self.command("query", "--submission-id", "sub-1")[0], 1)
        self.assertEqual(self.command("rank", "--problem-id", "p", "--me")[0], 1)
        self.assertEqual(self.adapter.requests, [])

    def test_noninteractive_login_does_not_read_password(self):
        with patch.object(sys.stdin, "isatty", return_value=False), patch.object(client_mod.getpass, "getpass") as prompt:
            code, output = self.command("login", "--alias", "main", "--account", "test@example.com")
        self.assertEqual(code, 1)
        self.assertIn("交互终端", output)
        prompt.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_getpass_never_falls_back_to_echo(self):
        def unavailable(*args):
            warnings.warn("echo unavailable", getpass.GetPassWarning)
            self.fail("continued to echoed input")

        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(client_mod.getpass, "getpass", side_effect=unavailable):
            with self.assertRaises(cli.CANNJudgeError):
                self.client().login_interactive("test@example.com")

    def test_401_clears_only_that_session_and_does_not_retry(self):
        client = self.seed("main")
        self.seed("alt1")
        self.adapter.status = 401
        count = len(self.adapter.requests)
        with self.assertRaises(cli.CANNJudgeError):
            client.submit_payload(
                {
                    "problemId": "p",
                    "userId": client.user_id,
                    "tiling_h": "tiling",
                    "tiling_key_h": "",
                    "host_cpp": "host",
                    "kernel_cpp": "kernel",
                }
            )
        self.assertEqual(len(self.adapter.requests), count + 1)
        self.assertFalse((self.home / "sessions" / "main.json").exists())
        # Other account session stays intact
        self.assertTrue((self.home / "sessions" / "alt1.json").exists())

    def test_403_preserves_session_and_reports_permissions(self):
        self.seed()
        self.adapter.status = 403
        code, output = self.command("rank", "--problem-id", "p")
        self.assertEqual(code, 1)
        self.assertIn("权限", output)
        self.assertTrue(self.path.exists())

    def test_logout_single_and_all(self):
        self.seed("main")
        self.seed("alt1")
        self.assertEqual(self.command("logout", "--alias", "main")[0], 0)
        self.assertFalse((self.home / "sessions" / "main.json").exists())
        self.assertTrue((self.home / "sessions" / "alt1.json").exists())
        self.assertEqual(self.command("logout", "--all")[0], 0)
        self.assertFalse((self.home / "sessions" / "alt1.json").exists())

    def test_atomic_write_failure_preserves_previous_session(self):
        self.seed()
        before = self.path.read_bytes()
        with patch.object(session_store.os, "replace", side_effect=OSError("simulated")):
            with self.assertRaises(OSError):
                session_store.save_session(self.path, {"new": "data"})
        self.assertEqual(self.path.read_bytes(), before)

    @unittest.skipIf(os.name == "nt", "POSIX-only permission integration")
    def test_posix_storage_permissions_and_insecure_file_rejection(self):
        self.seed()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.path.chmod(0o644)
        with self.assertRaises(cli.CANNJudgeError):
            self.client().load_session()


if __name__ == "__main__":
    unittest.main()
