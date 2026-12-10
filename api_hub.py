#!/usr/bin/env python3
"""Personal API Hub — 읽기 전용 공통 API 호출 코어 (P1).

공공채용 수집기(Apps Script)의 계약을 그대로 따른다:
- 상태 코드: docs/PERSONAL_API_HUB_INTERFACE.md 6절 (SUCCESS, QUOTA_GUARD, SKIPPED_NO_KEY ...)
- 일일 한도: KST 날짜별 도구별 호출 수 (01_Config.gs canCallSourceWithinQuota 와 같은 방식)
- 마스킹: serviceKey/authKey/apiKey/token/secret 쿼리값과 실제 키 문자열을 **** 로 (02_Utils.gs maskSensitiveText)

안전 원칙
- GET(읽기)만 허용. 등록 시 read_only=True, method=GET 이 아니면 거부한다.
- 인증정보는 환경 변수 이름만 등록소에 적고, 값은 호출 순간에만 읽는다. 응답·로그·캐시 키에 넣지 않는다.
- 새 API 키 발급·유료 호출 없음. 테스트는 모의 전송(MockTransport)만 사용한다.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Protocol

HUB_VERSION = "0.4.0"
KST = dt.timezone(dt.timedelta(hours=9))
DEFAULT_STATE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PersonalApiHub" / "hub.sqlite3"

# 표준 상태 코드 (수집기 6절 + Hub 전송 계층 확장)
SUCCESS = "SUCCESS"
SKIPPED_DISABLED = "SKIPPED_DISABLED"
SKIPPED_NO_KEY = "SKIPPED_NO_KEY"
PENDING_CONFIG = "PENDING_CONFIG"
QUOTA_GUARD = "QUOTA_GUARD"
AUTH_POLICY_RESTRICTED = "AUTH_POLICY_RESTRICTED"
HTTP_ERROR = "HTTP_ERROR"
API_ERROR = "API_ERROR"
PARSE_ERROR = "PARSE_ERROR"
TIMEOUT = "TIMEOUT"
NETWORK_ERROR = "NETWORK_ERROR"
RATE_LIMITED = "RATE_LIMITED"
NOT_FOUND = "NOT_FOUND"
UNKNOWN_TOOL = "UNKNOWN_TOOL"
INVALID_PARAMS = "INVALID_PARAMS"

RETRYABLE = {TIMEOUT, NETWORK_ERROR, RATE_LIMITED}
SECRET_PARAM_RE = re.compile(
    r"((?:serviceKey|ServiceKey|authKey|apiKey|api_key|key|token|access_token|secret|client_secret)=)([^&\s\"']+)",
    re.IGNORECASE)
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def iso(t: dt.datetime) -> str:
    return t.astimezone(KST).isoformat(timespec="seconds")


def mask(text: Any, secrets: list[str] | None = None) -> str:
    s = "" if text is None else str(text)
    s = SECRET_PARAM_RE.sub(r"\1****", s)
    s = BEARER_RE.sub(r"\1****", s)
    for sec in secrets or []:
        if sec and len(sec) >= 4:
            s = s.replace(sec, "****").replace(urllib.parse.quote(sec, safe=""), "****")
    return s


# ---------------------------------------------------------------- 등록소

@dataclass
class Tool:
    tool_id: str
    name: str
    base_url: str
    source_name: str
    method: str = "GET"
    read_only: bool = True
    enabled: bool = True
    auth_env: str | None = None          # 환경 변수 이름(값 아님)
    auth_param: str | None = None        # 쿼리 파라미터 이름 (예: serviceKey)
    auth_header: str | None = None       # 헤더 이름 (예: Authorization) — 값 앞에 auth_prefix
    auth_prefix: str = ""
    daily_limit: int | None = None       # 무료 한도
    quota_margin: float = 0.9            # 한도의 90%에서 멈춤 (수집기 안전 상한과 같은 취지)
    cache_ttl: int = 3600
    timeout: float = 10.0
    max_retries: int = 2
    allowed_params: list[str] | None = None
    response: str = "json"               # json | text | xml
    updated_field: str | None = None     # 응답 JSON의 최종 갱신일 경로 (a.b.c)
    registry_ref: str | None = None      # 외부 도구 등록소 ID (예: ET-006) — 참조만
    notes: str = ""

    def validate(self) -> None:
        if not re.fullmatch(r"[a-z0-9_.-]{2,64}", self.tool_id):
            raise ValueError(f"tool_id 형식 오류: {self.tool_id}")
        if self.method.upper() != "GET" or not self.read_only:
            raise ValueError(f"{self.tool_id}: 읽기 전용(GET) 도구만 등록할 수 있습니다")
        u = urllib.parse.urlparse(self.base_url)
        if u.scheme not in ("https", "http") or not u.netloc:
            raise ValueError(f"{self.tool_id}: base_url 오류")
        if u.scheme == "http" and u.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError(f"{self.tool_id}: 외부 API는 https만 허용합니다")
        if SECRET_PARAM_RE.search(self.base_url):
            raise ValueError(f"{self.tool_id}: base_url에 키를 넣지 마세요. auth_env를 쓰세요")
        if (self.auth_param or self.auth_header) and not self.auth_env:
            raise ValueError(f"{self.tool_id}: auth_env(환경 변수 이름)가 필요합니다")


class Registry:
    def __init__(self, tools: list[Tool] | None = None):
        self._tools: dict[str, Tool] = {}
        for t in tools or []:
            self.register(t)

    def register(self, tool: Tool) -> None:
        tool.validate()
        if tool.tool_id in self._tools:
            raise ValueError(f"중복 등록: {tool.tool_id}")
        self._tools[tool.tool_id] = tool

    def get(self, tool_id: str) -> Tool | None:
        return self._tools.get(tool_id)

    def list(self) -> list[dict]:
        out = []
        for t in self._tools.values():
            out.append({"tool_id": t.tool_id, "name": t.name, "source_name": t.source_name,
                        "enabled": t.enabled, "needs_key": bool(t.auth_env),
                        "key_configured": bool(t.auth_env and os.environ.get(t.auth_env)),
                        "daily_limit": t.daily_limit, "registry_ref": t.registry_ref})
        return out

    @classmethod
    def from_json(cls, path: str | Path) -> "Registry":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        fields = Tool.__dataclass_fields__.keys()
        return cls([Tool(**{k: v for k, v in item.items() if k in fields}) for item in data["tools"]])


# ---------------------------------------------------------------- 전송 계층

@dataclass
class RawResponse:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


class Transport(Protocol):
    def get(self, url: str, headers: dict[str, str], timeout: float) -> RawResponse: ...


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """리다이렉트 가드(교차검증 CC-02): https→http 다운그레이드와 다른 호스트로의 이동을 거부한다.
    urllib은 리다이렉트 때 Authorization 등 헤더를 새 주소로 그대로 복사하므로, 키가 다른 호스트로 새는 것을 막는다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if old.scheme == "https" and new.scheme != "https":
            raise urllib.error.HTTPError(req.full_url, code, "리다이렉트 거부: https→http 다운그레이드", headers, fp)
        if (new.hostname or "").lower() != (old.hostname or "").lower() or new.port != old.port:
            raise urllib.error.HTTPError(req.full_url, code, "리다이렉트 거부: 다른 호스트", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener_for(url: str):
    """루프백 주소는 시스템 프록시(HTTP_PROXY 등)를 거치지 않는다(교차검증 CC-02)."""
    handlers = [SafeRedirectHandler()]
    if (urllib.parse.urlsplit(url).hostname or "").lower() in LOOPBACK_HOSTS:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


class UrllibTransport:
    def get(self, url, headers, timeout):
        req = urllib.request.Request(url, headers={"User-Agent": f"PersonalApiHub/{HUB_VERSION}", **headers})
        try:
            with build_opener_for(url).open(req, timeout=timeout) as r:
                return RawResponse(r.status, r.read(5 * 1024 * 1024), {k.lower(): v for k, v in r.headers.items()})
        except urllib.error.HTTPError as e:
            return RawResponse(e.code, e.read(65536) if e.fp else b"", {k.lower(): v for k, v in (e.headers or {}).items()})


class TransportTimeout(Exception):
    pass


class TransportNetworkError(Exception):
    pass


# ---------------------------------------------------------------- 상태 저장 (한도·캐시·호출 기록)

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage(day TEXT, tool_id TEXT, calls INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day, tool_id));
CREATE TABLE IF NOT EXISTS cache(key TEXT PRIMARY KEY, tool_id TEXT, stored_at REAL, expires_at REAL, envelope TEXT);
CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY, at TEXT, tool_id TEXT, status TEXT, http_status INTEGER,
  attempts INTEGER, cache_hit INTEGER, elapsed_ms INTEGER, error TEXT);
"""


class State:
    def __init__(self, path: str | Path = DEFAULT_STATE):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.con = sqlite3.connect(str(path), check_same_thread=False)
        self.con.executescript(STATE_SCHEMA)

    def used(self, tool_id: str, day: str) -> int:
        with self.lock:
            r = self.con.execute("SELECT calls FROM usage WHERE day=? AND tool_id=?", (day, tool_id)).fetchone()
        return r[0] if r else 0

    def add_usage(self, tool_id: str, day: str) -> None:
        with self.lock, self.con:
            self.con.execute("INSERT INTO usage VALUES(?,?,1) ON CONFLICT(day, tool_id) DO UPDATE SET calls=calls+1",
                             (day, tool_id))

    def cache_get(self, key: str, now: float) -> dict | None:
        with self.lock:
            r = self.con.execute("SELECT envelope, expires_at FROM cache WHERE key=?", (key,)).fetchone()
        if r and r[1] > now:
            return json.loads(r[0])
        return None

    def cache_put(self, key: str, tool_id: str, env: dict, now: float, ttl: int) -> None:
        with self.lock, self.con:
            self.con.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?,?)",
                             (key, tool_id, now, now + ttl, json.dumps(env, ensure_ascii=False)))

    def log_call(self, env: dict, elapsed_ms: int) -> None:
        with self.lock, self.con:
            self.con.execute("INSERT INTO calls(at, tool_id, status, http_status, attempts, cache_hit, elapsed_ms, error)"
                             " VALUES(?,?,?,?,?,?,?,?)",
                             (env["fetched_at"], env["tool_id"], env["status"], env.get("http_status"),
                              env["attempts"], int(env["cache_hit"]), elapsed_ms, env.get("error")))

    def health(self, tool_id: str) -> dict:
        """도구별 마지막 성공·마지막 상태·최근 오류(이미 마스킹된 값)를 돌려준다."""
        with self.lock:
            last = self.con.execute("SELECT at, status, error FROM calls WHERE tool_id=? AND cache_hit=0"
                                    " ORDER BY id DESC LIMIT 1", (tool_id,)).fetchone()
            ok = self.con.execute("SELECT at FROM calls WHERE tool_id=? AND status=? ORDER BY id DESC LIMIT 1",
                                  (tool_id, SUCCESS)).fetchone()
            err = self.con.execute("SELECT at, status, error FROM calls WHERE tool_id=? AND status NOT IN (?,?,?)"
                                   " ORDER BY id DESC LIMIT 1",
                                   (tool_id, SUCCESS, SKIPPED_DISABLED, SKIPPED_NO_KEY)).fetchone()
        return {"last_attempt_at": last[0] if last else None, "last_status": last[1] if last else None,
                "last_success_at": ok[0] if ok else None,
                "last_error": ({"at": err[0], "status": err[1], "error": err[2]} if err else None)}

    def recent_calls(self, limit: int = 20) -> list[dict]:
        with self.lock:
            cur = self.con.execute("SELECT at, tool_id, status, http_status, attempts, cache_hit, elapsed_ms, error"
                                   " FROM calls ORDER BY id DESC LIMIT ?", (limit,))
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------- 허브

def normalize_http(status: int) -> str:
    if 200 <= status < 300:
        return SUCCESS
    if status in (401, 403):
        return AUTH_POLICY_RESTRICTED
    if status == 404:
        return NOT_FOUND
    if status == 429:
        return RATE_LIMITED
    if status in (408, 504):
        return TIMEOUT
    if status >= 500:
        return NETWORK_ERROR if status in (502, 503) else HTTP_ERROR
    return HTTP_ERROR


CONNECTION_LABELS = {"OFF": "비활성", "NO_KEY": "키 미설정(보류)", "NEVER": "미호출", "OK": "정상", "ERROR": "오류"}


def connection_state(enabled: bool, key_ok: bool, last_status: str | None) -> str:
    if not enabled:
        return "OFF"
    if not key_ok:
        return "NO_KEY"
    if last_status is None:
        return "NEVER"
    return "OK" if last_status == SUCCESS else "ERROR"


def render_status(status: dict, fmt: str = "markdown") -> str:
    """등록 도구별 연결 상태·마지막 성공·최근 오류·출처·무료 한도 표."""
    rows = []
    for t in status["tools"]:
        limit = f"{t['used_today']}/{t['guard_at']} (한도 {t['daily_limit']})" if t.get("daily_limit") else f"{t['used_today']}/제한 없음"
        err = t.get("last_error") or {}
        rows.append([t["tool_id"], CONNECTION_LABELS.get(t["connection"], t["connection"]),
                     t.get("last_success_at") or "-",
                     (f"{err.get('at')} {err.get('status')}: {(err.get('error') or '')[:80]}" if err else "-"),
                     f"{t['source_name']} · {urllib.parse.unquote(t['source_url'])}" +(f" · {t['registry_ref']}" if t.get("registry_ref") else ""),
                     limit])
    head = ["도구", "연결 상태", "마지막 성공", "최근 오류", "출처", "오늘 사용/안전 상한"]
    if fmt == "json":
        return json.dumps([dict(zip(head, r)) for r in rows], ensure_ascii=False, indent=2)
    esc = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
    lines = [f"Personal API Hub {status['hub_version']} 상태 ({status['day_kst']} KST)", "",
             "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def _dig(obj: Any, path: str) -> Any:
    for part in path.split("."):
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


class Hub:
    def __init__(self, registry: Registry, state: State | None = None, transport: Transport | None = None,
                 env: dict[str, str] | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time, today: Callable[[], str] | None = None,
                 backoff_base: float = 0.5, backoff_cap: float = 8.0):
        self.registry = registry
        self.state = state or State()
        self.transport = transport or UrllibTransport()
        self.env = env if env is not None else os.environ
        self.sleep = sleep
        self.clock = clock
        self.today = today or (lambda: now_kst().strftime("%Y-%m-%d"))
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._inflight: dict[str, threading.Lock] = {}
        self._inflight_guard = threading.Lock()

    # -- 공개 API -------------------------------------------------------
    def call(self, tool_id: str, params: dict | None = None, *, use_cache: bool = True) -> dict:
        """표준 응답 봉투를 반환한다. 예외를 던지지 않는다."""
        start = self.clock()
        params = dict(params or {})
        tool = self.registry.get(tool_id)
        if tool is None:
            return self._envelope(tool_id, None, UNKNOWN_TOOL, error="등록되지 않은 도구")
        if not tool.enabled:
            return self._finish(self._envelope(tool_id, tool, SKIPPED_DISABLED), start)
        if tool.allowed_params is not None:
            bad = sorted(set(params) - set(tool.allowed_params))
            if bad:
                return self._finish(self._envelope(tool_id, tool, INVALID_PARAMS, error=f"허용되지 않은 파라미터: {bad}"), start)
        if tool.auth_param and tool.auth_param in params:
            return self._finish(self._envelope(tool_id, tool, INVALID_PARAMS, error="키는 파라미터로 넘기지 마세요"), start)
        secret = None
        if tool.auth_env:
            secret = self.env.get(tool.auth_env) or None
            if not secret:
                return self._finish(self._envelope(tool_id, tool, SKIPPED_NO_KEY,
                                                   error=f"환경 변수 {tool.auth_env} 미설정"), start)
        key = self.cache_key(tool, params)
        if use_cache:
            hit = self.state.cache_get(key, self.clock())
            if hit is not None:
                return self._finish(dict(hit, cache_hit=True, attempts=0), start)
        lock = self._key_lock(key)
        with lock:  # 같은 요청이 동시에 들어오면 한 번만 호출하고 나머지는 캐시를 받는다
            if use_cache:
                hit = self.state.cache_get(key, self.clock())
                if hit is not None:
                    return self._finish(dict(hit, cache_hit=True, attempts=0), start)
            env = self._fetch(tool, params, secret)
            if env["status"] == SUCCESS and tool.cache_ttl > 0:
                self.state.cache_put(key, tool.tool_id, env, self.clock(), tool.cache_ttl)
            return self._finish(env, start)

    def status(self) -> dict:
        day = self.today()
        tools = []
        for t in self.registry.list():
            tool = self.registry.get(t["tool_id"])
            used = self.state.used(t["tool_id"], day)
            health = self.state.health(t["tool_id"])
            key_ok = (not tool.auth_env) or bool(self.env.get(tool.auth_env))
            t.update(used_today=used, guard_at=self._guard(tool), source_url=mask(tool.base_url),
                     key_configured=bool(tool.auth_env and self.env.get(tool.auth_env)), **health)
            t["connection"] = connection_state(tool.enabled, key_ok, health["last_status"])
            tools.append(t)
        return {"hub_version": HUB_VERSION, "day_kst": day, "tools": tools, "recent_calls": self.state.recent_calls(10)}

    def probe(self, only: list[str] | None = None) -> list[dict]:
        """활성·키 준비된 도구마다 최소 1회 호출(캐시 무시). 비활성·키 없음은 호출하지 않고 사유만 기록."""
        out = []
        for t in self.registry.list():
            if only and t["tool_id"] not in only:
                continue
            env = self.call(t["tool_id"], {}, use_cache=False)
            out.append({k: env[k] for k in ("tool_id", "status", "http_status", "attempts", "fetched_at",
                                            "data_updated_at", "error")})
        return out

    @staticmethod
    def cache_key(tool: Tool, params: dict) -> str:
        norm = json.dumps(sorted((str(k), str(v)) for k, v in params.items()), ensure_ascii=False)
        return hashlib.sha256(f"{tool.tool_id}|{tool.base_url}|{norm}".encode()).hexdigest()

    # -- 내부 -----------------------------------------------------------
    def _key_lock(self, key: str) -> threading.Lock:
        with self._inflight_guard:
            return self._inflight.setdefault(key, threading.Lock())

    @staticmethod
    def _guard(tool: Tool | None) -> int | None:
        if tool is None or not tool.daily_limit:
            return None
        return max(1, int(tool.daily_limit * tool.quota_margin))

    def _build(self, tool: Tool, params: dict, secret: str | None) -> tuple[str, dict]:
        q = {k: v for k, v in params.items()}
        headers: dict[str, str] = {}
        if secret and tool.auth_param:
            q[tool.auth_param] = secret
        if secret and tool.auth_header:
            headers[tool.auth_header] = tool.auth_prefix + secret
        sep = "&" if "?" in tool.base_url else "?"
        url = tool.base_url + (sep + urllib.parse.urlencode(q, doseq=True) if q else "")
        return url, headers

    def _fetch(self, tool: Tool, params: dict, secret: str | None) -> dict:
        secrets = [secret] if secret else []
        day = self.today()
        attempts, last = 0, None
        url, headers = self._build(tool, params, secret)
        while attempts <= tool.max_retries:
            guard = self._guard(tool)
            if guard is not None and self.state.used(tool.tool_id, day) >= guard:
                return self._envelope(tool.tool_id, tool, QUOTA_GUARD, attempts=attempts,
                                      error=f"일일 한도 안전 상한 {guard}/{tool.daily_limit} 도달")
            attempts += 1
            self.state.add_usage(tool.tool_id, day)  # 실패한 호출도 한도에 포함(보수적)
            retry_after = None
            try:
                raw = self.transport.get(url, headers, tool.timeout)
            except (TransportTimeout, TimeoutError) as e:
                last = self._envelope(tool.tool_id, tool, TIMEOUT, attempts=attempts, error=mask(e, secrets))
            except (TransportNetworkError, urllib.error.URLError, OSError) as e:
                last = self._envelope(tool.tool_id, tool, NETWORK_ERROR, attempts=attempts, error=mask(e, secrets))
            else:
                code = normalize_http(raw.status)
                if code == SUCCESS:
                    return self._parse(tool, raw, attempts, secrets)
                snippet = mask(raw.body[:300].decode("utf-8", "replace"), secrets)
                last = self._envelope(tool.tool_id, tool, code, http_status=raw.status, attempts=attempts,
                                      error=f"HTTP {raw.status}: {snippet}")
                retry_after = raw.headers.get("retry-after")
            if last["status"] not in RETRYABLE or attempts > tool.max_retries:
                break
            self.sleep(self._backoff(attempts, retry_after))
        return last

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(self.backoff_cap * 4, max(0.0, float(retry_after)))
            except ValueError:
                pass
        base = min(self.backoff_cap, self.backoff_base * (2 ** (attempt - 1)))
        return base * (0.5 + random.random() / 2)  # 지터

    def _parse(self, tool: Tool, raw: RawResponse, attempts: int, secrets: list[str]) -> dict:
        text = raw.body.decode("utf-8", "replace")
        data: Any = text
        updated = None
        if tool.response == "json":
            try:
                data = json.loads(text)
            except ValueError as e:
                return self._envelope(tool.tool_id, tool, PARSE_ERROR, http_status=raw.status, attempts=attempts,
                                      error=mask(f"JSON 파싱 실패: {e}", secrets))
            # 공공데이터포털형 오류: HTTP 200 + resultCode != 00
            rc = _dig(data, "response.header.resultCode") or _dig(data, "resultCode")
            if rc not in (None, "00", "0", 0, "INFO-000"):
                msg = _dig(data, "response.header.resultMsg") or _dig(data, "resultMsg") or ""
                code = QUOTA_GUARD if str(rc) in ("22",) else (
                    AUTH_POLICY_RESTRICTED if str(rc) in ("20", "30", "31", "32") else API_ERROR)
                return self._envelope(tool.tool_id, tool, code, http_status=raw.status, attempts=attempts,
                                      error=mask(f"resultCode {rc}: {msg}", secrets))
            if tool.updated_field:
                v = _dig(data, tool.updated_field)
                updated = str(v) if v is not None else None
        if updated is None and raw.headers.get("last-modified"):
            try:
                updated = iso(parsedate_to_datetime(raw.headers["last-modified"]))
            except (TypeError, ValueError):
                updated = None
        return self._envelope(tool.tool_id, tool, SUCCESS, http_status=raw.status, attempts=attempts,
                              data=data, data_updated_at=updated)

    def _envelope(self, tool_id, tool: Tool | None, status, *, http_status=None, attempts=0, data=None,
                  data_updated_at=None, error=None) -> dict:
        return {"hub_version": HUB_VERSION, "tool_id": tool_id, "ok": status == SUCCESS, "status": status,
                "http_status": http_status, "attempts": attempts, "cache_hit": False,
                "source": {"name": tool.source_name if tool else None,
                           "base_url": mask(tool.base_url) if tool else None,
                           "registry_ref": tool.registry_ref if tool else None},
                "fetched_at": iso(now_kst()), "data_updated_at": data_updated_at,
                "data": data, "error": error}

    def _finish(self, env: dict, start: float) -> dict:
        self.state.log_call(env, int((self.clock() - start) * 1000))
        return env


# ---------------------------------------------------------------- 채용수집 DB 시트 어댑터 (명세 4절 방식 B)

CANONICAL_FIELDS = [
    "record_uid", "source_id", "source_name", "record_type", "external_id", "org_name", "title", "category_field",
    "hire_type", "recruit_type", "work_region", "headcount", "start_date", "end_date", "d_day", "status",
    "change_state", "changed_fields", "source_url", "content_hash", "first_seen_at", "last_seen_at",
    "last_changed_at", "raw_summary"]


# 키 관련 열이라도 값이 '설정 여부'뿐이면 그대로 보여준다(수집기는 SET/NOT_SET만 기록)
SAFE_STATE_VALUES = {"", "TRUE", "FALSE", "true", "false", "SET", "NOT_SET", "ON", "OFF", "PENDING_PORTAL_URL"}


class SheetReader(Protocol):
    def read(self, tab: str) -> list[list[str]]: ...


class CsvExportReader:
    """사용자가 내려받은 시트 CSV(탭별)를 읽는다. 새 인증·키가 필요 없다."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def read(self, tab: str) -> list[list[str]]:
        import csv
        p = self.folder / f"{tab}.csv"
        with open(p, encoding="utf-8-sig", newline="") as f:
            return list(csv.reader(f))


class SheetAccessDenied(Exception):
    """시트 읽기 권한 없음(HTTP 401/403 등)."""


class SheetSchemaChanged(ValueError):
    """수집기 열 계약(24열)과 시트 헤더가 다름."""


EMPTY_CACHE = "EMPTY_CACHE"
EMPTY_CACHE_HINT = ("values 덤프 파일이 아직 없음 — Sheets 커넥터로 받은 values.get 응답을 "
                    "HUB_VALUES_DIR(기본 %LOCALAPPDATA%\\PersonalApiHub\\sheets)\\<탭>.json 으로 저장하면 해결")


class ValuesJsonReader:
    """Sheets API values.get 응답 모양({"range":..., "values":[[...]]})을 탭별 JSON 파일로 읽는다.

    GPT·Claude·Antigravity가 각자의 Google Sheets 커넥터로 받은 응답을 그대로 저장하면
    같은 어댑터·같은 검증을 거친다(새 인증·키 불필요). 파일명: <탭>.json
    """

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def read(self, tab: str) -> list[list[str]]:
        p = self.folder / f"{tab}.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("error"):
            code = (data["error"] or {}).get("code") if isinstance(data["error"], dict) else None
            if code in (401, 403) or "PERMISSION" in json.dumps(data["error"]).upper():
                raise SheetAccessDenied(mask(str(data["error"])[:200]))
            raise OSError(mask(str(data["error"])[:200]))
        values = data.get("values", []) if isinstance(data, dict) else data
        return [[("" if c is None else str(c)) for c in row] for row in values]


class SheetsApiReader:
    """Google Sheets API v4 values.get(GET)만 호출하는 읽기 전용 리더 — 기본 비활성.

    접근 토큰은 환경 변수(auth_env)에서 호출 순간에만 읽는다. 토큰 발급·갱신·공유·쓰기 엔드포인트는
    코드에 없다(테스트가 URL을 검사). 실제 사용은 사용자가 읽기 전용 범위 토큰을 승인한 뒤에만.
    """
    BASE = "https://sheets.googleapis.com/v4/spreadsheets/"

    def __init__(self, spreadsheet_id: str, transport: Transport | None = None, env: dict | None = None,
                 auth_env: str = "GOOGLE_SHEETS_READONLY_TOKEN", timeout: float = 15.0, max_rows: int = 6000):
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,80}", spreadsheet_id):
            raise ValueError("spreadsheet_id 형식 오류")
        self.sid, self.transport = spreadsheet_id, transport or UrllibTransport()
        self.env = env if env is not None else os.environ
        self.auth_env, self.timeout, self.max_rows = auth_env, timeout, max_rows

    def url(self, tab: str) -> str:
        rng = urllib.parse.quote(f"'{tab}'!A1:Z{self.max_rows}", safe="")
        return f"{self.BASE}{self.sid}/values/{rng}?majorDimension=ROWS&valueRenderOption=FORMATTED_VALUE"

    def read(self, tab: str) -> list[list[str]]:
        token = self.env.get(self.auth_env)
        if not token:
            raise SheetAccessDenied(f"환경 변수 {self.auth_env} 미설정(읽기 전용 토큰 승인 필요)")
        raw = self.transport.get(self.url(tab), {"Authorization": "Bearer " + token}, self.timeout)
        if raw.status in (401, 403):
            raise SheetAccessDenied(f"HTTP {raw.status}")
        if raw.status != 200:
            raise OSError(mask(f"HTTP {raw.status}: {raw.body[:200].decode('utf-8', 'replace')}", [token]))
        values = json.loads(raw.body.decode("utf-8")).get("values", [])
        return [[str(c) for c in row] for row in values]


class CollectorSheetAdapter:
    """hubQueryCollectedJobs / hubGetCollectorStatus 와 같은 의미의 읽기 전용 조회."""
    JOBS_TAB = "수집_채용공고"
    STATUS_TAB = "수집_설정상태"

    def __init__(self, reader: SheetReader):
        self.reader = reader
        self.duplicates: list[str] = []

    def _records(self) -> list[dict]:
        rows = self.reader.read(self.JOBS_TAB)
        self.duplicates = []
        if not rows:
            return []
        header = [h.strip() for h in rows[0]]
        if header[:len(CANONICAL_FIELDS)] != CANONICAL_FIELDS:
            missing = [f for f in CANONICAL_FIELDS if f not in header]
            if missing:
                raise SheetSchemaChanged(f"수집_채용공고 열 계약 불일치(누락 {missing[:5]})")
        idx = {h: i for i, h in enumerate(header)}
        out, seen = [], set()
        for r in rows[1:]:
            if not any(c.strip() for c in r):
                continue
            rec = {f: (r[idx[f]] if idx[f] < len(r) else "") for f in CANONICAL_FIELDS}
            uid = rec["record_uid"]
            if uid in seen:  # 같은 record_uid가 두 번 → 첫 행만 사용하고 보고
                self.duplicates.append(uid)
                continue
            seen.add(uid)
            out.append(rec)
        return out

    def safe_query(self, **kw) -> dict:
        """예외 대신 상태를 돌려준다: SUCCESS / EMPTY / AUTH_POLICY_RESTRICTED / SCHEMA_CHANGED / READ_ERROR."""
        base = {"schemaVersion": "1.0.0", "fetched_at": iso(now_kst()), "source": self.JOBS_TAB}
        try:
            res = self.query(**kw)
        except SheetAccessDenied as e:
            return {**base, "status": AUTH_POLICY_RESTRICTED, "error": mask(e), "totalMatched": 0, "items": []}
        except SheetSchemaChanged as e:
            return {**base, "status": "SCHEMA_CHANGED", "error": str(e), "totalMatched": 0, "items": []}
        except FileNotFoundError:
            return {**base, "status": EMPTY_CACHE, "error": EMPTY_CACHE_HINT, "totalMatched": 0, "items": []}
        except (OSError, ValueError, KeyError) as e:
            return {**base, "status": "READ_ERROR", "error": mask(e)[:200], "totalMatched": 0, "items": []}
        status = SUCCESS if res["totalMatched"] else "EMPTY"
        return {**base, **res, "status": status, "duplicates": sorted(set(self.duplicates))}

    @staticmethod
    def live_deadline(end_date: str, today: dt.date) -> tuple[str, bool]:
        """저장된 d_day 는 수집 시점 값이라 캐시가 오래되면 틀린다. 조회 시점(KST) 기준으로 다시 계산한다."""
        try:
            end = dt.date.fromisoformat((end_date or "").strip()[:10])
        except ValueError:
            return "", False
        days = (end - today).days
        if days < 0:
            return "마감", True
        return ("D-DAY" if days == 0 else f"D-{days}"), False

    def query(self, status: str = "진행중", source_id: str = "", record_type: str = "JOB",
              keyword: str = "", limit: int = 50, today: dt.date | None = None) -> dict:
        today = today or now_kst().date()
        kw = keyword.strip().lower()
        items = []
        for rec in self._records():
            if status and rec["status"] != status:
                continue
            if source_id and rec["source_id"] != source_id:
                continue
            if record_type and rec["record_type"] != record_type:
                continue
            if kw and kw not in " ".join([rec["title"], rec["org_name"], rec["category_field"],
                                          rec["raw_summary"]]).lower():
                continue
            live, passed = self.live_deadline(rec["end_date"], today)
            items.append({**rec, "d_day_live": live, "deadline_passed": passed})
        items.sort(key=lambda r: (r["end_date"] == "", r["end_date"], r["title"]))  # 마감 임박순, 상시는 뒤
        return {"schemaVersion": "1.0.0", "totalMatched": len(items),
                "deadlinePassedCount": sum(1 for r in items if r["deadline_passed"]),
                "liveDdayBasis": today.isoformat(), "items": items[:max(0, int(limit))]}

    def collector_status(self) -> dict:
        rows = self.reader.read(self.STATUS_TAB)
        if not rows:
            return {"schemaVersion": "1.0.0", "sources": []}
        header = rows[0]
        sources = [dict(zip(header, r)) for r in rows[1:] if any(c.strip() for c in r)]
        for s in sources:  # 방어적 마스킹: 상태 탭에 키가 섞여 들어와도 노출하지 않음
            for k, v in list(s.items()):
                if re.search(r"key|token|secret", k, re.IGNORECASE) and v not in SAFE_STATE_VALUES:
                    s[k] = "****"
                else:
                    s[k] = mask(v)
        return {"schemaVersion": "1.0.0", "sources": sources}


# ---------------------------------------------------------------- 채용 DB 로컬 캐시 갱신

DEFAULT_VALUES_DIR = DEFAULT_STATE.parent / "sheets"
CACHE_META = "_cache_meta.json"
STALE_HOURS = 26          # 매일 07시 수집 기준: 하루+여유 2시간이 지나면 STALE
MIN_KEEP_RATIO = 0.5      # 새 덤프 행 수가 이전의 절반 미만이면 잘린 응답으로 보고 거부


class _ListReader:
    def __init__(self, tabs: dict[str, list[list[str]]]):
        self.tabs = tabs

    def read(self, tab: str) -> list[list[str]]:
        return self.tabs[tab]


def _parse_kst(s: str) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).strip())
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=KST)


def collection_summary(status_rows: list[list[str]]) -> dict:
    """수집_설정상태 탭 아래쪽 'GPT 브리핑 상태 요약' 행과 수집원별 last_run_at에서 완료 여부를 읽는다."""
    kv = {r[0].strip(): (r[1].strip() if len(r) > 1 else "") for r in status_rows if r and r[0].strip()}
    runs = [t for r in status_rows[1:] if len(r) > 8 for t in [_parse_kst(r[8])] if t]
    return {
        "mode": kv.get("마지막 실행 모드", ""),
        "completeness": kv.get("수집 완전성 상태", ""),
        "full_complete": kv.get("실제 전체 수집 완료 여부", ""),
        "last_full_success": kv.get("마지막 전체 수집 성공 시각", ""),
        "last_run": kv.get("마지막 수집 실행 시각", ""),
        "latest_source_run": max(runs).isoformat() if runs else "",
    }


class CollectorCache:
    """Sheets 커넥터(values.get 응답 JSON)로 받은 채용 DB를 로컬 캐시로 교체한다.

    - 수집 완료(FULL·COMPLETE) 이후에만 교체: 진행 중·부분 실패·표본 실행이면 거부(기존 캐시 유지)
    - 원본 시각이 기존 캐시와 같으면 UNCHANGED(쓰기 없음)
    - 열 계약 위반·행 수 급감(절반 미만)·파일 오류는 거부하고 마지막 정상 데이터 보존
    - 교체는 임시 파일 → os.replace(원자적), 직전 캐시는 <탭>.prev.json 으로 1벌 보관
    - 원장(Google Sheets)에는 쓰지 않는다. 네트워크 호출 없음.
    """
    TABS = (CollectorSheetAdapter.STATUS_TAB, CollectorSheetAdapter.JOBS_TAB)

    def __init__(self, folder: str | Path = DEFAULT_VALUES_DIR):
        self.folder = Path(folder)

    def meta(self) -> dict:
        try:
            return json.loads((self.folder / CACHE_META).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _load(path: str | Path) -> dict:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("error"):
            raise ValueError("덤프에 오류 응답이 들어 있음: " + mask(str(data["error"])[:120]))
        if isinstance(data, list):
            data = {"values": data}
        if not isinstance(data, dict) or not isinstance(data.get("values"), list):
            raise ValueError("values.get 응답 형식이 아님({range, values})")
        return data

    def freshness(self, now: dt.datetime | None = None) -> dict:
        now = now or now_kst()
        m = self.meta()
        if not m or not all((self.folder / f"{t}.json").exists() for t in self.TABS):
            return {"state": EMPTY_CACHE, "hint": EMPTY_CACHE_HINT}
        src = _parse_kst(m.get("source_last_full_success", ""))
        age = round((now - src).total_seconds() / 3600, 1) if src else None
        return {"state": "FRESH" if age is not None and age <= STALE_HOURS else "STALE",
                "synced_at": m.get("synced_at"), "jobs_rows": m.get("jobs_rows"),
                "source_last_full_success": m.get("source_last_full_success"),
                "source_age_hours": age, "stale_after_hours": STALE_HOURS, "via": m.get("via", "")}

    def import_dump(self, status_path: str | Path, jobs_path: str | Path, via: str = "sheets-connector",
                    force: bool = False, now: dt.datetime | None = None) -> dict:
        now = now or now_kst()
        prev = self.meta()
        try:
            status, jobs = self._load(status_path), self._load(jobs_path)
            srows = [[("" if c is None else str(c)) for c in r] for r in status["values"]]
            jrows = [[("" if c is None else str(c)) for c in r] for r in jobs["values"]]
            ad = CollectorSheetAdapter(_ListReader({CollectorSheetAdapter.STATUS_TAB: srows,
                                                    CollectorSheetAdapter.JOBS_TAB: jrows}))
            ad.collector_status()
            records = ad._records()                      # 열 계약 위반이면 SheetSchemaChanged
        except (OSError, ValueError, KeyError, SheetSchemaChanged) as e:
            return {"status": "REFUSED_INVALID", "error": mask(e)[:200], "kept": prev.get("synced_at")}
        s = collection_summary(srows)
        last_ok, last_run = _parse_kst(s["last_full_success"]), _parse_kst(s["last_run"])
        if not force:
            if not (s["mode"].upper().startswith("FULL") and s["completeness"].upper() == "COMPLETE"
                    and s["full_complete"].upper().startswith("YES") and last_ok):
                return {"status": "REFUSED_NOT_COMPLETE", "summary": s, "kept": prev.get("synced_at"),
                        "reason": "마지막 수집이 FULL·COMPLETE가 아님(진행 중·부분 실패·표본 실행) — 기존 캐시 유지"}
            if last_run and last_run > last_ok:
                return {"status": "REFUSED_IN_PROGRESS", "summary": s, "kept": prev.get("synced_at"),
                        "reason": "전체 수집 성공 이후 새 실행이 시작됨(이어받기 진행 중 가능) — 완료 후 다시 갱신"}
            old_src = _parse_kst(prev.get("source_last_full_success", ""))
            if old_src and last_ok <= old_src:
                return {"status": "UNCHANGED", "summary": s, "kept": prev.get("synced_at"),
                        "reason": "원본 수집 시각이 기존 캐시와 같거나 이전 — 쓰지 않음"}
            if prev.get("jobs_rows") and len(jrows) < prev["jobs_rows"] * MIN_KEEP_RATIO:
                return {"status": "REFUSED_SHRINK", "kept": prev.get("synced_at"),
                        "reason": f"행 수 급감 {prev['jobs_rows']}→{len(jrows)} — 잘린 응답 의심, 기존 캐시 유지"}
        self.folder.mkdir(parents=True, exist_ok=True)
        payload = {CollectorSheetAdapter.STATUS_TAB: status, CollectorSheetAdapter.JOBS_TAB: jobs}
        tmps = {}
        try:
            for tab, data in payload.items():
                t = self.folder / f".{tab}.json.tmp"
                t.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                tmps[tab] = t
            for tab, t in tmps.items():
                final = self.folder / f"{tab}.json"
                if final.exists():
                    os.replace(final, self.folder / f"{tab}.prev.json")
                os.replace(t, final)
        finally:
            for t in tmps.values():
                if t.exists():
                    t.unlink()
        meta = {"synced_at": now.isoformat(timespec="seconds"), "via": via, "jobs_rows": len(jrows),
                "records": len(records), "duplicates": len(set(ad.duplicates)),
                "source_last_full_success": last_ok.isoformat() if last_ok else "", "summary": s,
                "forced": bool(force)}
        mt = self.folder / f".{CACHE_META}.tmp"
        mt.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(mt, self.folder / CACHE_META)
        return {"status": "UPDATED", **meta, "previous_synced_at": prev.get("synced_at")}


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="Personal API Hub (읽기 전용)")
    ap.add_argument("--registry", default=str(Path(__file__).with_name("tools.json")))
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("status")
    rp = sub.add_parser("report", help="도구별 연결 상태·마지막 성공·오류·출처·한도 표")
    rp.add_argument("--format", choices=["markdown", "json"], default="markdown")
    pr = sub.add_parser("probe", help="활성·키 준비된 도구 최소 1회 호출")
    pr.add_argument("--only", nargs="*")
    c = sub.add_parser("call")
    c.add_argument("tool_id")
    c.add_argument("params", nargs="*", help="key=value")
    c.add_argument("--no-cache", action="store_true")
    j = sub.add_parser("jobs", help="채용수집 DB 시트 조회(CSV 또는 Sheets values JSON 폴더)")
    j.add_argument("folder")
    j.add_argument("--format", choices=["csv", "values"], default="csv", dest="src")
    j.add_argument("--keyword", default="")
    j.add_argument("--status", default="진행중")
    j.add_argument("--limit", type=int, default=20)
    j.add_argument("--collector-status", action="store_true", help="수집_설정상태만 조회")
    ci = sub.add_parser("cache-import", help="Sheets 커넥터 values.get 응답 JSON 2개로 채용 DB 로컬 캐시 교체(수집 완료 후만)")
    ci.add_argument("--status", required=True, help="수집_설정상태 values.get 응답 JSON 파일")
    ci.add_argument("--jobs", required=True, help="수집_채용공고 values.get 응답 JSON 파일")
    ci.add_argument("--dir", default=os.environ.get("HUB_VALUES_DIR", str(DEFAULT_VALUES_DIR)))
    ci.add_argument("--via", default="sheets-connector", help="갱신 주체 기록(예: claude-code, gpt)")
    ci.add_argument("--force", action="store_true", help="완료·신선도·행 수 검사를 건너뜀(열 계약 검사는 유지)")
    cs = sub.add_parser("cache-status", help="채용 DB 로컬 캐시의 마지막 동기화·건수·신선도")
    cs.add_argument("--dir", default=os.environ.get("HUB_VALUES_DIR", str(DEFAULT_VALUES_DIR)))
    ls = sub.add_parser("livesync", help="Live Sync 통합 데이터 연동(읽기 전용 어댑터 집계, livesync.py)")
    ls.add_argument("--state-dir", default=None, help="상태·출력 폴더(기본 HUB_LIVESYNC_DIR 또는 %%LOCALAPPDATA%%\\PersonalApiHub\\livesync)")
    ls.add_argument("--pickle-dir", default=None, help="피클 관제 Drive 폴더(로컬 마운트/미러 경로)")
    ls.add_argument("--values-dir", default=None, help="채용 DB 캐시 폴더(기본값은 cache-status와 동일)")
    ls.add_argument("--ai-usage-cache", default=None, help="AI Usage Monitor 캐시 JSON 경로")
    ls.add_argument("--hub-db", default=None, help="hub.sqlite3 경로")
    ls.add_argument("--fileindex-db", default=None, help="Personal File Index 운영 DB 경로")
    ls.add_argument("--owntracks-db", default=None, help="OwnTracks 수신기 로컬 DB 경로(요약 전용, 좌표 미조회)")
    ls.add_argument("--owntracks-summary-url", default=None,
                    help="OwnTracks HTTP 요약 엔드포인트 전체 URL(기본 환경 변수 HUB_OWNTRACKS_SUMMARY_URL). 지정 시 로컬 DB보다 우선")
    ls.add_argument("--owntracks-token-env", default="HOMEWAKE_TOKEN",
                    help="Bearer 토큰을 읽을 환경 변수 이름(기본 HOMEWAKE_TOKEN). 값 자체를 인자로 받지 않는다")
    ls.add_argument("--owntracks-synthetic", action="store_true",
                    help="합성/MOCK 응답 시험용으로 표시(connection=synthetic). 실서버 연결 시 쓰지 않는다")
    lsub = ls.add_subparsers(dest="livesync_cmd", required=True)
    lsub.add_parser("run", help="공급원을 조회해 원자적으로 갱신")
    lsub.add_parser("status", help="마지막 갱신 결과 요약만 표시(조회 없음)")
    a = ap.parse_args(argv)
    out = sys.stdout
    if a.cmd == "livesync":
        import livesync as _ls
        cfg: dict = {
            "pickle_dir": a.pickle_dir,
            "values_dir": a.values_dir or os.environ.get("HUB_VALUES_DIR", str(DEFAULT_VALUES_DIR)),
            "ai_usage_cache": a.ai_usage_cache,
            "hub_db": a.hub_db or a.state,
            "fileindex_db": a.fileindex_db,
            "owntracks_db": a.owntracks_db,
            "owntracks_summary_url": a.owntracks_summary_url,
            "owntracks_token_env": a.owntracks_token_env,
            "owntracks_synthetic": bool(a.owntracks_synthetic),
        }
        runner = _ls.LiveSyncRunner(
            _ls.build_default_adapters(cfg),
            Path(a.state_dir) if a.state_dir else _ls.default_state_dir(),
            hub_version=HUB_VERSION,
            collector_cache_status=CollectorCache(cfg["values_dir"]).freshness(),
        )
        res = runner.run() if a.livesync_cmd == "run" else runner.status()
        out.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res.get("status") in ("OK", "LOCKED") else 1
    if a.cmd == "cache-import":
        res = CollectorCache(a.dir).import_dump(a.status, a.jobs, via=a.via, force=a.force)
        out.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res["status"] in ("UPDATED", "UNCHANGED") else 1
    if a.cmd == "cache-status":
        res = CollectorCache(a.dir).freshness()
        out.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res["state"] == "FRESH" else 1
    if a.cmd == "jobs":
        reader = ValuesJsonReader(a.folder) if a.src == "values" else CsvExportReader(a.folder)
        ad = CollectorSheetAdapter(reader)
        if a.collector_status:
            res = ad.collector_status()
        else:
            res = ad.safe_query(status=a.status, keyword=a.keyword, limit=a.limit)
        out.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if a.collector_status or res["status"] in (SUCCESS, "EMPTY") else 1
    reg = Registry.from_json(a.registry)
    if a.cmd == "list":
        out.write(json.dumps(reg.list(), ensure_ascii=False, indent=2) + "\n")
        return 0
    if a.cmd == "call":
        bad = [p for p in a.params if "=" not in p or not p.split("=", 1)[0].strip()]
        if bad:   # Copilot 12/7 지적: '=' 없는 인자에서 처리되지 않은 ValueError가 나던 문제
            sys.stderr.write(f"매개변수는 key=value 형식이어야 합니다: {', '.join(bad[:3])}\n")
            return 2
    hub = Hub(reg, State(a.state))
    if a.cmd == "status":
        out.write(json.dumps(hub.status(), ensure_ascii=False, indent=2) + "\n")
        return 0
    if a.cmd == "report":
        out.write(render_status(hub.status(), a.format) + "\n")
        return 0
    if a.cmd == "probe":
        res = hub.probe(a.only)
        out.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if all(r["status"] in (SUCCESS, SKIPPED_DISABLED, SKIPPED_NO_KEY) for r in res) else 1
    params = dict(p.split("=", 1) for p in a.params)
    env = hub.call(a.tool_id, params, use_cache=not a.no_cache)
    out.write(json.dumps(env, ensure_ascii=False, indent=2) + "\n")
    return 0 if env["ok"] else 1


if __name__ == "__main__":
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
