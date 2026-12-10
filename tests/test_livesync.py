# -*- coding: utf-8 -*-
"""Live Sync 검증 — 전부 합성 데이터·임시 폴더만 사용한다(실측 파일·실서버 무접촉)."""
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import livesync as ls  # noqa: E402


def pickle_doc_v2(generated_at="2026-12-10T02:14:00+09:00"):
    return {
        "schema_version": "2.0", "title": "t", "snapshot": "2026-12-10 02:14",
        "snapshot_iso": generated_at, "generated_at": generated_at, "note": "n",
        "hero": [], "services": [{"n": "svc-a", "k": "x", "b": "ok"}, {"n": "svc-b", "k": "x", "b": "stale"}],
        "collection_sources": [], "alerts": [], "ais": [], "projects": [],
        "github": {"repos": [], "prs": [], "pending": []}, "schedule": [], "tasks": [],
        "sources": {}, "_meta": {"producer": "scheduler", "read_only": True, "counts": {}, "badge_counts": {"ok": 1, "stale": 1}},
    }


def pickle_doc_v1():
    d = pickle_doc_v2("2026-12-10T01:00:00+09:00")
    for k in ("schema_version", "generated_at"):
        d.pop(k)
    d["filters"] = {}
    d["_meta"] = {"generated_at": "2026-12-10T01:00:00+09:00", "generator": "pickle-miniapp"}
    return d


class FakeAdapter:
    name = "fake"
    kind = ls.KIND_LIVE
    connection = ls.CONNECTION_SYNTHETIC
    ttl_sec = 3600

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def fetch(self):
        self.calls += 1
        item = self.outcomes.pop(0) if self.outcomes else {"x": 1}
        if isinstance(item, Exception):
            raise item
        return ls.SourceResult(item, connection=ls.CONNECTION_SYNTHETIC)


class TestPickleAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_latest_identification_and_v2_summary(self):
        (self.folder / "관제_대시보드_스냅샷_2026-12-10_v1.json").write_text(
            json.dumps(pickle_doc_v1(), ensure_ascii=False), encoding="utf-8")
        (self.folder / "관제_대시보드_스냅샏_latest.json").write_text(
            json.dumps(pickle_doc_v2(), ensure_ascii=False), encoding="utf-8")
        result = ls.PickleDriveDirAdapter(self.folder).fetch()
        self.assertEqual(result.data["schema_detected"], "v2")
        self.assertEqual(result.data["producer"], "scheduler")
        self.assertFalse(result.data["is_live"])
        self.assertEqual(result.data["counts"]["services"], 2)
        self.assertEqual(result.data_updated_at, "2026-12-10T02:14:00+09:00")

    def test_v1_accepted_for_compatibility(self):
        (self.folder / "snap_v1.json").write_text(json.dumps(pickle_doc_v1(), ensure_ascii=False), encoding="utf-8")
        result = ls.PickleDriveDirAdapter(self.folder).fetch()
        self.assertEqual(result.data["schema_detected"], "v1")

    def test_empty_folder_error_is_source_error_not_typeerror(self):
        with self.assertRaises(ls.SourceFetchError) as cm:
            ls.PickleDriveDirAdapter(self.folder).fetch()
        self.assertIn(str(self.folder), str(cm.exception))

    def test_corrupt_snapshot_keeps_last_good(self):
        good = self.folder / "관제_대시보드_스냅샏_latest.json"
        good.write_text(json.dumps(pickle_doc_v2(), ensure_ascii=False), encoding="utf-8")
        state = Path(self.tmp.name) / "state"
        runner = ls.LiveSyncRunner([ls.PickleDriveDirAdapter(self.folder)], state, sleeper=lambda s: None)
        r1 = runner.run()
        self.assertEqual(r1["status"], "OK")
        first = json.loads(runner.output_path.read_text(encoding="utf-8"))
        self.assertEqual(first["sources"]["pickle_snapshot"]["status"], "ok")
        # 최신본이 손상되면 마지막 정상 블록을 유지하고 오류를 기록한다
        newer = pickle_doc_v2("2026-12-10T03:00:00+09:00")
        newer.pop("services")
        (self.folder / "관제_대시보드_스냅샏_2026-12-10_v9.json").write_text(
            json.dumps(newer, ensure_ascii=False), encoding="utf-8")
        r2 = runner.run()
        self.assertEqual(r2["status"], "OK")
        second = json.loads(runner.output_path.read_text(encoding="utf-8"))
        blk = second["sources"]["pickle_snapshot"]
        self.assertEqual(blk["status"], "error_kept_last_good")
        self.assertEqual(blk["data"]["counts"]["services"], 2)


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_change_detection_keeps_fetched_at(self):
        ad = FakeAdapter([{"x": 1}, {"x": 1}])
        runner = ls.LiveSyncRunner([ad], self.state, sleeper=lambda s: None)
        t0 = ls.now_kst()
        runner.run(now=t0)
        out1 = json.loads(runner.output_path.read_text(encoding="utf-8"))
        runner.run(now=t0 + timedelta(hours=1))
        out2 = json.loads(runner.output_path.read_text(encoding="utf-8"))
        self.assertEqual(out1["sources"]["fake"]["fetched_at"], out2["sources"]["fake"]["fetched_at"])
        self.assertTrue(out2["sources"]["fake"]["unchanged"])

    def test_retry_then_success_and_error_without_last_good(self):
        ad = FakeAdapter([ls.SourceFetchError("boom"), {"x": 2}])
        runner = ls.LiveSyncRunner([ad], self.state, retries=1, sleeper=lambda s: None)
        runner.run()
        self.assertEqual(ad.calls, 2)
        doc = json.loads(runner.output_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["sources"]["fake"]["status"], "ok")

        ad2 = FakeAdapter([ls.SourceFetchError("down")] * 3)
        runner2 = ls.LiveSyncRunner([ad2], Path(self.tmp.name) / "s2", retries=1, sleeper=lambda s: None)
        runner2.run()
        doc2 = json.loads(runner2.output_path.read_text(encoding="utf-8"))
        self.assertEqual(doc2["sources"]["fake"]["status"], "error")
        self.assertIsNone(doc2["sources"]["fake"]["data"])

    def test_dashboard_contract_fields(self):
        runner = ls.LiveSyncRunner([FakeAdapter([{"x": 1}])], self.state, hub_version="0.3.1", sleeper=lambda s: None)
        runner.run()
        doc = json.loads(runner.output_path.read_text(encoding="utf-8"))
        # Unified Dashboard v2 validateApiHubLive 필수 필드
        self.assertIsInstance(doc["schemaVersion"], str)
        self.assertIsInstance(doc["probedAt"], str)
        self.assertIsInstance(doc["serverInfo"], dict)
        self.assertIsInstance(doc["cacheStatus"], dict)
        # Jarvis usage_monitor: 모르는 숫자 필드는 만들지 않는다
        self.assertNotIn("llm_calls_today", doc["jarvis_input"]["usage_monitor"])

    def test_periodic_without_timestamp_is_stale_not_fresh(self):
        class PeriodicNoTs:
            name = "per"
            kind = ls.KIND_PERIODIC
            connection = ls.CONNECTION_SYNTHETIC
            ttl_sec = 3600

            def fetch(self):
                return ls.SourceResult({"cache": {"state": "EMPTY_CACHE"}}, connection=ls.CONNECTION_SYNTHETIC)

        runner = ls.LiveSyncRunner([PeriodicNoTs()], self.state, sleeper=lambda s: None)
        runner.run()
        doc = json.loads(runner.output_path.read_text(encoding="utf-8"))
        blk = doc["sources"]["per"]
        self.assertIsNone(blk["data_updated_at"])
        self.assertTrue(blk["stale"])

    def test_lock_blocks_duplicate_run(self):
        runner = ls.LiveSyncRunner([FakeAdapter([{"x": 1}])], self.state, sleeper=lambda s: None)
        lock = ls.RunLock(runner.lock_path)
        self.assertTrue(lock.acquire())
        try:
            res = runner.run()
            self.assertEqual(res["status"], "LOCKED")
        finally:
            lock.release()


class TestOwnTracksAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "locations.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_db(self, received_list):
        import sqlite3
        con = sqlite3.connect(self.db)
        con.execute("CREATE TABLE raw_locations (id INTEGER PRIMARY KEY, received_kst TEXT, date_kst TEXT)")
        con.execute("CREATE TABLE ingest_events (id INTEGER PRIMARY KEY, status TEXT)")
        for r in received_list:
            con.execute("INSERT INTO raw_locations (received_kst, date_kst) VALUES (?, ?)", (r, r[:10]))
        con.execute("INSERT INTO ingest_events (status) VALUES ('DUPLICATE')")
        con.commit(); con.close()

    def test_pending_when_empty(self):
        self._make_db([])
        res = ls.OwnTracksSummaryAdapter(self.db).fetch()
        self.assertEqual(res.data["ingestionStatus"], "PENDING_INTEGRATION")
        self.assertEqual(res.data["summary"]["stored_points"], 0)

    def test_live_when_recent_and_stale_when_old(self):
        recent = ls.iso(ls.now_kst())
        self._make_db([recent])
        res = ls.OwnTracksSummaryAdapter(self.db).fetch()
        self.assertEqual(res.data["ingestionStatus"], "LIVE")
        self.assertEqual(res.data["summary"]["duplicate_retries"], 1)

        old = ls.iso(ls.now_kst() - timedelta(hours=5))
        self.db.unlink()
        self._make_db([old])
        res2 = ls.OwnTracksSummaryAdapter(self.db).fetch()
        self.assertEqual(res2.data["ingestionStatus"], "STALE")

    def test_missing_db_is_source_error(self):
        with self.assertRaises(ls.SourceFetchError):
            ls.OwnTracksSummaryAdapter(self.db).fetch()


class TestPickleNameVariants(unittest.TestCase):
    """실제 Drive 파일명은 '스냅샷'(U+C0F7)이다. 구 표기(U+C0CF) 전용이던 tier1/스키마 탐색이
    실제 파일을 놓쳐 폴백 스캔으로 넘어가던 결함을 재현·예방한다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_real_snapshot_filename_is_tier1(self):
        # 실제 Drive 파일명(샷 표기) — 최신 데이터 시각의 latest가 tier1로 잡혀야 한다
        (self.folder / "관제_대시보드_스냅샷_latest.json").write_text(
            json.dumps(pickle_doc_v2(), ensure_ascii=False), encoding="utf-8")
        # tier1이 아닌 파일이 더 최신 데이터 시각을 가져도 무시되어야 한다
        other = pickle_doc_v2("2026-12-10T09:00:00+09:00")
        other["services"] = [{"n": "other-svc", "k": "x", "b": "ok"}]
        (self.folder / "other_registry.json").write_text(
            json.dumps(other, ensure_ascii=False), encoding="utf-8")
        result = ls.PickleDriveDirAdapter(self.folder).fetch()
        self.assertEqual(result.data["counts"]["services"], 2)
        self.assertEqual(result.data_updated_at, "2026-12-10T02:14:00+09:00")

    def test_schema_loaded_with_real_filename(self):
        (self.folder / "관제_대시보드_스냅샷_latest.schema.json").write_text(
            json.dumps({"type": "object"}), encoding="utf-8")
        schema = ls.PickleDriveDirAdapter(self.folder)._load_schema("v2")
        self.assertIsNotNone(schema)


def _make_mock_owntracks_server(payload, status=200):
    """로컬 합성 서버(127.0.0.1 전용). 실서버·실토큰·실좌표는 쓰지 않는다."""
    import http.server
    import threading

    state = {"hits": 0, "auth_headers": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            state["hits"] += 1
            state["auth_headers"].append(self.headers.get("Authorization", ""))
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if status == 200 else b'{"error":"x"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, state


class TestOwnTracksHttpAdapter(unittest.TestCase):
    """OwnTracks HTTP 요약 어댑터 — 전부 합성 응답(MOCK)이다. synthetic=True로 명시 표시한다."""

    TOKEN_ENV = "TEST_OWNTRACKS_TOKEN_NOT_REAL"

    def setUp(self):
        self._old_token = None
        import os
        self._old_token = os.environ.get(self.TOKEN_ENV)
        os.environ[self.TOKEN_ENV] = "test-token-not-real"
        self._server = None

    def tearDown(self):
        import os
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._old_token is None:
            os.environ.pop(self.TOKEN_ENV, None)
        else:
            os.environ[self.TOKEN_ENV] = self._old_token

    def _adapter(self, payload, status=200, server_ingestion_payload=None):
        self._server, state = _make_mock_owntracks_server(
            payload if server_ingestion_payload is None else server_ingestion_payload, status=status)
        port = self._server.server_address[1]
        ad = ls.OwnTracksHttpSummaryAdapter(
            f"http://127.0.0.1:{port}/api/owntracks-summary",
            token_env=self.TOKEN_ENV, timeout=3.0, synthetic=True)
        return ad, state

    def _payload(self, last, ingestion, stored=12, dups=1, **extra):
        p = {
            "schemaVersion": "owntracks-summary.v1",
            "ingestionStatus": ingestion,
            "lastReceivedAt": last,
            "summary": {"stored_points": stored, "duplicate_retries": dups},
        }
        p.update(extra)
        return p

    def test_normal_recent_is_live_and_mock_marked(self):
        recent = ls.iso(ls.now_kst())
        ad, state = self._adapter(None, server_ingestion_payload=self._payload(recent, "LIVE"))
        res = ad.fetch()
        self.assertEqual(res.data["ingestionStatus"], "LIVE")
        self.assertEqual(res.data["summary"]["stored_points"], 12)
        self.assertTrue(res.data["isSynthetic"])
        self.assertEqual(res.connection, ls.CONNECTION_SYNTHETIC)
        self.assertEqual(res.data_updated_at, recent)
        self.assertEqual(state["auth_headers"], ["Bearer test-token-not-real"])

    def test_missing_data_is_pending_not_error(self):
        ad, _ = self._adapter(None, server_ingestion_payload=self._payload(None, "PENDING_INTEGRATION", stored=0, dups=0))
        res = ad.fetch()
        self.assertEqual(res.data["ingestionStatus"], "PENDING_INTEGRATION")
        self.assertIsNone(res.data_updated_at)

    def test_old_data_reclassified_stale(self):
        old = ls.iso(ls.now_kst() - timedelta(hours=5))
        ad, _ = self._adapter(None, server_ingestion_payload=self._payload(old, "LIVE"))
        res = ad.fetch()
        self.assertEqual(res.data["ingestionStatus"], "STALE")
        self.assertEqual(res.data["summary"]["client_reclassified_from"], "LIVE")

    def test_coordinate_fields_are_stripped(self):
        recent = ls.iso(ls.now_kst())
        payload = self._payload(recent, "LIVE", lat=37.123456)
        payload["summary"]["longitude"] = 129.654321
        ad, _ = self._adapter(None, server_ingestion_payload=payload)
        res = ad.fetch()
        dumped = json.dumps(res.data, ensure_ascii=False)
        self.assertNotIn("37.123456", dumped)
        self.assertNotIn("129.654321", dumped)
        self.assertEqual(res.data["summary"]["coordinate_fields_stripped"], 2)

    def test_auth_failure_is_not_retryable_and_hides_token(self):
        ad, _ = self._adapter(None, status=401, server_ingestion_payload={})
        with self.assertRaises(ls.SourceFetchError) as cm:
            ad.fetch()
        self.assertFalse(cm.exception.retryable)
        self.assertIn("인증 실패", str(cm.exception))
        self.assertNotIn("test-token-not-real", str(cm.exception))

    def test_404_is_endpoint_missing_not_auth(self):
        ad, _ = self._adapter(None, status=404, server_ingestion_payload={})
        with self.assertRaises(ls.SourceFetchError) as cm:
            ad.fetch()
        self.assertFalse(cm.exception.retryable)
        self.assertIn("엔드포인트 없음", str(cm.exception))

    def test_server_down_is_retryable(self):
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        ad = ls.OwnTracksHttpSummaryAdapter(
            f"http://127.0.0.1:{port}/api/owntracks-summary",
            token_env=self.TOKEN_ENV, timeout=2.0, synthetic=True)
        with self.assertRaises(ls.SourceFetchError) as cm:
            ad.fetch()
        self.assertTrue(cm.exception.retryable)

    def test_missing_token_fails_before_request(self):
        ad, state = self._adapter(None, server_ingestion_payload=self._payload(ls.iso(ls.now_kst()), "LIVE"))
        ad.token_env = "TEST_OWNTRACKS_TOKEN_DEFINITELY_MISSING"
        with self.assertRaises(ls.SourceFetchError) as cm:
            ad.fetch()
        self.assertFalse(cm.exception.retryable)
        self.assertIn("토큰 미설정", str(cm.exception))
        self.assertEqual(state["hits"], 0)

    def test_schema_mismatch_is_contract_error(self):
        payload = self._payload(ls.iso(ls.now_kst()), "LIVE")
        payload["schemaVersion"] = "owntracks-summary.v99"
        ad, _ = self._adapter(None, server_ingestion_payload=payload)
        with self.assertRaises(ls.SourceFetchError) as cm:
            ad.fetch()
        self.assertFalse(cm.exception.retryable)
        self.assertIn("스키마 버전 불일치", str(cm.exception))

    def test_runner_marks_mock_source(self):
        recent = ls.iso(ls.now_kst())
        ad, _ = self._adapter(None, server_ingestion_payload=self._payload(recent, "LIVE"))
        with tempfile.TemporaryDirectory() as tmp:
            runner = ls.LiveSyncRunner([ad], Path(tmp) / "state", sleeper=lambda s: None)
            runner.run()
            doc = json.loads(runner.output_path.read_text(encoding="utf-8"))
        blk = doc["sources"]["owntracks_summary"]
        self.assertEqual(blk["status"], "ok")
        self.assertEqual(blk["connection"], ls.CONNECTION_SYNTHETIC)
        self.assertTrue(blk["data"]["isSynthetic"])

    def test_http_takes_precedence_over_db_in_default_adapters(self):
        adapters = ls.build_default_adapters({
            "owntracks_db": "some/local.sqlite3",
            "owntracks_summary_url": "http://127.0.0.1:8767/api/owntracks-summary",
        })
        own = [a for a in adapters if getattr(a, "name", "") == "owntracks_summary"]
        self.assertEqual(len(own), 1)
        self.assertIsInstance(own[0], ls.OwnTracksHttpSummaryAdapter)


if __name__ == "__main__":
    unittest.main()
