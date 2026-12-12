"""Multi-account pool, fixed/auto-rotate/disabled routing, and 183s cooldown engine."""

from __future__ import annotations

import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .client import CANNJudgeClient, CANNJudgeError
from .paths import AppPaths, validate_alias
from .session_store import load_json_file, save_json_atomic

DEFAULT_COOLDOWN_SECONDS = 183


def mask_account(account: str) -> str:
    """Mask email or phone number for display/config without storing raw contact PII."""
    text = (account or "").strip()
    if not text:
        return ""
    if "@" in text:
        local, domain = text.split("@", 1)
        prefix = local[:2] if len(local) > 2 else local[:1]
        return f"{prefix}***@{domain}"
    if re.fullmatch(r"\d{6,15}", text):
        return f"{text[:3]}****{text[-4:]}" if len(text) >= 7 else f"{text[:2]}***"
    return text[:2] + "***" if len(text) > 2 else "***"


def sanitize_alias_candidate(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip()).strip(".-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = "acc-" + cleaned if cleaned else "acc"
    return cleaned[:48]


@dataclass
class AccountState:
    alias: str
    user_id: str
    nickname: str
    account_hint: str
    enabled: bool
    pinned: bool
    note: str
    logged_in_at: float | None
    last_submit_at: float | None
    last_submit_id: str
    last_submit_problem_id: str
    cooldown_seconds: int
    cooldown_remaining: float
    ready_at: float
    session_valid: bool
    session_error: str

    @property
    def policy_label(self) -> str:
        if not self.enabled:
            return "DISABLED"
        if self.pinned:
            return "PINNED"
        return "AUTO"

    @property
    def ready_for_submit(self) -> bool:
        return self.enabled and self.session_valid and self.cooldown_remaining <= 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["policy"] = self.policy_label
        data["ready_for_submit"] = self.ready_for_submit
        return data


class CooldownBlockedError(CANNJudgeError):
    """Raised when eligible submit account(s) are still inside the 183s cooldown window."""

    def __init__(
        self,
        wait_seconds: float,
        next_account: AccountState,
        candidates: list[AccountState],
        mode: str,
    ):
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.next_account = next_account
        self.candidates = candidates
        self.mode = mode
        ready_clock = datetime.fromtimestamp(next_account.ready_at).strftime("%H:%M:%S")
        secs = int(self.wait_seconds + 0.999)
        if mode == "pinned":
            msg = (
                f"固定账号 '{next_account.alias}' 仍在冷却中（剩余 {secs}s，预计 {ready_clock} 可提交）；"
                f"可加 --wait-cd 自动等待，或切换自动轮换 / 指定其他就绪账号"
            )
        elif mode == "explicit":
            msg = (
                f"指定账号 '{next_account.alias}' 仍在冷却中（剩余 {secs}s，预计 {ready_clock} 可提交）；"
                f"可加 --wait-cd 自动等待"
            )
        else:
            msg = (
                f"轮换池内全部 {len(candidates)} 个可用账号均在冷却中；"
                f"最快就绪: '{next_account.alias}'（剩余 {secs}s，预计 {ready_clock} 可提交）；"
                f"加 --wait-cd 可自动等待提交"
            )
        super().__init__(msg)


def _default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
        "routing_mode": "auto",
        "pinned_account": None,
        "default_team": "",
        "accounts": {},
    }


class AccountManager:
    """Manages multi-account sessions, routing policies, and 183s cooldown timers."""

    def __init__(self, home: str | Path | None = None):
        self.paths = AppPaths.from_home(home)

    def _read_config(self) -> dict[str, Any]:
        if not self.paths.config_file.exists():
            return _default_config()
        data = load_json_file(self.paths.config_file)
        if not isinstance(data, dict):
            return _default_config()
        cfg = _default_config()
        cfg.update(data)
        if not isinstance(cfg.get("accounts"), dict):
            cfg["accounts"] = {}
        if cfg.get("routing_mode") not in ("auto", "pinned"):
            cfg["routing_mode"] = "auto"
        return cfg

    def _write_config(self, cfg: dict[str, Any]) -> None:
        self.paths.ensure_dirs()
        save_json_atomic(self.paths.config_file, cfg, mode=0o600)

    def get_config_summary(self) -> dict[str, Any]:
        cfg = self._read_config()
        return {
            "home": str(self.paths.home),
            "cooldown_seconds": int(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)),
            "routing_mode": cfg.get("routing_mode", "auto"),
            "pinned_account": cfg.get("pinned_account"),
            "default_team": str(cfg.get("default_team") or ""),
            "account_count": len(cfg.get("accounts", {})),
        }

    def get_default_team(self) -> str:
        return str(self._read_config().get("default_team") or "").strip()

    def set_default_team(self, team_name: str) -> str:
        cleaned = (team_name or "").strip()
        if len(cleaned) > 128:
            raise CANNJudgeError("默认队伍名称不能超过 128 个字符")
        with self.paths.state_lock():
            cfg = self._read_config()
            cfg["default_team"] = cleaned
            self._write_config(cfg)
            return cleaned

    def suggest_alias(self, account_input: str, user_info: dict[str, Any] | None = None) -> str:
        """Choose a clean unique alias (reuses existing alias if the same user_id already exists)."""
        cfg = self._read_config()
        accounts = cfg["accounts"]
        uid = (user_info or {}).get("_id")
        if uid:
            for existing_alias, rec in accounts.items():
                if rec.get("user_id") == uid:
                    return existing_alias

        candidates = []
        nick = (user_info or {}).get("nickname")
        if isinstance(nick, str) and re.fullmatch(r"[A-Za-z0-9._-]+", nick.strip()):
            candidates.append(nick.strip())
        if "@" in (account_input or ""):
            candidates.append(account_input.split("@", 1)[0])
        elif re.fullmatch(r"\d{6,15}", (account_input or "").strip()):
            candidates.append("p" + account_input.strip()[-4:])
        elif account_input:
            candidates.append(account_input)
        base = sanitize_alias_candidate(candidates[0] if candidates else "acc")

        if base not in accounts:
            return base
        idx = 2
        while f"{base}-{idx}" in accounts:
            idx += 1
        return f"{base}-{idx}"

    def _check_session_status(self, alias: str) -> tuple[bool, str]:
        session_path = self.paths.session_file(alias)
        if not session_path.exists():
            return False, "未保存会话"
        client = CANNJudgeClient(session_file=session_path)
        try:
            ok = client.load_session()
            return (True, "") if ok else (False, "未保存会话")
        except CANNJudgeError as exc:
            return False, str(exc)

    def _build_state(self, alias: str, rec: dict[str, Any], cfg: dict[str, Any], now: float) -> AccountState:
        cd_secs = max(0, int(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)))
        last_submit_at = rec.get("last_submit_at")
        if isinstance(last_submit_at, (int, float)) and cd_secs > 0:
            remaining = max(0.0, (float(last_submit_at) + cd_secs) - now)
        else:
            remaining = 0.0
        session_valid, session_error = self._check_session_status(alias)
        pinned = cfg.get("routing_mode") == "pinned" and cfg.get("pinned_account") == alias
        return AccountState(
            alias=alias,
            user_id=str(rec.get("user_id") or ""),
            nickname=str(rec.get("nickname") or ""),
            account_hint=str(rec.get("account_hint") or ""),
            enabled=rec.get("enabled", True) is not False,
            pinned=pinned,
            note=str(rec.get("note") or ""),
            logged_in_at=rec.get("logged_in_at"),
            last_submit_at=float(last_submit_at) if isinstance(last_submit_at, (int, float)) else None,
            last_submit_id=str(rec.get("last_submit_id") or ""),
            last_submit_problem_id=str(rec.get("last_submit_problem_id") or ""),
            cooldown_seconds=cd_secs,
            cooldown_remaining=remaining,
            ready_at=now + remaining,
            session_valid=session_valid,
            session_error=session_error,
        )

    def list_accounts(self, now: float | None = None) -> list[AccountState]:
        now_ts = time.time() if now is None else now
        cfg = self._read_config()
        states = [self._build_state(alias, rec, cfg, now_ts) for alias, rec in cfg["accounts"].items()]
        # Sort: pinned first, then enabled ready, then enabled cooling, then disabled, then alias
        states.sort(
            key=lambda s: (
                0 if s.pinned else 1,
                0 if s.enabled else 1,
                0 if s.session_valid else 1,
                s.cooldown_remaining,
                s.alias,
            )
        )
        return states

    def get_account(self, alias: str, now: float | None = None) -> AccountState:
        cleaned = validate_alias(alias)
        now_ts = time.time() if now is None else now
        cfg = self._read_config()
        rec = cfg["accounts"].get(cleaned)
        if not rec:
            raise CANNJudgeError(f"未找到账号 '{cleaned}'；可运行 account list 查看已配置账号")
        return self._build_state(cleaned, rec, cfg, now_ts)

    def get_client(self, alias: str, *, load: bool = True) -> CANNJudgeClient:
        cleaned = validate_alias(alias)
        client = CANNJudgeClient(session_file=self.paths.session_file(cleaned))
        if load and not client.load_session():
            raise CANNJudgeError(f"账号 '{cleaned}' 会话不存在或已失效，请重新运行 login --alias {cleaned}")
        return client

    def register_login(
        self,
        alias: str,
        client: CANNJudgeClient,
        account_input: str = "",
        *,
        note: str | None = None,
    ) -> AccountState:
        cleaned = validate_alias(alias)
        with self.paths.state_lock():
            client.session_file = self.paths.session_file(cleaned)
            client.save_session()
            cfg = self._read_config()
            prev = cfg["accounts"].get(cleaned) or {}
            user_info = client.user_info or {}
            nickname = (
                user_info.get("nickname")
                or user_info.get("group_nickname")
                or prev.get("nickname")
                or ""
            )
            cfg["accounts"][cleaned] = {
                "alias": cleaned,
                "user_id": client.user_id,
                "nickname": nickname,
                "account_hint": mask_account(account_input) or prev.get("account_hint") or "",
                "enabled": prev.get("enabled", True),
                "note": note if note is not None else prev.get("note", ""),
                "logged_in_at": client.logged_in_at or time.time(),
                "last_submit_at": prev.get("last_submit_at"),
                "last_submit_id": prev.get("last_submit_id", ""),
                "last_submit_problem_id": prev.get("last_submit_problem_id", ""),
            }
            self._write_config(cfg)
            return self._build_state(cleaned, cfg["accounts"][cleaned], cfg, time.time())

    def pin(self, alias: str) -> AccountState:
        cleaned = validate_alias(alias)
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            if rec.get("enabled", True) is False:
                raise CANNJudgeError(f"账号 '{cleaned}' 已禁用，请先启用后再设为固定账号")
            cfg["routing_mode"] = "pinned"
            cfg["pinned_account"] = cleaned
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, time.time())

    def set_mode_auto(self) -> dict[str, Any]:
        with self.paths.state_lock():
            cfg = self._read_config()
            cfg["routing_mode"] = "auto"
            cfg["pinned_account"] = None
            self._write_config(cfg)
            return self.get_config_summary()

    def disable(self, alias: str) -> tuple[AccountState, bool]:
        """Disable account (hard-lock: excluded from auto-rotate and explicit submit)."""
        cleaned = validate_alias(alias)
        unpinned = False
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            rec["enabled"] = False
            if cfg.get("pinned_account") == cleaned:
                cfg["routing_mode"] = "auto"
                cfg["pinned_account"] = None
                unpinned = True
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, time.time()), unpinned

    def enable(self, alias: str) -> AccountState:
        cleaned = validate_alias(alias)
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            rec["enabled"] = True
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, time.time())

    def set_note(self, alias: str, note: str) -> AccountState:
        cleaned = validate_alias(alias)
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            rec["note"] = note.strip()
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, time.time())

    def set_cooldown_seconds(self, seconds: int) -> int:
        if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0 or seconds > 86400:
            raise CANNJudgeError("冷却时长必须是 0 到 86400 之间的整数秒")
        with self.paths.state_lock():
            cfg = self._read_config()
            cfg["cooldown_seconds"] = seconds
            self._write_config(cfg)
            return seconds

    def record_submit(
        self,
        alias: str,
        submission_id: str,
        problem_id: str,
        *,
        submitted_at: float | None = None,
    ) -> AccountState:
        """Record submission timestamp immediately to start the 183s cooldown timer."""
        cleaned = validate_alias(alias)
        ts = time.time() if submitted_at is None else float(submitted_at)
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            rec["last_submit_at"] = ts
            rec["last_submit_id"] = submission_id
            rec["last_submit_problem_id"] = problem_id
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, time.time())

    def set_manual_cooldown(
        self,
        alias: str,
        remaining_seconds: float | None,
        *,
        now: float | None = None,
    ) -> AccountState:
        """Manually calibrate or reset cooldown (remaining_seconds=None or <=0 resets to ready)."""
        cleaned = validate_alias(alias)
        now_ts = time.time() if now is None else float(now)
        with self.paths.state_lock():
            cfg = self._read_config()
            rec = cfg["accounts"].get(cleaned)
            if not rec:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            cd_secs = max(0, int(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)))
            if remaining_seconds is None or remaining_seconds <= 0:
                rec["last_submit_at"] = None
            else:
                if remaining_seconds > 86400:
                    raise CANNJudgeError("校准冷却秒数不能超过 86400")
                rec["last_submit_at"] = now_ts + float(remaining_seconds) - cd_secs
            self._write_config(cfg)
            return self._build_state(cleaned, rec, cfg, now_ts)

    def remove(self, alias: str, *, keep_config: bool = False) -> None:
        """Logout and remove an account (or only clear session file if keep_config=True)."""
        cleaned = validate_alias(alias)
        session_path = self.paths.session_file(cleaned)
        try:
            session_path.unlink()
        except FileNotFoundError:
            pass
        if keep_config:
            return
        with self.paths.state_lock():
            cfg = self._read_config()
            cfg["accounts"].pop(cleaned, None)
            if cfg.get("pinned_account") == cleaned:
                cfg["routing_mode"] = "auto"
                cfg["pinned_account"] = None
            self._write_config(cfg)

    def logout_all(self) -> int:
        with self.paths.state_lock():
            cfg = self._read_config()
            aliases = list(cfg["accounts"].keys())
            for alias in aliases:
                try:
                    self.paths.session_file(alias).unlink()
                except FileNotFoundError:
                    pass
            cfg["accounts"] = {}
            cfg["routing_mode"] = "auto"
            cfg["pinned_account"] = None
            self._write_config(cfg)
            return len(aliases)

    def select_for_submit(
        self,
        explicit_alias: str | None = None,
        *,
        now: float | None = None,
    ) -> AccountState:
        """Select the account for submission enforcing disabled hard-lock, pinned/auto policy, and 183s CD."""
        now_ts = time.time() if now is None else now
        cfg = self._read_config()
        all_states = {alias: self._build_state(alias, rec, cfg, now_ts) for alias, rec in cfg["accounts"].items()}

        if explicit_alias:
            cleaned = validate_alias(explicit_alias)
            state = all_states.get(cleaned)
            if not state:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'；请先运行 login --alias {cleaned}")
            if not state.enabled:
                raise CANNJudgeError(
                    f"账号 '{cleaned}' 已禁用，拦截本次提交；如需恢复请执行 account enable {cleaned}"
                )
            if not state.session_valid:
                raise CANNJudgeError(f"账号 '{cleaned}' 会话已过期或损坏，请重新登录: {state.session_error}")
            if state.cooldown_remaining > 0:
                raise CooldownBlockedError(state.cooldown_remaining, state, [state], mode="explicit")
            return state

        if cfg.get("routing_mode") == "pinned":
            pinned_alias = cfg.get("pinned_account")
            state = all_states.get(pinned_alias) if pinned_alias else None
            if not state:
                raise CANNJudgeError("当前处于固定账号模式，但固定目标不存在；请运行 account pin <别名> 或 account unpin")
            if not state.enabled:
                raise CANNJudgeError(f"固定账号 '{state.alias}' 已被禁用，请先启用或切换自动轮换")
            if not state.session_valid:
                raise CANNJudgeError(f"固定账号 '{state.alias}' 会话已过期，请重新登录")
            if state.cooldown_remaining > 0:
                raise CooldownBlockedError(state.cooldown_remaining, state, [state], mode="pinned")
            return state

        # Auto-rotate mode
        if not all_states:
            raise CANNJudgeError("尚未登录任何账号，请先运行 login")
        enabled_states = [s for s in all_states.values() if s.enabled]
        if not enabled_states:
            raise CANNJudgeError("所有已配置账号均已禁用，请至少启用一个账号后再提交")
        eligible = [s for s in enabled_states if s.session_valid]
        if not eligible:
            raise CANNJudgeError("所有已启用账号的会话均已过期或无效，请重新登录")

        ready = [s for s in eligible if s.cooldown_remaining <= 0.0]
        if ready:
            # LRU round-robin: never-submitted first, then earliest last_submit_at, tie-break by alias
            ready.sort(key=lambda s: (s.last_submit_at or 0.0, s.alias))
            return ready[0]

        eligible.sort(key=lambda s: (s.cooldown_remaining, s.last_submit_at or 0.0, s.alias))
        fastest = eligible[0]
        raise CooldownBlockedError(fastest.cooldown_remaining, fastest, eligible, mode="auto")

    def preview_submit_target(
        self,
        explicit_alias: str | None = None,
        *,
        now: float | None = None,
    ) -> tuple[AccountState | None, float, str]:
        """Non-throwing helper for dry-run / UI showing which account would be picked and its CD."""
        try:
            chosen = self.select_for_submit(explicit_alias, now=now)
            return chosen, 0.0, "READY"
        except CooldownBlockedError as exc:
            return exc.next_account, exc.wait_seconds, "COOLDOWN"
        except CANNJudgeError as exc:
            return None, 0.0, str(exc)

    def select_for_read(
        self,
        explicit_alias: str | None = None,
        *,
        require_login: bool = False,
        now: float | None = None,
    ) -> AccountState | None:
        """Select a valid account for read-only API calls (query/download/rank); ignores cooldown."""
        now_ts = time.time() if now is None else now
        cfg = self._read_config()
        all_states = {alias: self._build_state(alias, rec, cfg, now_ts) for alias, rec in cfg["accounts"].items()}

        if explicit_alias:
            cleaned = validate_alias(explicit_alias)
            state = all_states.get(cleaned)
            if not state:
                raise CANNJudgeError(f"未找到账号 '{cleaned}'")
            if not state.session_valid:
                raise CANNJudgeError(f"账号 '{cleaned}' 会话已过期，请重新登录")
            return state

        pinned_alias = cfg.get("pinned_account")
        if cfg.get("routing_mode") == "pinned" and pinned_alias in all_states:
            pinned_state = all_states[pinned_alias]
            if pinned_state.session_valid:
                return pinned_state

        for state in sorted(all_states.values(), key=lambda s: (0 if s.enabled else 1, s.alias)):
            if state.session_valid:
                return state

        if require_login:
            raise CANNJudgeError("尚未登录有效账号，请先运行 login")
        return None

    def get_own_user_map(self) -> dict[str, AccountState]:
        """Return mapping {user_id: AccountState} for highlighting all own accounts on rankings."""
        result: dict[str, AccountState] = {}
        for state in self.list_accounts():
            if state.user_id:
                result[state.user_id] = state
        return result

    def get_pool_overview(self, now: float | None = None) -> dict[str, Any]:
        """Summary payload used by CLI status output."""
        now_ts = time.time() if now is None else now
        cfg = self._read_config()
        states = self.list_accounts(now=now_ts)
        target, wait_secs, status = self.preview_submit_target(now=now_ts)
        return {
            "server_now": now_ts,
            "cooldown_seconds": int(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)),
            "routing_mode": cfg.get("routing_mode", "auto"),
            "pinned_account": cfg.get("pinned_account"),
            "default_team": str(cfg.get("default_team") or ""),
            "ready_count": sum(1 for s in states if s.ready_for_submit),
            "enabled_count": sum(1 for s in states if s.enabled and s.session_valid),
            "total_count": len(states),
            "next_submit_status": status,
            "next_submit_account": target.alias if target else None,
            "next_wait_seconds": round(wait_secs, 2),
            "accounts": [s.to_dict() for s in states],
        }
