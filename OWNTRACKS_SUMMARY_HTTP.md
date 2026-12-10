# OwnTracks 좌표 없는 요약 HTTP 계약 (`owntracks-summary.v1`)

상태: **구현·실기기 검증 완료(v0.4.0)**. 클라이언트는 `livesync.py`의 `OwnTracksHttpSummaryAdapter`입니다. 서버는 별도 기기(예: 안드로이드 Termux에서 도는 개인 수신 서버)에서 이 계약대로 응답하면 됩니다.

## 왜 HTTP인가

- 위치 수신 DB는 수신 기기 전용 폴더에 있어 PC 쪽 Live Sync가 파일로 직접 읽을 수 없습니다.
- 위치 DB 원본을 공유 폴더로 복사하면 좌표가 노출되므로 쓰지 않습니다.
- 수신 서버의 기존 Bearer 인증을 재사용하고, **좌표 없는 집계만** 주고받습니다.

## 엔드포인트

```
GET /api/owntracks-summary
Authorization: Bearer <토큰>
Accept: application/json
```

- 서버는 읽기 전용 집계만 합니다: 저장 건수, 마지막 수신 시각, 중복 재전송 건수. 실패 시 503으로만 답하고 서버 본체는 유지합니다.

## 응답 (200)

```json
{
  "schemaVersion": "owntracks-summary.v1",
  "ingestionStatus": "LIVE",
  "lastReceivedAt": "2026-12-10T04:51:55+09:00",
  "summary": {
    "stored_points": 1,
    "duplicate_retries": 0
  }
}
```

규칙:

- `ingestionStatus`는 대시보드 계약 값만 씁니다: `LIVE | STALE | DISCONNECTED | PENDING_INTEGRATION`.
- 행이 없거나 마지막 수신 시각이 없으면 `PENDING_INTEGRATION`, `lastReceivedAt: null`.
- 서버가 판정하는 LIVE/STALE 기준은 마지막 수신 후 1800초입니다. 클라이언트도 같은 기준으로 재검산하므로 서버 판정과 달라도 조용히 LIVE로 만들지 않습니다.
- **좌표·위도·경도·구역 이름을 응답에 넣지 않습니다.** 클라이언트도 허용 필드만 복사하고, 좌표성 키가 오면 버린 뒤 개수만 보고합니다(`coordinate_fields_stripped`).

## 오류 응답

| 상황 | HTTP | 클라이언트 판정 |
|---|---|---|
| 토큰 없음/틀림 | 401 `접속 키가 필요합니다.` | 인증 실패(재시도 안 함). 마지막 정상값 유지 |
| Host/Origin 허용 실패 | 403 | 인증 실패로 보고(재시도 안 함) |
| 경로 미구현 | 404 `경로를 찾을 수 없습니다.` | 엔드포인트 없음으로 구분 보고 |
| 서버 내부 오류 | 503 또는 5xx | 재시도 가능 오류로 보고, 백오프 후 다음 실행에서 재시도 |

토큰은 클라이언트에서 환경 변수(`HOMEWAKE_TOKEN` 기본값)만 읽습니다. URL에 인증정보를 embed하거나, 토큰을 명령행 인자·로그·Live Sync 출력에 넣지 않습니다. 토큰이 없으면 요청 자체를 보내지 않습니다.

## 클라이언트 설정

```powershell
$env:HOMEWAKE_TOKEN = "<수신 서버 토큰>"
python api_hub.py livesync --owntracks-summary-url "http://<수신 서버 사설망 주소>:<포트>/api/owntracks-summary" run
```

또는 환경 변수 `HUB_OWNTRACKS_SUMMARY_URL`로 URL을 지정할 수 있습니다. `--owntracks-db`를 함께 줘도 HTTP가 우선합니다. 합성 시험용 `--owntracks-synthetic`은 실서버 연결 시 쓰지 않습니다 (쓰면 MOCK으로 표시됩니다).

## 연결 검증 순서

1. 토큰 없이 조회 → 401 확인 (인증 게이트 확인).
2. 토큰으로 조회 → 200, 위 응답 스키마와 대조. 좌표 키가 없는지 확인.
3. `api_hub.py livesync --owntracks-summary-url … run` → `owntracks_summary` 공급원이 `ok`이고 마지막 수신이 30분 이내면 `LIVE`, 아니면 `STALE`/`PENDING_INTEGRATION`으로 표시되는지 확인. 값·마지막 정상값·미수집·오래됨이 구분되어야 합니다.
4. 토큰을 틀리게 해서 인증 실패 시 마지막 정상값이 유지되는지 확인.
