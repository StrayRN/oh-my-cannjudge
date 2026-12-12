"""CANNJudge HTTP API client supporting auth, downloads, dual-mode submit, and full ranking."""

from __future__ import annotations

import getpass
import os
import re
import sys
import tempfile
import time
import warnings
import webbrowser
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlparse

import requests

from .project_files import (
    collect_kernel_files,
    collect_registry_submission,
    collect_template_files,
    extract_package,
    validate_submission_files,
)
from .session_store import load_session, save_session


TERMINAL_STATUSES = frozenset(
    {
        "Pass",
        "Fail",
        "Accepted",
        "Wrong Answer",
        "Compile Error",
        "Runtime Error",
        "Time Limit Exceeded",
        "Memory Limit Exceeded",
        "System Error",
    }
)


def _extract_team_candidates(row: dict[str, Any]) -> tuple[str, list[str]]:
    """Extract canonical team_name and all searchable team identifiers from a ranking row."""
    team = row.get("team") if isinstance(row.get("team"), dict) else {}
    primary = (
        team.get("team_name")
        or team.get("name")
        or row.get("team_name")
        or row.get("teamName")
        or ""
    )
    candidates = [
        primary,
        team.get("team_name"),
        team.get("name"),
        team.get("_id"),
        row.get("team_name"),
        row.get("teamName"),
        row.get("team_id"),
    ]
    cleaned = [str(c).strip() for c in candidates if isinstance(c, str) and c.strip()]
    return str(primary).strip(), list(dict.fromkeys(cleaned))


def _row_matches_user_id(row: dict[str, Any], target_uid: str) -> bool:
    user = row.get("user") if isinstance(row.get("user"), dict) else {}
    submitter = row.get("submitter") if isinstance(row.get("submitter"), dict) else {}
    team = row.get("team") if isinstance(row.get("team"), dict) else {}
    direct_ids = {
        row.get("user_id"),
        user.get("_id"),
        row.get("submitter_id"),
        submitter.get("_id"),
        team.get("leader_id"),
        team.get("captain_id"),
    }
    if target_uid in direct_ids:
        return True
    members = team.get("members") or row.get("members") or []
    if isinstance(members, list):
        for member in members:
            if member == target_uid:
                return True
            if isinstance(member, dict) and target_uid in {member.get("_id"), member.get("user_id"), member.get("id")}:
                return True
    return False


def _team_match_score(row: dict[str, Any], needle: str, *, exact: bool = False) -> int:
    """Return 2 for exact team-name match, 1 for substring match, 0 for no match."""
    primary, candidates = _extract_team_candidates(row)
    if not candidates:
        return 0
    if primary and primary.lower() == needle:
        return 2
    if any(c.lower() == needle for c in candidates):
        return 2
    if exact:
        return 0
    if any(needle in c.lower() for c in candidates):
        return 1
    return 0


class CANNJudgeError(ValueError):
    """User-facing operational error; never includes credentials or raw server responses."""


def save_captcha_svg(svg: str, directory: Path | None = None) -> Path:
    """Preserve the server's SVG verbatim in the caller's working directory."""
    if not isinstance(svg, str) or not svg.strip():
        raise CANNJudgeError("验证码图片为空，请重新获取")
    target_dir = Path(directory) if directory is not None else Path.cwd()
    fd, filename = tempfile.mkstemp(prefix="ohmycannjudge-captcha-", suffix=".svg", dir=target_dir)
    path = Path(filename)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(svg.encode("utf-8"))
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


class CANNJudgeClient:
    """CANNJudge REST API client bound to a specific session file."""

    BASE_URL = "https://cannjudge.cn"
    SESSION_MAX_AGE = 7 * 24 * 60 * 60

    def __init__(self, session_file: str | Path | None = None):
        self.session = requests.Session()
        self.user_id: str | None = None
        self.user_info: dict[str, Any] | None = None
        self.session_file = Path(session_file).expanduser() if session_file else None
        self.logged_in_at: float | None = None

    def save_session(self) -> None:
        """Persist ONLY user_id, login timestamp, and cookies (never passwords/ciphertext)."""
        if self.session_file is None:
            raise CANNJudgeError("未指定会话文件路径")
        self.session.cookies.clear_expired_cookies()
        if not self.user_id or not self.session.cookies:
            raise CANNJudgeError("登录未返回可复用 Cookie，请检查平台登录接口")
        cookies = []
        for cookie in self.session.cookies:
            record = vars(cookie).copy()
            record["rest"] = record.pop("_rest")
            cookies.append(record)
        save_session(
            self.session_file,
            {
                "version": 1,
                "base_url": self.BASE_URL,
                "user_id": self.user_id,
                "logged_in_at": self.logged_in_at,
                "cookies": cookies,
            },
        )

    def load_session(self) -> bool:
        """Restore local session cookies; server may still invalidate cookies earlier."""
        if self.session_file is None:
            return False
        try:
            data = load_session(self.session_file)
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            raise CANNJudgeError("无法读取登录会话，请重新运行 login") from None
        try:
            if data["version"] != 1 or data["base_url"] != self.BASE_URL:
                raise ValueError
            user_id = data["user_id"]
            logged_in_at = data["logged_in_at"]
            if not isinstance(user_id, str) or not user_id:
                raise ValueError
            if not 0 <= time.time() - logged_in_at < self.SESSION_MAX_AGE:
                raise ValueError
            cookies = requests.cookies.RequestsCookieJar()
            for record in data["cookies"]:
                cookies.set_cookie(Cookie(**record))
            cookies.clear_expired_cookies()
            if not cookies:
                raise ValueError
        except (KeyError, TypeError, ValueError, AttributeError):
            raise CANNJudgeError("登录会话已过期或损坏，请重新运行 login") from None
        self.user_id = user_id
        self.user_info = {"_id": user_id}
        self.logged_in_at = logged_in_at
        self.session.cookies = cookies
        return True

    def logout(self) -> None:
        """Remove local session file and clear in-memory cookies."""
        if self.session_file is not None:
            try:
                self.session_file.unlink()
            except FileNotFoundError:
                pass
        self.session.cookies.clear()
        self.user_id = self.user_info = self.logged_in_at = None

    def _check_response(self, resp: requests.Response) -> None:
        if resp.status_code == 401:
            self.logout()
            raise CANNJudgeError("登录会话已失效，请重新运行 login；本次操作未自动重试")
        resp.raise_for_status()

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self.session.get(self.BASE_URL + path, params=params, timeout=30)
        self._check_response(resp)
        return resp.json()

    def get_captcha(self) -> dict[str, Any]:
        resp = self.session.get(f"{self.BASE_URL}/api/users/captcha", timeout=30)
        resp.raise_for_status()
        result = resp.json()
        if not result.get("captchaId") or not isinstance(result.get("image"), str):
            raise CANNJudgeError("平台未返回有效验证码")
        return result

    def login(
        self,
        email: str,
        password: str,
        *,
        login_type: str | None = None,
        captcha_id: str | None = None,
        captcha_code: str | None = None,
    ) -> dict[str, Any]:
        """Login to CANNJudge with runtime plaintext password (never persisted)."""
        self.session.cookies.clear()
        self.user_id = self.user_info = self.logged_in_at = None
        account_type = login_type or ("phone" if re.fullmatch(r"\d{6,15}", email) else "email")
        payload: dict[str, Any] = {
            "account": email,
            "loginType": account_type,
            "password": password,
        }
        if account_type == "email":
            payload["email"] = email
        if bool(captcha_id) != bool(captcha_code):
            raise CANNJudgeError("captchaId 与 captchaCode 必须同时提供")
        if captcha_id:
            payload.update(captchaId=captcha_id, captchaCode=captcha_code)
        resp = self.session.post(f"{self.BASE_URL}/api/users/login", json=payload, timeout=30)
        resp.raise_for_status()
        user_info = resp.json()
        if not isinstance(user_info, dict) or not isinstance(user_info.get("_id"), str) or not user_info["_id"]:
            raise CANNJudgeError("登录响应缺少用户 ID，请检查账号或平台接口")
        self.user_info = user_info
        self.user_id = user_info["_id"]
        self.logged_in_at = time.time()
        return self.user_info

    def login_interactive(
        self,
        email: str,
        *,
        captcha: bool = False,
        login_type: str | None = None,
        captcha_display: str = "auto",
    ) -> dict[str, Any]:
        """Prompt user for hidden password in an interactive terminal; never falls back to echo."""
        if not sys.stdin.isatty():
            raise CANNJudgeError("请在你自己的交互终端运行 login；Agent 对话登录请调用 login(account, password)")
        if captcha_display not in ("auto", "file", "browser"):
            raise CANNJudgeError("验证码展示方式应为 auto、file 或 browser")
        captcha_id = captcha_code = None
        if captcha:
            challenge = self.get_captcha()
            captcha_id = challenge["captchaId"]
            image_path = save_captcha_svg(challenge["image"])
            print(f"验证码SVG（当前工作目录）: {image_path}")
            remote = bool(os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"))
            headless_linux = sys.platform.startswith("linux") and not (
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            )
            open_browser = captcha_display == "browser" or (
                captcha_display == "auto" and not remote and not headless_linux
            )
            opened = False
            if open_browser:
                try:
                    opened = webbrowser.open(image_path.as_uri())
                except (webbrowser.Error, OSError):
                    pass
            if not opened:
                print("请保持此终端等待，直接查看上述SVG，或用SFTP/SCP下载到自己的电脑查看。")
            print("服务端原始SVG会保留在当前工作目录，不做格式转换。")
            captcha_code = input("请输入图片中的验证码: ").strip()
            if not captcha_code:
                raise CANNJudgeError("验证码不能为空")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                password = getpass.getpass("请输入 CANNJudge 密码（输入不显示）: ")
            except (getpass.GetPassWarning, EOFError):
                raise CANNJudgeError("当前终端不支持安全输入密码，请在支持隐藏输入的交互终端重新登录") from None
        if not password:
            raise CANNJudgeError("密码不能为空")
        try:
            return self.login(
                email,
                password,
                login_type=login_type,
                captcha_id=captcha_id,
                captcha_code=captcha_code,
            )
        finally:
            del password

    def get_problem(self, problem_id: str) -> dict[str, Any]:
        return self._get_json(f"/api/problems/{problem_id}")

    def resolve_problem(self, value: str) -> dict[str, Any]:
        """Resolve full https://cannjudge.cn/<group>/<contest>/<problem> URL preserving contest scope."""
        if not value.startswith(("http://", "https://")):
            return self.get_problem(value)
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.netloc != "cannjudge.cn":
            raise CANNJudgeError("题目链接必须来自 https://cannjudge.cn")
        raw_path = parsed.fragment.split("?")[0] if parsed.fragment.startswith("/") else parsed.path
        parts = [unquote(p) for p in raw_path.strip("/").split("/")]
        if len(parts) < 3:
            raise CANNJudgeError("请提供包含小组、比赛和题目名称的完整题目链接")
        group_name, contest_name, problem_name = parts[:3]
        if group_name == "public":
            group = self._get_json("/api/groups/public")
        else:
            group = self._get_json("/api/groups/name/" + quote(group_name, safe=""))
        contests = self._get_json("/api/contests/group/" + group["_id"])
        matches = [c for c in contests if c.get("name") == contest_name or c.get("_id") == contest_name]
        if len(matches) != 1:
            raise CANNJudgeError("无法在指定小组唯一定位比赛")
        contest_id = matches[0]["_id"]
        params: dict[str, Any] = {"contestId": contest_id}
        if self.user_id:
            params["userId"] = self.user_id
        problem = self._get_json("/api/problems/name/" + quote(problem_name, safe=""), params)
        if problem.get("contest_id") != contest_id:
            raise CANNJudgeError("题目返回的比赛与链接不一致")
        return problem

    def get_template(self, problem_id: str) -> dict[str, Any]:
        return self._get_json(
            f"/api/problems/{problem_id}/template",
            {"userId": self.user_id} if self.user_id else None,
        )

    def download_package(
        self,
        problem_id: str,
        output_dir: str | Path | None = None,
        *,
        include_metadata: bool = False,
        problem_url: str | None = None,
    ) -> str:
        params = {"userId": self.user_id} if self.user_id else None
        resp = self.session.get(f"{self.BASE_URL}/api/problems/{problem_id}/package", params=params, timeout=60)
        self._check_response(resp)
        if output_dir is None:
            output_dir = tempfile.mkdtemp()
        problem = self.get_problem(problem_id) if include_metadata else None
        template = self.get_template(problem_id) if include_metadata else None
        return extract_package(resp.content, output_dir, problem, template, problem_url=problem_url)

    def prepare_submission(
        self,
        problem_id: str,
        project_dir: str | Path,
        project_type: str = "auto",
    ) -> dict[str, Any]:
        resolved_type = project_type
        if resolved_type == "auto":
            problem = self.get_problem(problem_id)
            resolved_type = str(problem.get("code_template") or "registry")
        if resolved_type == "npu_kernel_dev":
            files = collect_kernel_files(project_dir, self.get_template(problem_id), problem_id, validate=False)
            size_warnings = validate_submission_files(files)
            return {
                "problemId": problem_id,
                "userId": self.user_id,
                "files": files,
                "_project_type": "npu_kernel_dev",
                "_size_warnings": size_warnings,
            }
        if resolved_type != "registry":
            template = self.get_template(problem_id)
            tpl_data = template.get("data", template) if isinstance(template, dict) else {}
            tpl_files = tpl_data.get("files") if isinstance(tpl_data, dict) else None
            if isinstance(tpl_files, list) and tpl_files:
                files = collect_template_files(project_dir, template, problem_id, validate=False)
                size_warnings = validate_submission_files(files)
                return {
                    "problemId": problem_id,
                    "userId": self.user_id,
                    "files": files,
                    "_project_type": resolved_type,
                    "_size_warnings": size_warnings,
                }
            if project_type == "template":
                raise CANNJudgeError("平台模板未返回可编辑 files 清单，无法以 template 模式提交")
        fields, source_paths = collect_registry_submission(project_dir, problem_id=problem_id, validate=False)
        reg_files = [
            {"path": source_paths.get(k, k), "content": v}
            for k, v in fields.items()
            if isinstance(v, str) and v != ""
        ]
        size_warnings = validate_submission_files(reg_files)
        return {
            "problemId": problem_id,
            "userId": self.user_id,
            **fields,
            "_project_type": "registry",
            "_source_paths": source_paths,
            "_size_warnings": size_warnings,
        }

    def submit_payload(self, payload: dict[str, Any]) -> str:
        if not self.user_id or payload.get("userId") != self.user_id:
            raise CANNJudgeError("请先登录，并确保提交账号一致")
        wire_payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        resp = self.session.post(f"{self.BASE_URL}/api/submissions/submit", json=wire_payload, timeout=30)
        self._check_response(resp)
        result = resp.json()
        submission_id = result.get("data", {}).get("submissionId")
        if not submission_id:
            raise CANNJudgeError("提交响应没有 submissionId；请先查询提交记录，避免重复提交")
        return submission_id

    def get_submission(self, submission_id: str) -> dict[str, Any]:
        return self._get_json(f"/api/submissions/{submission_id}")

    def wait_for_result(self, submission_id: str, max_wait: int = 420, interval: int = 3) -> dict[str, Any]:
        if max_wait < 0 or interval <= 0:
            raise CANNJudgeError("等待秒数不能为负，轮询间隔必须大于0")
        deadline = time.monotonic() + max_wait
        while True:
            result = self.get_submission(submission_id)
            if result.get("status") in TERMINAL_STATUSES:
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return result
            time.sleep(min(interval, remaining))

    def get_ranking_page(self, problem_id: str, *, page: int = 1, size: int = 20) -> dict[str, Any]:
        if page < 1:
            raise CANNJudgeError("页码必须大于等于 1")
        if not 1 <= size <= 100:
            raise CANNJudgeError("每页数量必须在 1 到 100 之间")
        data = self._get_json(f"/api/problems/{problem_id}/ranking", params={"page": page, "size": size})
        if isinstance(data, list):
            return {
                "total": len(data),
                "pages": 1,
                "current": 1,
                "size": len(data),
                "rows": data,
                "total_testcase_count": 0,
                "testcases": [],
            }
        if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
            raise CANNJudgeError("排行榜响应格式异常，请检查平台接口或题目 ID")
        return data

    def fetch_rankings_bundle(
        self,
        problem_id: str,
        *,
        limit: int = 20,
        fetch_all: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
        """Fetch ranking metadata + rows, supporting full-pull (fetch_all=True) across all pages."""
        if not fetch_all and limit < 1:
            raise CANNJudgeError("显示条数必须大于等于 1")
        page_size = 100 if fetch_all else min(100, max(1, limit))
        first = self.get_ranking_page(problem_id, page=1, size=page_size)
        rows = list(first.get("rows", []))
        total_pages = int(first.get("pages") or 1)
        cur_page = int(first.get("current") or 1)

        while (fetch_all or len(rows) < limit) and cur_page < total_pages:
            cur_page += 1
            nxt = self.get_ranking_page(problem_id, page=cur_page, size=page_size)
            nxt_rows = nxt.get("rows", [])
            if not nxt_rows:
                break
            rows.extend(nxt_rows)

        if not fetch_all:
            rows = rows[:limit]

        total_expected = int(first.get("total") or len(rows))
        complete = fetch_all or cur_page >= total_pages or len(rows) >= total_expected
        return first, rows, complete

    def find_team_rankings(
        self,
        problem_id: str,
        team_name: str,
        *,
        exact: bool = False,
        max_pages: int = 50,
        prefetched_rows: list[dict[str, Any]] | None = None,
        prefetched_complete: bool = False,
    ) -> list[dict[str, Any]]:
        """Locate ranking row(s) by team name; exact matches are prioritized before substring matches."""
        needle = (team_name or "").strip().lower()
        if not needle:
            return []

        exact_hits: list[dict[str, Any]] = []
        partial_hits: list[dict[str, Any]] = []
        seen_keys: set[tuple[Any, ...]] = set()

        def collect(rows_batch: list[dict[str, Any]]) -> None:
            for row in rows_batch:
                score = _team_match_score(row, needle, exact=exact)
                if score <= 0:
                    continue
                team = row.get("team") if isinstance(row.get("team"), dict) else {}
                key = (
                    row.get("rank"),
                    row.get("team_id") or team.get("_id") or _extract_team_candidates(row)[0],
                    row.get("submission_id"),
                )
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if score == 2:
                    exact_hits.append(row)
                else:
                    partial_hits.append(row)

        if prefetched_rows:
            collect(prefetched_rows)
            if prefetched_complete or (exact and exact_hits):
                return exact_hits + ([] if exact else partial_hits)

        for p in range(1, max_pages + 1):
            data = self.get_ranking_page(problem_id, page=p, size=100)
            rows = data.get("rows", [])
            collect(rows)
            if exact and exact_hits:
                break
            if p >= int(data.get("pages") or 1) or not rows:
                break

        return exact_hits + ([] if exact else partial_hits)

    def find_team_ranking(
        self,
        problem_id: str,
        team_name: str,
        *,
        exact: bool = False,
        max_pages: int = 50,
        prefetched_rows: list[dict[str, Any]] | None = None,
        prefetched_complete: bool = False,
    ) -> dict[str, Any] | None:
        hits = self.find_team_rankings(
            problem_id,
            team_name,
            exact=exact,
            max_pages=max_pages,
            prefetched_rows=prefetched_rows,
            prefetched_complete=prefetched_complete,
        )
        return hits[0] if hits else None

    def find_user_ranking(
        self,
        problem_id: str,
        user_id: str | None = None,
        *,
        nickname: str | None = None,
        team_name: str | None = None,
        exact_team: bool = False,
        max_pages: int = 50,
        prefetched_rows: list[dict[str, Any]] | None = None,
        prefetched_complete: bool = False,
    ) -> dict[str, Any] | None:
        if team_name and not user_id and not nickname:
            return self.find_team_ranking(
                problem_id,
                team_name,
                exact=exact_team,
                max_pages=max_pages,
                prefetched_rows=prefetched_rows,
                prefetched_complete=prefetched_complete,
            )

        target_uid = user_id if user_id is not None else (None if (nickname or team_name) else self.user_id)
        if not target_uid and not nickname and not team_name:
            return None
        needle = nickname.strip().lower() if nickname else None
        team_needle = team_name.strip().lower() if team_name else None

        def matches(row: dict[str, Any]) -> bool:
            if target_uid and _row_matches_user_id(row, target_uid):
                return True
            if team_needle and _team_match_score(row, team_needle, exact=exact_team) > 0:
                return True
            if needle:
                user = row.get("user") if isinstance(row.get("user"), dict) else {}
                submitter = row.get("submitter") if isinstance(row.get("submitter"), dict) else {}
                uid = row.get("user_id") or user.get("_id")
                _, team_candidates = _extract_team_candidates(row)
                candidates = [
                    uid,
                    user.get("nickname"),
                    user.get("group_nickname"),
                    submitter.get("nickname"),
                    *team_candidates,
                ]
                return any(isinstance(c, str) and needle in c.lower() for c in candidates)
            return False

        if prefetched_rows:
            for row in prefetched_rows:
                if matches(row):
                    return row
            if prefetched_complete:
                return None

        for p in range(1, max_pages + 1):
            data = self.get_ranking_page(problem_id, page=p, size=100)
            rows = data.get("rows", [])
            for row in rows:
                if matches(row):
                    return row
            if p >= int(data.get("pages") or 1) or not rows:
                break
        return None
