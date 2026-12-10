# -*- coding: utf-8 -*-
"""Personal API Hub — Live Sync 통합 데이터 연동 (읽기 전용, 표준 라이브러리 전용).

설계 원칙 (2026-12-10 확장):
- 기존 Hub 캐시·인증·도구 등록은 그대로 재사용하고, 이 모듈은 파일/로컬 읽기 어댑터만 추가한다.
- 공급원을 셋으로 구분한다.
  * live          — 지금 조회한 실측값 (fetched_at = 측정 시각)
  * periodic_snapshot — 주기적 스냅숏 파일 (데이터 시각과 조회 시각을 분리 표기, 실시간으로 표시 금지)
  * synthetic     — 시험용 모의 공급원 (실연동으로 표시하지 않음)
- 변경 감지: 공급원별 데이터 해시가 같으면 이전 조회 시각을 유지(증분 갱신).
- 마지막 정상 데이터 보존: 조회/검증 실패 시 직전 정상 블록을 오류 정보와 함께 유지한다.
- 원자적 갱신: 임시 파일에 쓴 뒤 os.replace 한다.
- 중복 실행 방지: 프로세스 잠금(Windows msvcrt / POSIX fcntl, 비차단).
- 신규 서버·포트·인증·외부 공개·쓰기 API를 만들지 않는다. 모든 공급원은 읽기 전용이다.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

KST = timezone(timedelta(hours=9))
LIVESYNC_SCHEMA_VERSION = "api-hub-live.v2"
LIVESYNC_MODULE_VERSION = "0.1.0"

CONNECTION_REAL = "real"
CONNECTION_SYNTHETIC = "synthetic"
CONNECTION_UNCONNECTED = "unconnected"

KIND_LIVE = "live"
KIND_PERIODIC = "periodic_snapshot"


def now_kst() -> datetime:
    return datetime.now(KST)


def iso(dt: datetime) -> str:
    return dt.astimezone(KST).isoformat(timespec="seconds")


def parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=KST)
    return dt.astimezone(KST)


def canonical_hash(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def atomic_write_json(path: Path, payload: Any) -> None:
    """같은 디렉터리의 임시 파일에 쓰고 os.replace로 원자적으로 교체한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class RunLock:
    """중복 실행 방지 잠금. 잠겼으면 False, 아니면 보유한 채로 진입한다."""

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self._fh = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.lock_path, "a+b")
        try:
            if os.name == "nt":  # Windows
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # POSIX
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                self._fh.close()
            finally:
                self._fh = None
            return False
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


class SourceFetchError(RuntimeError):
    """[성능병목 수정 2026-12-10] retryable=False면 재시도 대기 없이 즉시 실패로 확정.

    파일 없음·비활성 도구·환경 불일치 같은 결정적 오류는 짧은 재시도로 회복되지 않는데도
    기존 코드는 백오프(1s+3s) 대기를 매 실행 반복했다(실측: 실패 공급원 4개에서 16초 대기).
    다음 예약 실행이 자연스러운 재시도 시점이므로 결정적 오류는 즉시 반환한다.
    """

    def __init__(self, message: str = "", *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


class SourceResult:
    """공급원 1회의 조회 결과. data_updated_at이 None이면 조회 시각을 데이터 시각으로 본다."""

    def __init__(self, data: Any, *, data_updated_at: str | None = None,
                 connection: str = CONNECTION_REAL):
        self.data = data
        self.data_updated_at = data_updated_at
        self.connection = connection


# ---------------------------------------------------------------- 피클 스냅숏 어댑터

PICKLE_V1_REQUIRED = ["title", "snapshot", "snapshot_iso", "note", "filters", "hero",
                      "services", "collection_sources", "alerts", "ais", "projects",
                      "github", "schedule", "tasks", "sources"]
PICKLE_V2_REQUIRED = ["schema_version", "title", "snapshot", "snapshot_iso", "generated_at",
                      "note", "hero", "services", "collection_sources", "alerts", "ais",
                      "projects", "github", "schedule", "tasks", "sources", "_meta"]
PICKLE_ARRAY_SECTIONS = ["hero", "services", "collection_sources", "alerts", "ais",
                         "projects", "schedule", "tasks"]

# 관제 스냅샏 파일명 표기 variant: 구 표기 "스냅샏"(U+C0CF)과 실제 Drive 파일명 "스냅샷"(U+C0F7)이 다르다.
# 2026-12-10 독립 검증에서 실제 파일은 전부 U+C0F7 표기인데 기존 코드는 U+C0CF만 찾아
# tier1 식별이 빗나가 폴백 스캔으로 넘어가고, 스키마 파일도 찾지 못해 전체 검증이 건너뛰어졌다.
# 두 표기를 모두 받아 기존 합성 테스트 이름과 실제 운영 파일명을 함께 지원한다.
_PICKLE_NAME_VARIANTS = ["\uc2a4\ub0c5\uc0cf", "\uc2a4\ub0c5\uc0f7"]


def _pickle_is_snapshot_name(name: str) -> bool:
    return any(variant in name for variant in _PICKLE_NAME_VARIANTS)


def pickle_detect_schema(doc: dict) -> str:
    """schema_version가 있으면 v2, 없으면 v1로 판정한다 (v1 호환 유지)."""
    if str(doc.get("schema_version", "")).startswith("2"):
        return "v2"
    if doc.get("generated_at"):
        return "v2"
    return "v1"


def pickle_validate_light(doc: Any, schema_version: str) -> list[str]:
    """표준 라이브러리만으로 하는 경량 검증(필수 키·섹션 타입).

    전체 Draft 2020-12 검증은 jsonschema가 설치돼 있을 때만 validate_snapshot_full이 수행한다.
    """
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["스냅숏 루트는 객체여야 합니다"]
    required = PICKLE_V2_REQUIRED if schema_version == "v2" else PICKLE_V1_REQUIRED
    for key in required:
        if key not in doc:
            errors.append(f"필수 키 누락: {key}")
    for key in PICKLE_ARRAY_SECTIONS:
        if key in doc and not isinstance(doc[key], list):
            errors.append(f"섹션 타입이 배열이 아님: {key}")
    if "github" in doc and not isinstance(doc["github"], dict):
        errors.append("github는 객체여야 합니다")
    if "sources" in doc and not isinstance(doc["sources"], dict):
        errors.append("sources는 객체여야 합니다")
    return errors


def pickle_validate_full(doc: Any, schema: dict) -> list[str] | None:
    """jsonschema가 있으면 전체 검증, 없으면 None(미수행)을 돌려준다."""
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return None
    validator = Draft202012Validator(schema)
    return [f"{list(err.path)}: {err.message}" for err in validator.iter_errors(doc)]


def pickle_snapshot_timestamp(doc: dict) -> datetime | None:
    for key in ("generated_at", "snapshot_iso"):
        dt = parse_iso(doc.get(key))
        if dt:
            return dt
    meta = doc.get("_meta") or {}
    return parse_iso(meta.get("generated_at"))


def pickle_summarize(doc: dict, schema_version: str) -> dict:
    """대시보드·Jarvis가 공통으로 읽을 요약 블록 (원문 본문은 포함하지 않음)."""
    services = []
    for svc in doc.get("services") or []:
        if isinstance(svc, dict):
            services.append({"n": svc.get("n", ""), "k": svc.get("k", ""),
                             "b": svc.get("b", "unknown"), "src": svc.get("src", "")})
    counts = {}
    for key in PICKLE_ARRAY_SECTIONS:
        value = doc.get(key)
        counts[key] = len(value) if isinstance(value, list) else 0
    gh = doc.get("github") or {}
    counts["repos"] = len(gh.get("repos") or [])
    counts["prs"] = len(gh.get("prs") or [])
    counts["pending"] = len(gh.get("pending") or [])
    meta = doc.get("_meta") or {}
    producer = meta.get("producer") or meta.get("generator") or ""
    return {
        "schema_detected": schema_version,
        "producer": producer,
        "is_live": False,
        "live_note": "피클 예약 스냅숏 — 실시간 서버 측정이 아니다",
        "counts": counts,
        "badge_counts": meta.get("badge_counts") or {},
        "services": services,
    }


class PickleDriveDirAdapter:
    """Drive 폴더(로컬 마운트/미러)에서 최신 관제 JSON을 자동 식별해 검증·요약한다.

    kind=periodic_snapshot. 파일이 없거나 손상됐으면 SourceFetchError를 던져
    실행기가 마지막 정상 블록을 유지하게 한다.
    """

    name = "pickle_snapshot"
    kind = KIND_PERIODIC
    connection = CONNECTION_REAL
    ttl_sec = 6 * 3600  # 예약 스냅숏 신선도 기준(표시용). 피클 갱신 주기와 무관하게 6시간 초과면 stale 표기

    V1_SCHEMA_NAME = "관제_대시보드_스냅샷_2026-12-10.schema.json"
    V2_SCHEMA_NAME = "관제_대시보드_스냅샷_latest.schema.json"

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def _candidates(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        out = []
        for p in self.folder.glob("*.json"):
            if p.name.endswith(".schema.json"):
                continue
            out.append(p)
        return out

    def pick_latest(self) -> tuple[Path, dict, datetime | None]:
        """(파일, 문서, 데이터 시각) — _latest 우선이 아니라 데이터 시각이 가장 최신인 파일을 고른다.

        후보 1순위: 파일명에 '스냅샏'을 포함한 JSON (모듈 JSON과 구분).
        1순위가 없으면 services+snapshot 키를 가진 JSON으로 대체 식별한다.
        가장 최신 파일이 손상됐거나 스키마를 어기면 조용히 건너뛰지 않고 오류로 드러낸다
        (실행기가 마지막 정상 블록을 유지한다).
        """
        tier1 = [p for p in self._candidates() if _pickle_is_snapshot_name(p.name)]
        pool = tier1 if tier1 else self._candidates()
        best: tuple[datetime | None, Path, dict] | None = None
        errors: list[str] = []
        corrupt_mtime: datetime | None = None
        for path in pool:
            try:
                doc = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                errors.append(f"{path.name}: {type(exc).__name__}")
                mt = datetime.fromtimestamp(path.stat().st_mtime, KST)
                corrupt_mtime = mt if corrupt_mtime is None else max(corrupt_mtime, mt)
                continue
            if not isinstance(doc, dict):
                continue
            if not tier1 and not ("services" in doc and "snapshot" in doc):
                continue  # 관제 스냅숏이 아닌 다른 JSON(모듈 파일 등)은 후보에서 제외
            ts = pickle_snapshot_timestamp(doc)
            if best is None or (ts or datetime.min.replace(tzinfo=KST)) > (best[0] or datetime.min.replace(tzinfo=KST)):
                best = (ts, path, doc)
        if best is None:
            raise SourceFetchError(
                "관제 스냅숏 JSON을 찾지 못함 (폴더 없음/손상): " + str(self.folder)
                + ("" if not errors else f"; 손상 후보 {errors[:3]}"))
        ts, path, doc = best
        if corrupt_mtime is not None and (ts is None or corrupt_mtime > ts):
            raise SourceFetchError(
                f"최신 스냅숏 파일이 손상됨 ({errors[:2]}) — 마지막 정상본 유지")
        return path, doc, ts

    def _load_schema(self, schema_version: str) -> dict | None:
        suffix = "_latest.schema.json" if schema_version == "v2" else "_2026-12-10.schema.json"
        for variant in _PICKLE_NAME_VARIANTS:
            path = self.folder / f"관제_대시보드_{variant}{suffix}"
            if not path.is_file():
                continue
            try:
                return json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
        return None

    def fetch(self) -> SourceResult:
        path, doc, ts = self.pick_latest()
        detected = pickle_detect_schema(doc)
        errors = pickle_validate_light(doc, detected)
        schema = self._load_schema(detected)
        full_errors = pickle_validate_full(doc, schema) if schema else None
        validation = {"level": "full-jsonschema" if full_errors is not None else "light-required",
                      "errors": errors + (full_errors or [])}
        if validation["errors"]:
            raise SourceFetchError(
                f"스키마 검증 실패({path.name}, v{detected}): {validation['errors'][:3]}")
        summary = pickle_summarize(doc, detected)
        summary["source_file"] = path.name
        summary["validation"] = validation
        return SourceResult(summary, data_updated_at=iso(ts) if ts else None)


# ---------------------------------------------------------------- 로컬 실측 어댑터

class ActivityWatchLiveAdapter:
    """ActivityWatch 로컬 API 실측 조회 (기존 Hub 도구와 같은 읽기 전용 경로)."""

    name = "activitywatch"
    kind = KIND_LIVE
    connection = CONNECTION_REAL
    ttl_sec = 300

    def __init__(self, url: str = "http://127.0.0.1:5600/api/0/info", timeout: float = 3.0):
        self.url = url
        self.timeout = timeout

    def fetch(self) -> SourceResult:
        req = urllib.request.Request(self.url, headers={"User-Agent": "PersonalApiHub-LiveSync"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise SourceFetchError(f"ActivityWatch 조회 실패: {type(exc).__name__}") from exc
        return SourceResult({"version": data.get("version", ""),
                             "hostname_present": bool(data.get("hostname")),
                             "testing": bool(data.get("testing"))})


class AiUsageCacheAdapter:
    """AI Usage Monitor 캐시 파일(주기적 스냅숏). 운영 캐시는 읽기만 한다."""

    name = "ai_usage_monitor"
    kind = KIND_PERIODIC
    connection = CONNECTION_REAL
    ttl_sec = 1200  # 캐시 poll_interval_seconds(600)의 2배를 넘으면 stale

    def __init__(self, cache_path: str | Path):
        self.cache_path = Path(cache_path)

    def fetch(self) -> SourceResult:
        if not self.cache_path.is_file():
            raise SourceFetchError(f"사용량 캐시 파일 없음: {self.cache_path}", retryable=False)
        try:
            doc = json.loads(self.cache_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise SourceFetchError(f"사용량 캐시 읽기 실패: {type(exc).__name__}") from exc
        providers = []
        for p in doc.get("providers") or []:
            if isinstance(p, dict):
                providers.append({
                    "provider_key": p.get("provider_key", ""),
                    "status": p.get("status", "unknown"),
                    "last_ok_kst": p.get("last_ok_kst"),
                    "last_attempt_kst": p.get("last_attempt_kst"),
                })
        summary = {
            "generated_at_kst": doc.get("generated_at_kst"),
            "poll_interval_seconds": doc.get("poll_interval_seconds"),
            "providers_count": len(providers),
            "providers_ok": sum(1 for p in providers if p["status"] == "ok"),
            "providers": providers,
        }
        return SourceResult(summary, data_updated_at=doc.get("generated_at_kst"))


class HubCallsAdapter:
    """Hub 상태 DB(hub.sqlite3)의 도구별 마지막 호출 기록(읽기 전용)."""

    name = "hub_calls"
    kind = KIND_LIVE
    connection = CONNECTION_REAL
    ttl_sec = 3600

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def fetch(self) -> SourceResult:
        if not self.db_path.is_file():
            raise SourceFetchError(f"Hub 상태 DB 없음: {self.db_path}", retryable=False)
        uri = "file:" + self.db_path.resolve().as_posix() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            rows = con.execute(
                "SELECT tool_id, status, at FROM calls WHERE id IN "
                "(SELECT MAX(id) FROM calls GROUP BY tool_id) ORDER BY tool_id").fetchall()
        except sqlite3.Error as exc:
            raise SourceFetchError(f"Hub 호출 기록 조회 실패: {type(exc).__name__}") from exc
        finally:
            con.close()
        last = [{"tool_id": t, "status": s, "at": a} for t, s, a in rows]
        latest_at = max((r["at"] for r in last), default=None)
        return SourceResult({"last_by_tool": last}, data_updated_at=latest_at)


class CollectorCacheAdapter:
    """채용수집 DB 로컬 캐시 상태. 재적재(cache-import)는 별도 명령 — 여기선 상태만 읽는다."""

    name = "collector_cache"
    kind = KIND_PERIODIC
    connection = CONNECTION_REAL
    ttl_sec = 26 * 3600

    def __init__(self, values_dir: str | Path):
        self.values_dir = values_dir

    def fetch(self) -> SourceResult:
        from api_hub import CollectorCache
        fresh = CollectorCache(self.values_dir).freshness()
        return SourceResult({"cache": fresh}, data_updated_at=fresh.get("source_last_full_success"))


class HermesTaskAdapter:
    """Windows 예약 작업 PersonalAIOS-Hermes-WSL 상태(읽기 전용). Windows가 아니면 미확인으로 실패한다."""

    name = "hermes_wsl_task"
    kind = KIND_LIVE
    connection = CONNECTION_REAL
    ttl_sec = 3600

    TASK_NAME = "PersonalAIOS-Hermes-WSL"

    def fetch(self) -> SourceResult:
        if os.name != "nt":
            raise SourceFetchError("Windows 환경이 아니라 예약 작업을 조회할 수 없음", retryable=False)
        import subprocess
        script = (
            "$t = Get-ScheduledTask -TaskName '" + self.TASK_NAME + "' -ErrorAction Stop; "
            "$i = $t | Get-ScheduledTaskInfo; "
            "[pscustomobject]@{State=[string]$t.State; LastRun=$i.LastRunTime.ToString('o'); "
            "Result=$i.LastTaskResult; NextRun=if($i.NextRunTime){$i.NextRunTime.ToString('o')}else{$null}} "
            "| ConvertTo-Json -Compress"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r.returncode != 0 or not r.stdout.strip():
            raise SourceFetchError("예약 작업 조회 실패: " + self.TASK_NAME)
        info = json.loads(r.stdout)
        updated = info.get("LastRun") if info.get("LastRun") != "0001-01-01T00:00:00.0000000" else None
        return SourceResult({"task": self.TASK_NAME, "state": info.get("State"),
                             "last_run": updated, "last_result": info.get("Result"),
                             "next_run": info.get("NextRun")},
                            data_updated_at=updated)


class FileIndexDbAdapter:
    """Personal File Index 운영 DB 존재·건수 확인(읽기 전용). 기본 경로에 DB가 없으면 미연결로 명시한다."""

    name = "personal_file_index"
    kind = KIND_PERIODIC
    connection = CONNECTION_REAL
    ttl_sec = 86400

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def fetch(self) -> SourceResult:
        if not self.db_path.is_file():
            raise SourceFetchError(f"운영 DB 없음(기본 경로): {self.db_path}", retryable=False)
        uri = "file:" + self.db_path.resolve().as_posix() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            files = con.execute("SELECT count(*) FROM files").fetchone()[0]
            last = con.execute("SELECT max(finished) FROM scans").fetchone()[0]
        except sqlite3.Error as exc:
            raise SourceFetchError(f"File Index DB 조회 실패: {type(exc).__name__}") from exc
        finally:
            con.close()
        return SourceResult({"files": files, "last_scan_finished": last}, data_updated_at=last)


class OwnTracksSummaryAdapter:
    """OwnTracks 수신기 로컬 DB 요약 (좌표는 읽지 않는다).

    Unified Dashboard v2 `owntracks-summary` 어댑터 계약(owntracks-summary.v1)에 맞는
    요약만 공급한다. ingestionStatus는 마지막 수신 시각 경과로 LIVE/STALE/PENDING을 판정한다:
    DB가 없으면 호출자가 이 공급원을 넣지 않고, 행이 없으면 PENDING_INTEGRATION이다.
    """

    name = "owntracks_summary"
    kind = KIND_PERIODIC
    connection = CONNECTION_REAL
    ttl_sec = 1800

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def fetch(self) -> SourceResult:
        if not self.db_path.is_file():
            raise SourceFetchError(f"OwnTracks DB 없음: {self.db_path}", retryable=False)
        uri = "file:" + self.db_path.resolve().as_posix() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True)
        try:
            stored = con.execute("SELECT count(*) FROM raw_locations").fetchone()[0]
            last = con.execute("SELECT max(received_kst) FROM raw_locations").fetchone()[0]
            try:
                dups = con.execute(
                    "SELECT count(*) FROM ingest_events WHERE status='DUPLICATE'").fetchone()[0]
            except sqlite3.Error:
                dups = None
        except sqlite3.Error as exc:
            raise SourceFetchError(f"OwnTracks DB 조회 실패: {type(exc).__name__}") from exc
        finally:
            con.close()
        last_dt = parse_iso(last)
        now = now_kst()
        if stored == 0 or last_dt is None:
            ingestion = "PENDING_INTEGRATION"
        elif (now - last_dt).total_seconds() <= self.ttl_sec:
            ingestion = "LIVE"
        else:
            ingestion = "STALE"
        summary = {
            "schemaVersion": "owntracks-summary.v1",
            "ingestionStatus": ingestion,
            "lastReceivedAt": last,
            "summary": {"stored_points": stored, "duplicate_retries": dups,
                        "note": "좌표·구역 정보는 포함하지 않는다"},
        }
        return SourceResult(summary, data_updated_at=last)


# 좌표로 볼 수 있는 키 이름(서버가 잘못 보내도 요약 출력으로 넘기지 않는다)
_OWNTRACKS_COORD_KEYS = {
    "lat", "latitude", "latitude_deg", "lon", "lng", "longitude", "longitude_deg",
    "coords", "coordinate", "coordinates", "gps", "geo", "location_lat", "location_lon",
}
_OWNTRACKS_VALID_INGESTION = {"LIVE", "STALE", "DISCONNECTED", "PENDING_INTEGRATION"}


def _owntracks_coord_stripped_count(payload: dict, summary: dict) -> int:
    """응답 어디에 있든 좌표성 키의 개수만 센다(값은 읽지 않고 어떤 출력에도 넣지 않는다)."""
    stripped = 0
    for source in (payload, summary):
        for key in source:
            low = str(key).lower()
            if low in _OWNTRACKS_COORD_KEYS or low.endswith(("_lat", "_lon", "_latitude", "_longitude")):
                stripped += 1
    return stripped


class OwnTracksHttpSummaryAdapter:
    """OwnTracks 좌표 없는 요약을 인증 HTTP로 조회하는 어댑터 (계약 owntracks-summary.v1).

    배경: 실제 수신 DB는 수신 기기 전용 폴더에 있어 PC의 Live Sync가 로컬 파일로는
    읽을 수 없다. DB 원본을 공유 폴더로 복사하는 방식은 좌표를 노출하므로 쓰지 않는다.
    대신 수신 서버가 Bearer 인증으로 좌표 없는 요약만 돌려주는 경로를 조회한다.

    계약 (상세는 OWNTRACKS_SUMMARY_HTTP.md):
      GET <url>  예: http://<수신 서버 사설망 주소>:<포트>/api/owntracks-summary
      Authorization: Bearer <키>   (키는 환경 변수에서만 읽고, 출력·로그에 넣지 않는다)
      200 응답: {"schemaVersion": "owntracks-summary.v1",
                 "ingestionStatus": "LIVE|STALE|DISCONNECTED|PENDING_INTEGRATION",
                 "lastReceivedAt": "<ISO8601 또는 null>",
                 "summary": {"stored_points": <int|null>, "duplicate_retries": <int|null>}}
    서버에 이 경로가 없으면 404가 오며, 그 경우 "엔드포인트 없음"으로
    구분해 보고한다(연결 실패·인증 실패와 섞지 않는다). 합성 응답으로 시험할 때는
    synthetic=True를 줘서 connection=syntheticMOCK으로 표시한다.
    """

    name = "owntracks_summary"
    kind = KIND_PERIODIC
    ttl_sec = 1800

    def __init__(self, url: str, *, token_env: str = "HOMEWAKE_TOKEN", timeout: float = 5.0,
                 synthetic: bool = False, opener: Callable | None = None):
        self.url = url or ""
        self.token_env = token_env or "HOMEWAKE_TOKEN"
        self.timeout = timeout
        self.synthetic = bool(synthetic)
        self.connection = CONNECTION_SYNTHETIC if self.synthetic else CONNECTION_REAL
        self._opener = opener or urllib.request.urlopen

    def fetch(self) -> SourceResult:
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SourceFetchError("OwnTracks HTTP URL이 올바르지 않음(http/https 전체 URL 필요)", retryable=False)
        if parsed.username or parsed.password:
            raise SourceFetchError("OwnTracks HTTP URL에 인증정보를 embed하지 말 것 — 토큰은 환경 변수로", retryable=False)
        token = os.environ.get(self.token_env, "").strip()
        if token[:7].lower() == "bearer ":
            token = token[7:].strip()
        if not token:
            raise SourceFetchError(
                f"OwnTracks HTTP 토큰 미설정(환경 변수 {self.token_env}) — 무인증 조회 안 함", retryable=False)
        req = urllib.request.Request(self.url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "PersonalApiHub-LiveSync",
        })
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            if code in (401, 403):
                raise SourceFetchError(
                    f"OwnTracks HTTP 인증 실패({code}) — 토큰·Host 허용을 확인하세요", retryable=False) from exc
            if code == 404:
                raise SourceFetchError(
                    "OwnTracks HTTP 엔드포인트 없음(404) — 서버 요약 경로가 아직 없거나 URL이 다릅니다", retryable=False) from exc
            if code >= 500:
                raise SourceFetchError(f"OwnTracks HTTP 서버 오류({code})", retryable=True) from exc
            raise SourceFetchError(f"OwnTracks HTTP 오류({code})", retryable=False) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # 서버 중단·연결 실패는 다음 예약 실행이 재시도 시점이므로 재시도 가능으로 둔다
            raise SourceFetchError(f"OwnTracks HTTP 조회 실패: {type(exc).__name__}") from exc
        try:
            payload = json.loads(raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray)) else str(raw))
        except ValueError as exc:
            raise SourceFetchError("OwnTracks HTTP 응답이 JSON이 아님", retryable=False) from exc
        if not isinstance(payload, dict):
            raise SourceFetchError("OwnTracks HTTP 응답 루트는 객체여야 합니다", retryable=False)
        schema_version = payload.get("schemaVersion")
        if schema_version != "owntracks-summary.v1":
            raise SourceFetchError(
                f"OwnTracks HTTP 스키마 버전 불일치: {str(schema_version)[:40]!r}", retryable=False)
        server_ingestion = payload.get("ingestionStatus")
        if server_ingestion not in _OWNTRACKS_VALID_INGESTION:
            raise SourceFetchError(
                f"OwnTracks HTTP ingestionStatus가 계약 값 아님: {str(server_ingestion)[:40]!r}", retryable=False)
        server_summary = payload.get("summary")
        if not isinstance(server_summary, dict):
            raise SourceFetchError("OwnTracks HTTP summary 객체가 없습니다", retryable=False)

        def _count(key: str) -> int | None:
            value = server_summary.get(key)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise SourceFetchError(f"OwnTracks HTTP summary.{key}가 음이 아닌 정수 또는 null이 아님", retryable=False)
            return value

        stored = _count("stored_points")
        dups = _count("duplicate_retries")
        stripped = _owntracks_coord_stripped_count(payload, server_summary)

        last = payload.get("lastReceivedAt")
        last_dt = parse_iso(last) if isinstance(last, str) else None
        now = now_kst()
        reclassified_from = None
        if stored == 0 or last_dt is None:
            ingestion = "PENDING_INTEGRATION"
            last = None
        else:
            if (last_dt - now).total_seconds() > 300:
                raise SourceFetchError("OwnTracks HTTP lastReceivedAt가 미래 시각입니다", retryable=False)
            if server_ingestion == "DISCONNECTED":
                ingestion = "DISCONNECTED"
            else:
                ingestion = "LIVE" if (now - last_dt).total_seconds() <= self.ttl_sec else "STALE"
                if ingestion != server_ingestion:
                    reclassified_from = server_ingestion
        summary_out: dict[str, Any] = {
            "stored_points": stored,
            "duplicate_retries": dups,
            "note": "좌표·구역 정보는 포함하지 않는다",
        }
        if stripped:
            summary_out["coordinate_fields_stripped"] = stripped
        if reclassified_from:
            summary_out["client_reclassified_from"] = reclassified_from
        data: dict[str, Any] = {
            "schemaVersion": "owntracks-summary.v1",
            "ingestionStatus": ingestion,
            "lastReceivedAt": last,
            "summary": summary_out,
        }
        if self.synthetic:
            data["isSynthetic"] = True
            summary_out["isSynthetic"] = True
        return SourceResult(data, data_updated_at=last, connection=self.connection)


class DisabledToolAdapter:
    """Hub에 등록만 되고 비활성(SKIPPED_DISABLED)인 도구는 미연결로 명시한다.

    예: local.homewake.status — P11 상태는 이 경로로는 실측할 수 없다.
    """

    name = "homewake"
    kind = KIND_LIVE
    connection = CONNECTION_UNCONNECTED
    ttl_sec = 3600

    def __init__(self, reason: str, *, name: str | None = None, kind: str | None = None, ttl_sec: int | None = None):
        self.reason = reason
        if name:
            self.name = name
        if kind:
            self.kind = kind
        if ttl_sec is not None:
            self.ttl_sec = ttl_sec

    def fetch(self) -> SourceResult:
        raise SourceFetchError(self.reason, retryable=False)


# ---------------------------------------------------------------- 실행기

def default_state_dir() -> Path:
    env = os.environ.get("HUB_LIVESYNC_DIR")
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "PersonalApiHub" / "livesync"


def default_pickle_dir() -> Path | None:
    env = os.environ.get("HUB_PICKLE_DIR")
    return Path(env) if env else None


def build_default_adapters(cfg: dict[str, Any]) -> list:
    adapters: list = []
    pickle_dir = cfg.get("pickle_dir") or default_pickle_dir()
    if pickle_dir:
        adapters.append(PickleDriveDirAdapter(pickle_dir))
    else:
        adapters.append(DisabledToolAdapter(
            "HUB_PICKLE_DIR 미설정 — Drive 스냅샏 폴더 경로를 지정해야 자동 식별 가능",
            name="pickle_snapshot", kind=KIND_PERIODIC, ttl_sec=PickleDriveDirAdapter.ttl_sec))
    if cfg.get("activitywatch", True):
        adapters.append(ActivityWatchLiveAdapter())
    if cfg.get("ai_usage_cache"):
        adapters.append(AiUsageCacheAdapter(cfg["ai_usage_cache"]))
    if cfg.get("hub_db"):
        adapters.append(HubCallsAdapter(cfg["hub_db"]))
    if cfg.get("values_dir"):
        adapters.append(CollectorCacheAdapter(cfg["values_dir"]))
    if cfg.get("hermes_task", True) and os.name == "nt":
        adapters.append(HermesTaskAdapter())
    if cfg.get("fileindex_db"):
        adapters.append(FileIndexDbAdapter(cfg["fileindex_db"]))
    owntracks_url = cfg.get("owntracks_summary_url") or os.environ.get("HUB_OWNTRACKS_SUMMARY_URL")
    if owntracks_url:
        # HTTP 요약 경로가 있으면 우선한다(P11 DB는 PC에서 읽을 수 없음). 로컬 DB 경로는 폴백으로 유지.
        adapters.append(OwnTracksHttpSummaryAdapter(
            owntracks_url,
            token_env=cfg.get("owntracks_token_env") or "HOMEWAKE_TOKEN",
            synthetic=bool(cfg.get("owntracks_synthetic"))))
    elif cfg.get("owntracks_db"):
        adapters.append(OwnTracksSummaryAdapter(cfg["owntracks_db"]))
    adapters.append(DisabledToolAdapter(
        "Hub 도구 local.homewake.status가 비활성(SKIPPED_DISABLED) — P11 실측 불가, 별도 승인 필요"))
    return adapters


class LiveSyncRunner:
    def __init__(self, adapters: list, state_dir: str | Path, *,
                 retries: int = 2, backoff_sec: tuple[float, ...] = (1.0, 3.0),
                 sleeper: Callable[[float], None] = time.sleep,
                 hub_version: str = "", collector_cache_status: dict | None = None):
        self.adapters = adapters
        self.state_dir = Path(state_dir)
        self.retries = retries
        self.backoff_sec = backoff_sec
        self.sleeper = sleeper
        self.hub_version = hub_version
        self.collector_cache_status = collector_cache_status or {}

    # -- 상태 파일 -------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self.state_dir / "livesync_state.json"

    @property
    def output_path(self) -> Path:
        return self.state_dir / "livesync_latest.json"

    @property
    def lock_path(self) -> Path:
        return self.state_dir / "livesync.lock"

    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    # -- 공급원 1회 수집(+재시도) ---------------------------------
    def _fetch_with_retry(self, adapter) -> SourceResult:
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                return adapter.fetch()
            except SourceFetchError as exc:
                last_exc = exc
                if not exc.retryable:
                    raise
                if attempt < self.retries:
                    delay = self.backoff_sec[min(attempt, len(self.backoff_sec) - 1)] if self.backoff_sec else 0
                    if delay:
                        self.sleeper(delay)
            except Exception as exc:  # 어댑터 결함도 전체 실행을 막지 않는다
                raise SourceFetchError(f"{type(exc).__name__}: {exc}") from exc
        assert last_exc is not None
        raise last_exc

    def _run_one(self, adapter, prev_state: dict, now: datetime) -> dict:
        name = getattr(adapter, "name", "unknown")
        kind = getattr(adapter, "kind", KIND_LIVE)
        ttl = int(getattr(adapter, "ttl_sec", 3600))
        prev = prev_state.get(name) or {}
        try:
            result = self._fetch_with_retry(adapter)
        except SourceFetchError as exc:
            if prev.get("last_good"):
                block = dict(prev["last_good"])
                block["status"] = "error_kept_last_good"
                block["error"] = str(exc)[:300]
                block["fetched_at"] = iso(now)
                block["stale"] = self._is_stale(block, now)
                return block
            return {
                "name": name, "kind": kind, "connection": getattr(adapter, "connection", CONNECTION_UNCONNECTED),
                "status": "error", "error": str(exc)[:300],
                "fetched_at": iso(now), "data_updated_at": None, "expires_at": None,
                "stale": True, "unchanged": False, "data": None,
            }
        digest = canonical_hash(result.data)
        if prev.get("hash") == digest and prev.get("last_good"):
            block = dict(prev["last_good"])
            block["status"] = "ok"
            block["unchanged"] = True
            block["stale"] = self._is_stale(block, now)
            return block
        parsed_dt = parse_iso(result.data_updated_at)
        if kind == KIND_LIVE:
            # 실시간 조회는 측정 시각이 곧 데이터 시각이다
            data_dt = parsed_dt or now
            updated_out, expires_out = iso(data_dt), iso(data_dt + timedelta(seconds=ttl))
            stale = (now - data_dt).total_seconds() > ttl
        else:
            # 주기적 스냅숏은 데이터 시각이 없으면 신선 여부를 알 수 없으므로 stale로 둔다
            data_dt = parsed_dt
            updated_out = iso(data_dt) if data_dt else None
            expires_out = iso(data_dt + timedelta(seconds=ttl)) if data_dt else None
            stale = True if data_dt is None else (now - data_dt).total_seconds() > ttl
        block = {
            "name": name, "kind": kind, "connection": result.connection,
            "status": "ok", "error": None,
            "fetched_at": iso(now), "data_updated_at": updated_out,
            "expires_at": expires_out,
            "stale": stale,
            "unchanged": False, "data": result.data,
            "_hash": digest,
        }
        return block

    @staticmethod
    def _is_stale(block: dict, now: datetime) -> bool:
        expires = parse_iso(block.get("expires_at"))
        if expires is not None:
            return now > expires
        return parse_iso(block.get("data_updated_at")) is None

    # -- 전체 실행 -------------------------------------------------
    def run(self, now: datetime | None = None) -> dict:
        now = now or now_kst()
        lock = RunLock(self.lock_path)
        if not lock.acquire():
            return {"status": "LOCKED", "error": "다른 Live Sync 실행이 진행 중입니다(중복 실행 방지).",
                    "output": str(self.output_path)}
        try:
            prev_state = self._load_state()
            sources: dict[str, dict] = {}
            new_state: dict[str, Any] = {}
            for adapter in self.adapters:
                block = self._run_one(adapter, prev_state, now)
                digest = block.pop("_hash", None)
                sources[block["name"]] = block
                if block.get("status") == "ok" and block.get("data") is not None:
                    new_state[block["name"]] = {"hash": digest or canonical_hash(block.get("data")),
                                                "last_good": {k: v for k, v in block.items()}}
                elif prev_state.get(block["name"]):
                    new_state[block["name"]] = prev_state[block["name"]]  # 마지막 정상 상태 보존
            payload = self._build_payload(sources, now)
            atomic_write_json(self.output_path, payload)
            atomic_write_json(self.state_path, new_state)
            return {"status": "OK", "output": str(self.output_path),
                    "sources": {n: b["status"] for n, b in sources.items()},
                    "probed_at": payload["probedAt"]}
        finally:
            lock.release()

    def _build_payload(self, sources: dict[str, dict], now: datetime) -> dict:
        pickle_block = sources.get("pickle_snapshot") or {}
        usage_block = sources.get("ai_usage_monitor") or {}
        usage_data = usage_block.get("data") or {}
        # Jarvis snapshot_loader는 llm_calls_today 등 숫자 필드가 없으면 0으로 기본 처리한다.
        # 없는 값을 지어내지 않으므로 모르는 수치는 키 자체를 넣지 않는다.
        jarvis_usage: dict[str, Any] = {"period": "monthly", "source_ref": "ai_usage_monitor_cache"}
        if usage_data:
            jarvis_usage["providers_ok"] = usage_data.get("providers_ok")
            jarvis_usage["providers_count"] = usage_data.get("providers_count")
        cache_status = dict(self.collector_cache_status)
        cache_status.setdefault("state", (sources.get("collector_cache", {}).get("data") or {}).get("cache", {}).get("state", "UNKNOWN"))
        return {
            "schemaVersion": LIVESYNC_SCHEMA_VERSION,
            "moduleVersion": LIVESYNC_MODULE_VERSION,
            "probedAt": iso(now),
            "serverInfo": {"name": "personal-api-hub", "version": self.hub_version or "unknown",
                           "modules": ["livesync"]},
            "cacheStatus": cache_status,
            "sources": sources,
            "pickle_snapshot": {
                "connection": pickle_block.get("connection", CONNECTION_UNCONNECTED),
                "status": pickle_block.get("status", "error"),
                "fetched_at": pickle_block.get("fetched_at"),
                "data_updated_at": pickle_block.get("data_updated_at"),
                "stale": pickle_block.get("stale", True),
                "summary": pickle_block.get("data"),
                "note": "주기적 스냅숏 — 실시간 서버 측정이 아니다 (Unified Dashboard v2 pickle-snapshot 어댑터와 별도 병행 표시)",
            },
            "jarvis_input": {"usage_monitor": jarvis_usage},
        }

    def status(self) -> dict:
        try:
            doc = json.loads(self.output_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "NO_OUTPUT", "hint": "livesync run을 먼저 실행하세요", "output": str(self.output_path)}
        return {"status": "OK", "output": str(self.output_path),
                "probedAt": doc.get("probedAt"), "schemaVersion": doc.get("schemaVersion"),
                "sources": {n: {"status": b.get("status"), "connection": b.get("connection"),
                                "kind": b.get("kind"), "data_updated_at": b.get("data_updated_at"),
                                "stale": b.get("stale")}
                            for n, b in (doc.get("sources") or {}).items()}}


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Personal API Hub Live Sync (읽기 전용)")
    ap.add_argument("--state-dir", default=None, help="상태·출력 폴더(기본 HUB_LIVESYNC_DIR 또는 %%LOCALAPPDATA%%\\PersonalApiHub\\livesync)")
    ap.add_argument("--pickle-dir", default=None, help="피클 관제 Drive 폴더(로컬 마운트/미러 경로)")
    ap.add_argument("--values-dir", default=None, help="채용 DB 캐시 폴더(cache-status와 동일 기본값)")
    ap.add_argument("--ai-usage-cache", default=None, help="AI Usage Monitor 캐시 JSON 경로")
    ap.add_argument("--hub-db", default=None, help="hub.sqlite3 경로")
    ap.add_argument("--fileindex-db", default=None, help="Personal File Index 운영 DB 경로")
    ap.add_argument("--owntracks-db", default=None, help="OwnTracks 수신기 로컬 DB 경로(요약 전용, 좌표 미조회)")
    ap.add_argument("--owntracks-summary-url", default=None,
                    help="OwnTracks HTTP 요약 엔드포인트 전체 URL(기본 환경 변수 HUB_OWNTRACKS_SUMMARY_URL). 지정 시 로컬 DB보다 우선")
    ap.add_argument("--owntracks-token-env", default="HOMEWAKE_TOKEN",
                    help="Bearer 토큰을 읽을 환경 변수 이름(기본 HOMEWAKE_TOKEN). 값 자체를 인자로 받지 않는다")
    ap.add_argument("--owntracks-synthetic", action="store_true",
                    help="합성/MOCK 응답 시험용으로 표시(connection=synthetic). 실서버 연결 시 쓰지 않는다")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="공급원을 조회해 원자적으로 갱신")
    sub.add_parser("status", help="마지막 갱신 결과 요약만 표시(조회 없음)")
    a = ap.parse_args(argv)
    state_dir = Path(a.state_dir) if a.state_dir else default_state_dir()
    cfg: dict[str, Any] = {}
    if a.pickle_dir:
        cfg["pickle_dir"] = a.pickle_dir
    if a.values_dir:
        cfg["values_dir"] = a.values_dir
    if a.ai_usage_cache:
        cfg["ai_usage_cache"] = a.ai_usage_cache
    if a.hub_db:
        cfg["hub_db"] = a.hub_db
    if a.fileindex_db:
        cfg["fileindex_db"] = a.fileindex_db
    if a.owntracks_db:
        cfg["owntracks_db"] = a.owntracks_db
    if a.owntracks_summary_url:
        cfg["owntracks_summary_url"] = a.owntracks_summary_url
    cfg["owntracks_token_env"] = a.owntracks_token_env
    if a.owntracks_synthetic:
        cfg["owntracks_synthetic"] = True
    adapters = build_default_adapters(cfg)
    runner = LiveSyncRunner(adapters, state_dir)
    res = runner.run() if a.cmd == "run" else runner.status()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") in ("OK", "LOCKED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
