#!/usr/bin/env python3
"""Personal API Hub — MCP(stdio) 얇은 어댑터. 표준 라이브러리만 사용.

- 같은 코어(api_hub.Hub)를 Claude Code·Codex·Antigravity가 MCP 도구로 부를 수 있게 한다.
- 읽기 전용 도구 4개만 노출: hub_report, hub_call, collector_query, collector_status.
- 시트 values JSON은 HUB_VALUES_DIR(기본 %LOCALAPPDATA%\\PersonalApiHub\\sheets) 안에서만 읽는다.
- 이 파일은 어떤 AI 설정에도 등록돼 있지 않다. 등록은 사용자 승인 후(README 참고).

프로토콜: JSON-RPC 2.0, 줄 단위 stdio (MCP stdio transport).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import api_hub as core  # noqa: E402

SUPPORTED = ["2025-06-18", "2025-03-26", "2024-11-05"]
VALUES_DIR = Path(os.environ.get("HUB_VALUES_DIR", core.DEFAULT_VALUES_DIR))

TOOLS = [
    {"name": "hub_report", "description": "등록 도구별 연결 상태·마지막 성공·최근 오류·출처·무료 한도(읽기 전용)",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "hub_call", "description": "등록된 읽기 전용(GET) 도구 1회 호출. 표준 응답 봉투(JSON)를 돌려준다",
     "inputSchema": {"type": "object", "properties": {
         "tool_id": {"type": "string"},
         "params": {"type": "object", "additionalProperties": {"type": "string"}}},
         "required": ["tool_id"], "additionalProperties": False}},
    {"name": "collector_query", "description": "통합 채용수집 DB(수집_채용공고) 조회. 상태: SUCCESS/EMPTY/AUTH_POLICY_RESTRICTED/SCHEMA_CHANGED/READ_ERROR",
     "inputSchema": {"type": "object", "properties": {
         "keyword": {"type": "string"}, "status": {"type": "string", "default": "진행중"},
         "source_id": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
         "additionalProperties": False}},
    {"name": "collector_status", "description": "수집기 출처별 마지막 실행·상태(수집_설정상태, 키 값은 마스킹)",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
]


class Server:
    def __init__(self, hub: core.Hub, values_dir: Path = VALUES_DIR):
        self.hub, self.values_dir = hub, Path(values_dir)

    def handle(self, msg: dict) -> dict | None:
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:  # 알림(notifications/initialized 등)은 응답하지 않는다
            return None
        try:
            if method == "initialize":
                want = (msg.get("params") or {}).get("protocolVersion")
                result = {"protocolVersion": want if want in SUPPORTED else SUPPORTED[0],
                          "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "personal-api-hub", "version": core.HUB_VERSION}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                p = msg.get("params") or {}
                result = self.call(p.get("name"), p.get("arguments") or {})
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"지원하지 않는 메서드: {method}"}}
        except Exception as e:  # noqa: BLE001 — 어떤 경우에도 키를 노출하지 않고 오류만 전달
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": core.mask(e)[:300]}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def call(self, name: str, args: dict) -> dict:
        if name == "hub_report":
            data, err = core.render_status(self.hub.status()), False
        elif name == "hub_call":
            env = self.hub.call(str(args.get("tool_id", "")), {str(k): str(v) for k, v in (args.get("params") or {}).items()})
            data, err = json.dumps(env, ensure_ascii=False), not env["ok"]
        elif name in ("collector_query", "collector_status"):
            ad = core.CollectorSheetAdapter(core.ValuesJsonReader(self.values_dir))
            if name == "collector_status":
                try:
                    res, err = ad.collector_status(), False
                except FileNotFoundError:
                    res, err = {"status": core.EMPTY_CACHE, "error": core.EMPTY_CACHE_HINT}, True
                except (OSError, ValueError, core.SheetAccessDenied) as e:
                    res, err = {"status": "READ_ERROR", "error": core.mask(e)[:200]}, True
            else:
                lim = max(1, min(200, int(args.get("limit", 20))))
                res = ad.safe_query(status=str(args.get("status", "진행중")), source_id=str(args.get("source_id", "")),
                                    keyword=str(args.get("keyword", "")), limit=lim)
                err = res["status"] not in (core.SUCCESS, "EMPTY")  # EMPTY_CACHE는 오류로 표시(덤프 필요)
            res["cache"] = core.CollectorCache(self.values_dir).freshness()   # 마지막 동기화·건수·신선도
            data = json.dumps(res, ensure_ascii=False)
        else:
            return {"content": [{"type": "text", "text": f"알 수 없는 도구: {name}"}], "isError": True}
        return {"content": [{"type": "text", "text": data}], "isError": err}


def serve(stdin=sys.stdin, stdout=sys.stdout, server: Server | None = None) -> None:
    if server is None:
        reg = core.Registry.from_json(Path(__file__).with_name("tools.json"))
        server = Server(core.Hub(reg, core.State()))
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON 파싱 오류"}}
        else:
            resp = server.handle(msg)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    serve()
