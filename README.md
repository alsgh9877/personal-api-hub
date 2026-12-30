# Personal API Hub — 읽기 전용 공통 API 호출 코어

여러 API를 **같은 방식으로** 호출하고 **같은 모양의 응답**을 돌려주는 작은 Python 모듈입니다.

- Python 3.12 **표준 라이브러리만** 사용합니다. 설치할 패키지가 없습니다.
- 외부 인증이 필요한 도구는 기본값이 **OFF** 입니다. 동봉된 루프백 예시(`local.example.status`)만 기본으로 **ON**이며, 외부 도구를 켜는 것은 사용자가 환경 변수를 설정한 뒤 명시적으로 합니다.
- 키 값은 코드·설정 파일에 저장하지 않습니다. **환경 변수 이름만** 등록합니다.

## 왜 만들었나

여러 공공 API를 쓰다 보면 같은 문제를 매번 다시 풉니다.

- 호출 한도를 넘겨 차단됨
- 같은 요청을 반복 호출
- 인증키가 로그·오류 메시지에 찍힘
- API마다 오류 형식이 달라 예외 처리가 지저분해짐
- 언제 받은 데이터인지 알 수 없음

이 모듈은 그 다섯 가지를 한 곳에서 처리합니다.

## 기능

| 요구 | 구현 |
|---|---|
| 공통 호출 | `Hub.call(tool_id, params)` → 표준 봉투 `{ok, status, http_status, attempts, cache_hit, source, fetched_at, data_updated_at, data, error}`. 예외를 던지지 않습니다 |
| 읽기 전용 등록 | `Registry` / `tools.json`. `GET`·`read_only` 가 아니면 등록 거부. 외부 주소는 HTTPS만 허용, URL에 키가 들어 있으면 거부 |
| 인증 분리 | 등록소에는 환경 변수 이름(`auth_env`)만. 값은 호출 순간에 읽어 쿼리(`auth_param`) 또는 헤더(`auth_header`)에 넣습니다 |
| 한도 보호 | KST 날짜별·도구별 호출 수. `daily_limit × quota_margin`(기본 0.9)에 닿으면 `QUOTA_GUARD` 로 중단. 재시도도 한도에 포함 |
| 캐시 | (도구+파라미터) SHA-256 키, `cache_ttl` 초 보관. 같은 요청이 동시에 와도 실제 호출은 1회. 실패 응답은 캐시하지 않음 |
| 재시도 | `timeout`, `max_retries`. 재시도 대상은 `TIMEOUT`·`NETWORK_ERROR`·`RATE_LIMITED`(429)만. 지수 백오프+지터, `Retry-After` 준수. 401/403/404/400/500 은 재시도 안 함 |
| 오류 정규화 | `SUCCESS`, `SKIPPED_DISABLED`, `SKIPPED_NO_KEY`, `QUOTA_GUARD`, `HTTP_ERROR`, `API_ERROR`, `PARSE_ERROR`, `TIMEOUT`, `NETWORK_ERROR`, `RATE_LIMITED`, `NOT_FOUND`, `UNKNOWN_TOOL`, `INVALID_PARAMS` |
| 마스킹 | `serviceKey=`, `apiKey=`, `token=`, `Bearer …` 및 실제 키 문자열을 `****` 로 치환 |
| MCP 어댑터 | `hub_mcp.py` stdio 서버. 도구 4개(`hub_call`, `hub_report`, `collector_status`, `collector_query`)를 읽기 전용으로 노출 |

## 설치

별도 설치가 없습니다. Python 3.12 이상만 있으면 됩니다.

```powershell
python api_hub.py list
```

## 사용법

```powershell
python api_hub.py list          # 등록된 도구와 상태
python api_hub.py status        # 오늘 사용량·한도
python api_hub.py report        # 연결 상태·마지막 성공·최근 오류 표
python api_hub.py probe         # 활성·키 준비된 도구만 최소 1회 호출
python api_hub.py call local.example.status
```

```python
import api_hub as hub

h = hub.Hub(hub.Registry.from_json("tools.json"))
env = h.call("local.example.status")
print(env["status"], env["data"])
```

## 도구 등록

`tools.json` 에 항목을 추가합니다. 키 값은 쓰지 않고 환경 변수 **이름**만 적습니다.

```json
{
  "tool_id": "datagokr.example",
  "base_url": "https://apis.data.go.kr/EXAMPLE/endpoint",
  "enabled": false,
  "auth_env": "DATA_GO_KR_SERVICE_KEY",
  "auth_param": "serviceKey",
  "daily_limit": 1000,
  "cache_ttl": 21600,
  "allowed_params": ["pageNo", "numOfRows"]
}
```

```powershell
$env:DATA_GO_KR_SERVICE_KEY = "발급받은_키"
```

## 안전 설계

- 상태 저장: `%LOCALAPPDATA%\PersonalApiHub\hub.sqlite3`. **키 값은 저장하지 않습니다**(테스트로 확인).
- 파라미터로 키를 넘기면 거부합니다.
- 등록 단계에서 쓰기 메서드, `http` 외부 주소, URL 내 키를 거부합니다.
- 이 모듈은 **읽기 전용**이며, 원격 서비스에 쓰기 요청을 보내는 기능이 없습니다.

## Live Sync (v0.4.0)

여러 개인 데이터 공급원을 **읽기 전용**으로 한 번에 조회해 하나의 JSON(`api-hub-live.v2`)으로 묶는 하위 명령입니다(`livesync.py`).

- 공급원: 관제 스냅숏 JSON 폴더, ActivityWatch 로컬 API(`127.0.0.1:5600`), Hub 호출 기록 DB, 채용 DB 캐시, Windows 예약 작업 상태, OwnTracks 좌표 없는 요약(HTTP, [계약](OWNTRACKS_SUMMARY_HTTP.md)).
- 공급원마다 `ok/error`, 연결 종류(`real/synthetic/unconnected`), 신선도(TTL)를 따로 표시합니다. 꺼 둔 도구는 장애가 아니라 `unconnected`로 구분합니다.
- 좌표성 키(`lat`·`lon` 등)는 받는 즉시 버리고 개수만 보고합니다. 토큰은 환경 변수 **이름**만 받고 값은 출력·로그에 넣지 않습니다.
- 결과는 임시 파일 → 원자 교체로 저장하고, 잠금 파일로 동시 실행을 막습니다.

```powershell
$env:HUB_LIVESYNC_DIR = "C:\경로\livesync"          # 상태·출력 폴더(선택)
$env:HOMEWAKE_TOKEN   = "<수신 서버 토큰>"              # OwnTracks 요약을 쓸 때만
python api_hub.py livesync --pickle-dir "<스냅숏 폴더>" --owntracks-summary-url "http://<사설망 주소>:<포트>/api/owntracks-summary" run
python api_hub.py livesync status
```

### 성능 기록 (기존 측정 재사용, 이번 릴리스에서 재측정하지 않음)

| 항목 | 개선 전 | 개선 후 |
|---|---|---|
| 첫 실행(cold) | 19.2초 | 2.4초 |
| 무변경 재실행 | 18.3초 | 2.3초 |
| 1파일 변경 후 | 18.4초 | — |
| 메모리(Peak RSS) | 113~115MB | 113~115MB(동일) |

- **입력 규모**: 실제 운영 데이터의 읽기 전용 사본(관제 스냅숏 1개 + Hub 호출 DB 1개) + 실패 공급원 4개가 섞인 상태. 사본 내용은 저장소에 포함하지 않았습니다.
- **원인과 개선**: 16.0초가 실패 공급원 4개의 재시도 대기(백오프)였습니다. 파일 없음·비활성 도구 같은 **결정적 오류는 재시도하지 않고 즉시 확정**하도록 바꿨습니다(`SourceFetchError.retryable`). 공급원 상태 결과는 개선 전과 같습니다.
- **재현 방법**: 존재하지 않는 `--pickle-dir`·`--hub-db` 경로를 주고 `python api_hub.py livesync run`을 실행하면 결정적 오류 경로가 재시도 없이 끝나는 것을 확인할 수 있습니다. 실행 시간은 PowerShell `Measure-Command { python api_hub.py livesync run }`으로 잽니다.
- **측정 환경**: Windows, Python 3.12.0, 2026-12-10. psutil 10ms 폴링 근사치.
- **한계**: 개인 PC 1대에서 잰 값이라 다른 환경의 절대 시간은 다를 수 있습니다. 정상 공급원만 있을 때의 시간은 각 공급원(네트워크·디스크) 응답에 좌우됩니다.

## 테스트

```powershell
python -m unittest discover -s tests -v
```

**63개 통과** (2026-12-10, 약 9초, Live Sync 25개 포함, 외부 네트워크 호출 없음 — 모의 전송과 `127.0.0.1` 모의 서버만 사용).

검증 범위: 등록 거부(쓰기·URL 키·http 외부·중복), 목록에 키 값 미노출, 외부 인증 도구 기본 OFF, 성공 봉투·출처·갱신일, 헤더 인증, 키 없음·비활성·미등록·허용 외 파라미터, 캐시 TTL·우회, 동시 동일 요청 1회, 재시도·백오프·Retry-After, 인증/404 무재시도·마스킹, 네트워크 오류 마스킹, 한도 안전 상한·날짜 초기화, 상태 DB 재시작 유지·키 미저장, MCP stdio 프로토콜.

## 알려진 제한

- Google Sheets 연동은 **사용자가 내려받은 CSV/values JSON** 을 읽는 방식만 포함합니다. OAuth 토큰 발급 기능은 넣지 않았습니다.
- `collector_*` 도구는 이 저장소와 무관한 수집 DB 캐시가 있어야 의미가 있습니다. 없으면 `EMPTY_CACHE` 를 돌려줍니다.
- 동시성이 큰 환경을 검증하지 않았습니다. 개인 PC 규모(분당 수 회)를 가정합니다.
- MCP 클라이언트 등록은 각 클라이언트 문서를 따르세요. 이 저장소는 서버 실행 파일만 제공합니다.

## 만든 방식

요구사항(표준 응답 봉투, 한도·캐시·마스킹 규칙)과 테스트 시나리오는 저자가 정의했고, 구현과 테스트 코드는 AI 코딩 도구와 협업해 작성했습니다. 세부 검증은 `tests/test_api_hub.py` 로 재현할 수 있습니다.

## 라이선스

MIT — [LICENSE](LICENSE)
CodeRabbit review test — 2026-12-30.
