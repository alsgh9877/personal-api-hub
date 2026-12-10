"""모의 API로만 검증한다(외부 호출·실제 키 없음)."""
import csv
import io
from contextlib import redirect_stdout, redirect_stderr
import json
import sys
import tempfile
import threading
import unittest
import urllib.error as urllib_error
import urllib.request as urllib_request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import api_hub as hub  # noqa: E402

FAKE_KEY = "FAKE-test-key-1234567890"


class MockTransport:
    def __init__(self, script):
        self.script = list(script)  # 각 항목: RawResponse 또는 예외
        self.calls = []

    def get(self, url, headers, timeout):
        self.calls.append((url, dict(headers), timeout))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def ok(data, headers=None):
    return hub.RawResponse(200, json.dumps(data, ensure_ascii=False).encode(), headers or {})


def tool(**kw):
    base = dict(tool_id="mock.api", name="모의", source_name="모의 출처", base_url="https://api.example.test/v1/items",
                auth_env="MOCK_KEY", auth_param="serviceKey", daily_limit=10, cache_ttl=60, max_retries=2)
    base.update(kw)
    return hub.Tool(**base)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def make(script, t=None, env=None, day="2026-12-06"):
    tr = MockTransport(script)
    clock = Clock()
    sleeps = []
    h = hub.Hub(hub.Registry([t or tool()]), hub.State(":memory:"), tr,
                env={"MOCK_KEY": FAKE_KEY} if env is None else env,
                sleep=sleeps.append, clock=clock, today=lambda: day)
    return h, tr, clock, sleeps


class TestRegistry(unittest.TestCase):
    def test_rejects_write_tools_and_inline_keys(self):
        for bad in (dict(method="POST"), dict(read_only=False), dict(base_url="https://x.test/a?serviceKey=abc"),
                    dict(base_url="http://evil.test/a"), dict(tool_id="Bad Id"), dict(auth_env=None)):
            with self.assertRaises(ValueError, msg=bad):
                hub.Registry([tool(**bad)])
        with self.assertRaises(ValueError):
            hub.Registry([tool(), tool()])

    def test_list_never_exposes_key_value(self):
        import os
        os.environ["MOCK_KEY"] = FAKE_KEY
        try:
            text = json.dumps(hub.Registry([tool()]).list())
        finally:
            del os.environ["MOCK_KEY"]
        self.assertNotIn(FAKE_KEY, text)
        self.assertIn('"key_configured": true', text)

    def test_shipped_registry_loads(self):
        reg = hub.Registry.from_json(Path(__file__).resolve().parents[1] / "tools.json")
        # 인증이 필요한 도구는 기본 OFF, 켜진 도구는 인증 없는 로컬(127.0.0.1) 읽기 전용만
        for t in reg.list():
            tool_obj = reg.get(t["tool_id"])
            if t["needs_key"]:
                self.assertFalse(t["enabled"], t["tool_id"])
            if t["enabled"]:
                self.assertTrue(tool_obj.base_url.startswith("http://127.0.0.1:"), t["tool_id"])


class TestCall(unittest.TestCase):
    def test_success_envelope_provenance_and_auth_injection(self):
        h, tr, _, _ = make([ok({"items": [1, 2], "meta": {"updated": "2026-12-05"}})],
                           t=tool(updated_field="meta.updated"))
        env = h.call("mock.api", {"pageNo": 1})
        self.assertTrue(env["ok"])
        self.assertEqual(env["status"], hub.SUCCESS)
        self.assertEqual(env["data"]["items"], [1, 2])
        self.assertEqual(env["data_updated_at"], "2026-12-05")
        self.assertEqual(env["source"]["name"], "모의 출처")
        self.assertTrue(env["fetched_at"].endswith("+09:00"))
        self.assertIn("serviceKey=" + FAKE_KEY.replace("-", "-"), tr.calls[0][0])
        self.assertNotIn(FAKE_KEY, json.dumps(env, ensure_ascii=False))

    def test_header_auth_and_last_modified(self):
        t = tool(auth_param=None, auth_header="Authorization", auth_prefix="Bearer ")
        h, tr, _, _ = make([ok({"a": 1}, {"last-modified": "Sat, 05 Dec 2026 01:00:00 GMT"})], t=t)
        env = h.call("mock.api")
        self.assertEqual(tr.calls[0][1]["Authorization"], "Bearer " + FAKE_KEY)
        self.assertEqual(env["data_updated_at"], "2026-12-05T10:00:00+09:00")

    def test_missing_key_disabled_unknown_and_params(self):
        h, tr, _, _ = make([ok({})], env={})
        self.assertEqual(h.call("mock.api")["status"], hub.SKIPPED_NO_KEY)
        self.assertEqual(h.call("nope")["status"], hub.UNKNOWN_TOOL)
        h2, tr2, _, _ = make([ok({})], t=tool(enabled=False))
        self.assertEqual(h2.call("mock.api")["status"], hub.SKIPPED_DISABLED)
        h3, tr3, _, _ = make([ok({})], t=tool(allowed_params=["pageNo"]))
        self.assertEqual(h3.call("mock.api", {"evil": 1})["status"], hub.INVALID_PARAMS)
        self.assertEqual(h3.call("mock.api", {"serviceKey": "x"})["status"], hub.INVALID_PARAMS)
        self.assertEqual(tr.calls + tr2.calls + tr3.calls, [])

    def test_cache_and_duplicate_prevention(self):
        h, tr, clock, _ = make([ok({"v": 1})])
        a = h.call("mock.api", {"p": 1})
        b = h.call("mock.api", {"p": 1})
        self.assertFalse(a["cache_hit"])
        self.assertTrue(b["cache_hit"])
        self.assertEqual(len(tr.calls), 1)
        h.call("mock.api", {"p": 2})
        self.assertEqual(len(tr.calls), 2)
        clock.t += 61  # TTL 만료
        h.call("mock.api", {"p": 1})
        self.assertEqual(len(tr.calls), 3)
        h.call("mock.api", {"p": 1}, use_cache=False)
        self.assertEqual(len(tr.calls), 4)

    def test_concurrent_identical_calls_hit_api_once(self):
        import time as _t

        class Slow(MockTransport):
            def get(self, url, headers, timeout):
                _t.sleep(0.2)
                return super().get(url, headers, timeout)

        tr = Slow([ok({"v": 1})])
        h = hub.Hub(hub.Registry([tool()]), hub.State(":memory:"), tr, env={"MOCK_KEY": FAKE_KEY},
                    today=lambda: "2026-12-06")
        results = []
        ths = [threading.Thread(target=lambda: results.append(h.call("mock.api", {"q": 1}))) for _ in range(5)]
        [t.start() for t in ths]
        [t.join() for t in ths]
        self.assertEqual(len(tr.calls), 1)
        self.assertEqual(sum(r["cache_hit"] for r in results), 4)

    def test_retry_backoff_then_success(self):
        h, tr, _, sleeps = make([hub.RawResponse(503, b"busy"), hub.TransportTimeout("timed out"), ok({"v": 1})])
        env = h.call("mock.api")
        self.assertTrue(env["ok"])
        self.assertEqual(env["attempts"], 3)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(0.25 <= sleeps[0] <= 0.5 and 0.5 <= sleeps[1] <= 1.0, sleeps)

    def test_retry_after_honored_and_exhaustion(self):
        h, tr, _, sleeps = make([hub.RawResponse(429, b"slow down", {"retry-after": "7"})])
        env = h.call("mock.api")
        self.assertEqual(env["status"], hub.RATE_LIMITED)
        self.assertEqual(env["attempts"], 3)
        self.assertEqual(sleeps, [7.0, 7.0])

    def test_no_retry_on_auth_or_not_found(self):
        for status, code in ((401, hub.AUTH_POLICY_RESTRICTED), (403, hub.AUTH_POLICY_RESTRICTED),
                             (404, hub.NOT_FOUND), (400, hub.HTTP_ERROR)):
            h, tr, _, sleeps = make([hub.RawResponse(status, f"bad serviceKey={FAKE_KEY}".encode())])
            env = h.call("mock.api")
            self.assertEqual((env["status"], env["http_status"], len(tr.calls)), (code, status, 1))
            self.assertNotIn(FAKE_KEY, env["error"])
            self.assertIn("serviceKey=****", env["error"])

    def test_network_error_masks_secret(self):
        h, tr, _, _ = make([hub.TransportNetworkError(f"connect failed for ?serviceKey={FAKE_KEY}")])
        env = h.call("mock.api")
        self.assertEqual(env["status"], hub.NETWORK_ERROR)
        self.assertNotIn(FAKE_KEY, env["error"])

    def test_datagokr_style_errors_and_parse_error(self):
        cases = [({"response": {"header": {"resultCode": "22", "resultMsg": "LIMITED"}}}, hub.QUOTA_GUARD),
                 ({"response": {"header": {"resultCode": "30", "resultMsg": "SERVICE KEY IS NOT REGISTERED"}}},
                  hub.AUTH_POLICY_RESTRICTED),
                 ({"response": {"header": {"resultCode": "99", "resultMsg": "x"}}}, hub.API_ERROR),
                 ({"response": {"header": {"resultCode": "00"}, "body": {}}}, hub.SUCCESS)]
        for body, code in cases:
            h, _, _, _ = make([ok(body)])
            self.assertEqual(h.call("mock.api")["status"], code, body)
        h, _, _, _ = make([hub.RawResponse(200, b"<html>not json")])
        self.assertEqual(h.call("mock.api")["status"], hub.PARSE_ERROR)

    def test_errors_are_not_cached(self):
        h, tr, _, _ = make([hub.RawResponse(404, b"")])
        h.call("mock.api")
        h.call("mock.api")
        self.assertEqual(len(tr.calls), 2)


class TestQuota(unittest.TestCase):
    def test_quota_guard_at_margin_and_daily_reset(self):
        day = {"d": "2026-12-06"}
        tr = MockTransport([ok({"v": 1})])
        h = hub.Hub(hub.Registry([tool(daily_limit=10, quota_margin=0.5, cache_ttl=0)]), hub.State(":memory:"), tr,
                    env={"MOCK_KEY": FAKE_KEY}, sleep=lambda s: None, today=lambda: day["d"])
        statuses = [h.call("mock.api")["status"] for _ in range(7)]
        self.assertEqual(statuses, [hub.SUCCESS] * 5 + [hub.QUOTA_GUARD] * 2)
        self.assertEqual(len(tr.calls), 5)
        st = h.status()["tools"][0]
        self.assertEqual((st["used_today"], st["guard_at"]), (5, 5))
        day["d"] = "2026-12-07"
        self.assertEqual(h.call("mock.api")["status"], hub.SUCCESS)

    def test_retries_count_toward_quota(self):
        h, tr, _, _ = make([hub.RawResponse(503, b"")], t=tool(daily_limit=4, quota_margin=1.0, max_retries=5))
        env = h.call("mock.api")
        self.assertEqual(env["status"], hub.QUOTA_GUARD)
        self.assertEqual(len(tr.calls), 4)

    def test_state_persists_across_instances(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "hub.sqlite3"
            for _ in range(2):
                tr = MockTransport([ok({})])
                h = hub.Hub(hub.Registry([tool(cache_ttl=0)]), hub.State(p), tr, env={"MOCK_KEY": FAKE_KEY},
                            today=lambda: "2026-12-06")
                h.call("mock.api")
                h.state.con.close()
            h = hub.Hub(hub.Registry([tool()]), hub.State(p), MockTransport([ok({})]), env={},
                        today=lambda: "2026-12-06")
            self.assertEqual(h.status()["tools"][0]["used_today"], 2)
            self.assertNotIn(FAKE_KEY, Path(p).read_bytes().decode("utf-8", "ignore"))
            h.state.con.close()


class TestRealHttpLoopback(unittest.TestCase):
    """urllib 전송 계층을 127.0.0.1 모의 서버로 검증."""

    def test_urllib_transport(self):
        hits = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits.append(self.path)
                if len(hits) == 1:
                    self.send_response(500); self.end_headers(); self.wfile.write(b"oops"); return
                body = json.dumps({"ok": True, "path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            t = tool(base_url=f"http://127.0.0.1:{srv.server_port}/items", max_retries=1)
            h = hub.Hub(hub.Registry([t]), hub.State(":memory:"), env={"MOCK_KEY": FAKE_KEY}, sleep=lambda s: None,
                        today=lambda: "2026-12-06")
            first = h.call("mock.api", {"q": "학예"})
            self.assertEqual(first["status"], hub.HTTP_ERROR)  # 500은 재시도 대상 아님
            env = h.call("mock.api", {"q": "학예"})
            self.assertTrue(env["ok"])
            self.assertIn("q=%ED%95%99%EC%98%88", env["data"]["path"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_loopback_bypasses_proxy_and_redirect_guard(self):
        """교차검증 CC-02: 루프백은 프록시 무시, 다른 호스트·다운그레이드 리다이렉트는 거부(키 유출 방지)."""
        import os
        from unittest import mock
        seen_auth = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen_auth.append((self.headers.get("Host"), self.headers.get("Authorization")))
                port = self.server.server_port
                if self.path.startswith("/same"):
                    self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{port}/ok"); self.end_headers(); return
                if self.path.startswith("/other"):  # 같은 PC지만 호스트 이름이 다른 주소로 이동
                    self.send_response(302); self.send_header("Location", f"http://localhost:{port}/ok"); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(b'{"ok": true}')

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_port}"
        tr = hub.UrllibTransport()
        try:
            # 존재하지 않는 프록시를 설정해도 루프백 호출은 성공해야 함
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
                                              "NO_PROXY": "", "no_proxy": ""}):
                self.assertEqual(tr.get(base + "/ok", {}, 3).status, 200)
                self.assertEqual(tr.get(base + "/same", {"Authorization": "Bearer " + FAKE_KEY}, 3).status, 200)
                seen_auth.clear()
                r = tr.get(base + "/other", {"Authorization": "Bearer " + FAKE_KEY}, 3)
            self.assertEqual(r.status, 302)                       # 따라가지 않고 원래 응답 코드로 끝남
            self.assertEqual(len(seen_auth), 1)                   # localhost 쪽으로는 요청 자체가 가지 않음
        finally:
            srv.shutdown()
            srv.server_close()
        # https→http 다운그레이드 거부(처리기 단위 시험)
        h = hub.SafeRedirectHandler()
        req = urllib_request.Request("https://api.example.test/v1", headers={"Authorization": "Bearer x"})
        with self.assertRaises(urllib_error.HTTPError):
            h.redirect_request(req, None, 302, "Found", {}, "http://api.example.test/v1")
        self.assertIsNotNone(h.redirect_request(req, None, 302, "Found", {}, "https://api.example.test/v2"))
        # 외부 주소는 프록시 설정을 그대로 따르고, 루프백만 우회한다
        def proxied(url):
            return any(isinstance(x, urllib_request.ProxyHandler) and x.proxies
                       for x in hub.build_opener_for(url).handlers)
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
                                          "HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}):
            self.assertTrue(proxied("https://api.example.test/"))
            self.assertFalse(proxied("http://127.0.0.1:5600/"))


class TestCollectorSheetAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        folder = Path(self.tmp.name)
        rows = [hub.CANONICAL_FIELDS]

        def rec(uid, title, org, end, status="진행중", rtype="JOB", src="alio_public_org"):
            r = {f: "" for f in hub.CANONICAL_FIELDS}
            r.update(record_uid=uid, source_id=src, source_name="알리오", record_type=rtype, org_name=org, title=title,
                     end_date=end, status=status, change_state="NEW", content_hash="x" * 20)
            return [r[f] for f in hub.CANONICAL_FIELDS]

        rows += [rec("a::1", "학예연구사 채용", "가상박물관", "2026-12-20"),
                 rec("a::2", "학예사 기간제", "가상문화재단", "2026-12-10"),
                 rec("a::3", "행정직 채용", "가상공사", "2026-12-08"),
                 rec("a::4", "학예 상시모집", "가상재단", ""),
                 rec("a::5", "학예연구사(마감)", "가상시청", "2026-12-01", status="마감"),
                 rec("n::1", "문화 일자리 뉴스 학예", "언론", "", status="정보", rtype="NEWS", src="kcisa_culture_job_news"),
                 [""] * 24]
        with open(folder / "수집_채용공고.csv", "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows(rows)
        with open(folder / "수집_설정상태.csv", "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows([["source_id", "enabled", "api_key", "last_error"],
                                     ["alio_public_org", "TRUE", "REAL-KEY-SHOULD-HIDE", f"bad serviceKey={FAKE_KEY}"]])
        self.adapter = hub.CollectorSheetAdapter(hub.CsvExportReader(folder))

    def tearDown(self):
        self.tmp.cleanup()

    def test_query_matches_collector_contract(self):
        res = self.adapter.query(keyword="학예")
        self.assertEqual(res["schemaVersion"], "1.0.0")
        self.assertEqual([i["record_uid"] for i in res["items"]], ["a::2", "a::1", "a::4"])  # 마감 임박순, 상시 마지막
        self.assertEqual(self.adapter.query(keyword="학예", limit=1)["totalMatched"], 3)
        self.assertEqual(self.adapter.query(status="", record_type="NEWS")["items"][0]["record_uid"], "n::1")
        self.assertEqual(self.adapter.query(status="마감", keyword="")["totalMatched"], 1)

    def test_query_recomputes_dday_at_query_time(self):
        # 12/9 P4: 캐시가 오래되면 저장 d_day 가 틀리므로 조회 시점(KST) 기준 값을 함께 준다. 저장값은 보존.
        import datetime as _dt
        res = self.adapter.query(status="", keyword="", today=_dt.date(2026, 12, 10))
        by = {i["record_uid"]: i for i in res["items"]}
        self.assertEqual(by["a::3"]["d_day_live"], "마감")       # 12/8 마감 → 지남
        self.assertTrue(by["a::3"]["deadline_passed"])
        self.assertEqual(by["a::2"]["d_day_live"], "D-DAY")      # 12/10 당일
        self.assertFalse(by["a::2"]["deadline_passed"])
        self.assertEqual(by["a::1"]["d_day_live"], "D-10")
        self.assertEqual(by["a::4"]["d_day_live"], "")            # 상시: 계산 안 함
        self.assertFalse(by["a::4"]["deadline_passed"])
        self.assertEqual(res["deadlinePassedCount"], 2)            # a::3, a::5
        self.assertEqual(res["liveDdayBasis"], "2026-12-10")
        self.assertIn("d_day", by["a::1"])                        # 기존 필드 유지(하위 호환)

    def test_hub_version_matches_release(self):
        self.assertEqual(hub.HUB_VERSION, "0.4.0")

    def test_status_tab_masks_keys(self):
        text = json.dumps(self.adapter.collector_status(), ensure_ascii=False)
        self.assertNotIn("REAL-KEY-SHOULD-HIDE", text)
        self.assertNotIn(FAKE_KEY, text)
        tmp = Path(self.tmp.name) / "st"
        tmp.mkdir()
        values_dump(tmp, "수집_설정상태", [["source_id", "api_key_state"], ["a", "SET"], ["b", "NOT_SET"], ["c", "abcd1234efgh"]])
        got = [s["api_key_state"] for s in hub.CollectorSheetAdapter(hub.ValuesJsonReader(tmp)).collector_status()["sources"]]
        self.assertEqual(got, ["SET", "NOT_SET", "****"])  # 설정 여부는 보이고 실제 값처럼 보이면 가림

    def test_contract_violation_detected(self):
        bad = Path(self.tmp.name) / "bad"
        bad.mkdir()
        with open(bad / "수집_채용공고.csv", "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows([["record_uid", "title"], ["x", "y"]])
        with self.assertRaises(ValueError):
            hub.CollectorSheetAdapter(hub.CsvExportReader(bad)).query()


def values_dump(folder: Path, tab: str, rows=None, error=None):
    body = {"error": error} if error else {"range": f"'{tab}'!A1:X10", "majorDimension": "ROWS", "values": rows}
    (folder / f"{tab}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def job(uid, title="학예연구사 채용", end="2026-12-20", status="진행중"):
    r = {f: "" for f in hub.CANONICAL_FIELDS}
    r.update(record_uid=uid, source_id="alio_public_org", record_type="JOB", org_name="가상박물관", title=title,
             end_date=end, status=status, content_hash="y" * 20)
    return [r[f] for f in hub.CANONICAL_FIELDS]


class TestSheetsReadPath(unittest.TestCase):
    """Codex 전달 과제 2: 빈 결과·권한 거부·스키마 변경·중복 구분, 쓰기·공유·토큰 발급 호출 없음."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def q(self, **kw):
        return hub.CollectorSheetAdapter(hub.ValuesJsonReader(self.dir)).safe_query(**kw)

    def test_success_and_duplicates(self):
        values_dump(self.dir, "수집_채용공고", [hub.CANONICAL_FIELDS, job("a::1"), job("a::2"), job("a::1", title="중복행")])
        res = self.q(keyword="학예")
        self.assertEqual(res["status"], hub.SUCCESS)
        self.assertEqual(res["totalMatched"], 2)
        self.assertEqual(res["duplicates"], ["a::1"])
        self.assertNotIn("중복행", json.dumps(res, ensure_ascii=False))  # 첫 행만 사용

    def test_empty_vs_no_match(self):
        values_dump(self.dir, "수집_채용공고", [hub.CANONICAL_FIELDS])
        self.assertEqual(self.q()["status"], "EMPTY")
        values_dump(self.dir, "수집_채용공고", [])
        self.assertEqual(self.q()["status"], "EMPTY")

    def test_permission_denied(self):
        values_dump(self.dir, "수집_채용공고", error={"code": 403, "status": "PERMISSION_DENIED",
                                                    "message": f"denied token={FAKE_KEY}"})
        res = self.q()
        self.assertEqual(res["status"], hub.AUTH_POLICY_RESTRICTED)
        self.assertNotIn(FAKE_KEY, json.dumps(res))

    def test_schema_change_and_missing_file(self):
        values_dump(self.dir, "수집_채용공고", [["record_uid", "제목"], ["x", "y"]])
        self.assertEqual(self.q()["status"], "SCHEMA_CHANGED")
        (self.dir / "수집_채용공고.json").unlink()
        res = self.q()   # 덤프 없음은 READ_ERROR와 구분(Antigravity 12/7 권고)
        self.assertEqual(res["status"], hub.EMPTY_CACHE)
        self.assertIn("HUB_VALUES_DIR", res["error"])
        (self.dir / "수집_채용공고.json").write_text("{깨진 JSON", encoding="utf-8")
        self.assertEqual(self.q()["status"], "READ_ERROR")

    def test_extra_columns_after_contract_are_allowed(self):
        hdr = hub.CANONICAL_FIELDS + ["추가열"]
        values_dump(self.dir, "수집_채용공고", [hdr, job("a::1") + ["무시"]])
        self.assertEqual(self.q()["status"], hub.SUCCESS)

    def test_sheets_api_reader_only_issues_values_get(self):
        tr = MockTransport([hub.RawResponse(200, json.dumps({"values": [hub.CANONICAL_FIELDS, job("a::1")]}).encode())])
        sid = "1AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        r = hub.SheetsApiReader(sid, tr, env={"GOOGLE_SHEETS_READONLY_TOKEN": FAKE_KEY})
        res = hub.CollectorSheetAdapter(r).safe_query()
        self.assertEqual(res["status"], hub.SUCCESS)
        url, headers, _ = tr.calls[0]
        self.assertTrue(url.startswith(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/"))
        for bad in (":batchUpdate", ":append", ":clear", "permissions", "oauth2", "token", "drive/"):
            self.assertNotIn(bad, url)
        self.assertEqual(headers["Authorization"], "Bearer " + FAKE_KEY)
        import inspect
        src = inspect.getsource(hub.SheetsApiReader)
        for bad in ("POST", "PUT", "DELETE", "batchUpdate", "oauth2.googleapis", "permissions"):
            self.assertNotIn(bad, src)

    def test_sheets_api_reader_without_token_or_403(self):
        sid = "1AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        tr = MockTransport([hub.RawResponse(403, b'{"error":{"code":403}}')])
        no_tok = hub.CollectorSheetAdapter(hub.SheetsApiReader(sid, tr, env={})).safe_query()
        self.assertEqual(no_tok["status"], hub.AUTH_POLICY_RESTRICTED)
        self.assertEqual(tr.calls, [])  # 토큰 없으면 네트워크 호출 자체가 없음
        denied = hub.CollectorSheetAdapter(hub.SheetsApiReader(sid, tr, env={"GOOGLE_SHEETS_READONLY_TOKEN": FAKE_KEY})).safe_query()
        self.assertEqual(denied["status"], hub.AUTH_POLICY_RESTRICTED)
        self.assertNotIn(FAKE_KEY, json.dumps(denied))


class TestStatusBoard(unittest.TestCase):
    def test_connection_states_last_success_and_error(self):
        t_ok = tool(tool_id="a.ok")
        t_off = tool(tool_id="b.off", enabled=False)
        t_nokey = tool(tool_id="c.nokey", auth_env="NOPE_KEY")
        tr = MockTransport([ok({"v": 1}), hub.RawResponse(403, f"bad serviceKey={FAKE_KEY}".encode())])
        h = hub.Hub(hub.Registry([t_ok, t_off, t_nokey]), hub.State(":memory:"), tr, env={"MOCK_KEY": FAKE_KEY},
                    sleep=lambda s: None, today=lambda: "2026-12-07")
        st = {t["tool_id"]: t for t in h.status()["tools"]}
        self.assertEqual((st["a.ok"]["connection"], st["b.off"]["connection"], st["c.nokey"]["connection"]),
                         ("NEVER", "OFF", "NO_KEY"))
        res = {r["tool_id"]: r["status"] for r in h.probe()}
        self.assertEqual(res, {"a.ok": hub.SUCCESS, "b.off": hub.SKIPPED_DISABLED, "c.nokey": hub.SKIPPED_NO_KEY})
        self.assertEqual(len(tr.calls), 1)  # 비활성·키 없음은 호출하지 않음
        h.call("a.ok", {"x": "2"}, use_cache=False)  # 두 번째는 403
        st = {t["tool_id"]: t for t in h.status()["tools"]}
        self.assertEqual(st["a.ok"]["connection"], "ERROR")
        self.assertIsNotNone(st["a.ok"]["last_success_at"])
        self.assertEqual(st["a.ok"]["last_error"]["status"], hub.AUTH_POLICY_RESTRICTED)
        md = hub.render_status(h.status())
        for word in ("연결 상태", "마지막 성공", "최근 오류", "출처", "오류", "비활성", "키 미설정", "모의 출처", "9 (한도 10)"):
            self.assertIn(word, md)
        self.assertNotIn(FAKE_KEY, md + hub.render_status(h.status(), "json"))


class TestMcpAdapter(unittest.TestCase):
    def test_stdio_protocol_and_readonly_tools(self):
        import io
        import hub_mcp
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        values_dump(d, "수집_채용공고", [hub.CANONICAL_FIELDS, job("a::1")])
        values_dump(d, "수집_설정상태", [["source_id", "api_key_state", "last_status"], ["alio_public_org", "SET", "SUCCESS"]])
        h = hub.Hub(hub.Registry([tool(enabled=False)]), hub.State(":memory:"), MockTransport([ok({})]), env={})
        srv = hub_mcp.Server(h, d)
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "collector_query", "arguments": {"keyword": "학예"}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "hub_call", "arguments": {"tool_id": "mock.api"}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "collector_status", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 6, "method": "resources/write"}]
        out = io.StringIO()
        hub_mcp.serve(io.StringIO("\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\n"), out, srv)
        resp = {r["id"]: r for r in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(sorted(resp), [1, 2, 3, 4, 5, 6])  # 알림에는 응답 없음
        self.assertEqual(resp[1]["result"]["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in resp[2]["result"]["tools"]}
        self.assertEqual(names, {"hub_report", "hub_call", "collector_query", "collector_status"})
        q = json.loads(resp[3]["result"]["content"][0]["text"])
        self.assertEqual((q["status"], q["totalMatched"]), (hub.SUCCESS, 1))
        self.assertIn("SKIPPED_DISABLED", resp[4]["result"]["content"][0]["text"])
        self.assertTrue(resp[4]["result"]["isError"])
        self.assertFalse(resp[5]["result"]["isError"])
        self.assertEqual(resp[6]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()


def status_rows(last_ok="2026-12-07T07:09:44+09:00", last_run=None, completeness="COMPLETE", mode="FULL (정규 전체 운영 수집)",
                full="YES (FULL COMPLETE)"):
    return [["source_id", "source_name", "stage", "enabled", "api_key_state", "endpoint_state", "today_calls", "daily_limit",
             "last_run_at", "last_status", "next_action"],
            ["alio_public_org", "알리오", "APPROVED_4", "ON", "SET", "SET", "6", "50", last_ok, "SUCCESS", "정상"],
            [],
            ["마지막 실행 모드", mode], ["마지막 수집 실행 시각", last_run or last_ok], ["수집 완전성 상태", completeness],
            ["실제 전체 수집 완료 여부", full], ["마지막 전체 수집 성공 시각", last_ok]]


class TestCollectorCache(unittest.TestCase):
    """채용 DB 로컬 캐시 갱신: 수집 완료 후만 교체, 실패 시 마지막 정상 데이터 보존, 신선도 표시."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = self.root / "sheets"
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        self.c = hub.CollectorCache(self.cache)
        self.now = hub.dt.datetime(2026, 12, 7, 20, 0, tzinfo=hub.KST)

    def tearDown(self):
        self.tmp.cleanup()

    def dump(self, srows, n_jobs=10, name="a"):
        s, j = self.inbox / f"{name}_s.json", self.inbox / f"{name}_j.json"
        s.write_text(json.dumps({"range": "x", "values": srows}, ensure_ascii=False), encoding="utf-8")
        j.write_text(json.dumps({"range": "y", "values": [hub.CANONICAL_FIELDS] + [job(f"a::{i}") for i in range(n_jobs)]},
                                ensure_ascii=False), encoding="utf-8")
        return s, j

    def test_update_then_unchanged_and_freshness(self):
        self.assertEqual(self.c.freshness(self.now)["state"], hub.EMPTY_CACHE)
        r = self.c.import_dump(*self.dump(status_rows()), via="test", now=self.now)
        self.assertEqual(r["status"], "UPDATED")
        self.assertEqual((r["jobs_rows"], r["records"]), (11, 10))
        f = self.c.freshness(self.now)
        self.assertEqual((f["state"], f["jobs_rows"], f["source_age_hours"]), ("FRESH", 11, 12.8))
        self.assertEqual(self.c.import_dump(*self.dump(status_rows()), now=self.now)["status"], "UNCHANGED")
        later = self.now + hub.dt.timedelta(hours=20)
        self.assertEqual(self.c.freshness(later)["state"], "STALE")          # 26시간 초과
        q = hub.CollectorSheetAdapter(hub.ValuesJsonReader(self.cache)).safe_query(limit=3)
        self.assertEqual(q["status"], hub.SUCCESS)                             # 기존 리더가 그대로 읽음

    def test_refuses_before_collection_completes_and_keeps_last_good(self):
        self.c.import_dump(*self.dump(status_rows()), now=self.now)
        before = (self.cache / "수집_채용공고.json").read_bytes()
        nxt = "2026-12-08T07:09:44+09:00"
        cases = {
            "REFUSED_NOT_COMPLETE": status_rows(nxt, completeness="PARTIAL_WARNING"),
            "REFUSED_IN_PROGRESS": status_rows(nxt, last_run="2026-12-08T07:30:00+09:00"),
        }
        for want, rows in cases.items():
            self.assertEqual(self.c.import_dump(*self.dump(rows, name=want), now=self.now)["status"], want)
        sample = status_rows(nxt, mode="SAMPLE_PROBE")
        self.assertEqual(self.c.import_dump(*self.dump(sample, name="sp"), now=self.now)["status"], "REFUSED_NOT_COMPLETE")
        shrink = self.c.import_dump(*self.dump(status_rows(nxt), n_jobs=3, name="sh"), now=self.now)
        self.assertEqual(shrink["status"], "REFUSED_SHRINK")
        bad_s, bad_j = self.dump(status_rows(nxt), name="bad")
        bad_j.write_text(json.dumps({"values": [["record_uid", "제목"], ["x", "y"]]}), encoding="utf-8")
        self.assertEqual(self.c.import_dump(bad_s, bad_j, now=self.now)["status"], "REFUSED_INVALID")
        err_s, err_j = self.dump(status_rows(nxt), name="err")
        err_j.write_text(json.dumps({"error": {"code": 403, "message": f"denied https://x/?key={FAKE_KEY}"}}), encoding="utf-8")
        r = self.c.import_dump(err_s, err_j, now=self.now)
        self.assertEqual(r["status"], "REFUSED_INVALID")
        self.assertNotIn(FAKE_KEY, json.dumps(r))
        self.assertEqual((self.cache / "수집_채용공고.json").read_bytes(), before)   # 마지막 정상 데이터 보존
        self.assertEqual(sorted(p.name for p in self.cache.iterdir() if p.name.endswith(".tmp")), [])

    def test_next_day_update_keeps_one_previous_copy(self):
        self.c.import_dump(*self.dump(status_rows()), now=self.now)
        r = self.c.import_dump(*self.dump(status_rows("2026-12-08T07:09:44+09:00"), n_jobs=12, name="d2"), now=self.now)
        self.assertEqual((r["status"], r["jobs_rows"]), ("UPDATED", 13))
        self.assertTrue((self.cache / "수집_채용공고.prev.json").exists())

    def test_cli_cache_commands_and_mcp_shows_freshness(self):
        s, j = self.dump(status_rows())
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = hub.main(["cache-import", "--status", str(s), "--jobs", str(j), "--dir", str(self.cache)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buf.getvalue())["status"], "UPDATED")
        import hub_mcp
        srv = hub_mcp.Server(hub.Hub(hub.Registry([]), hub.State(":memory:")), self.cache)
        out = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "collector_status", "arguments": {}}})
        body = json.loads(out["result"]["content"][0]["text"])
        self.assertIn(body["cache"]["state"], ("FRESH", "STALE"))
        self.assertEqual(body["cache"]["jobs_rows"], 11)


class TestCliParams(unittest.TestCase):
    def test_call_rejects_param_without_equals(self):
        """Copilot 12/7 지적 재현: 'q' 처럼 '=' 없는 인자는 ValueError 대신 사용법 오류(종료 코드 2)."""
        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "tools.json"
            reg.write_text(json.dumps({"tools": []}), encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                code = hub.main(["--registry", str(reg), "--state", str(Path(d) / "s.sqlite3"), "call", "x", "q", "=v"])
        self.assertEqual(code, 2)
        self.assertIn("key=value", err.getvalue())
