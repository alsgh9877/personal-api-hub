# Changelog

## [0.4.1] - 2026-12-11

### Changed
- 문서 정정만: 외부 인증 도구는 기본 OFF이고 동봉 루프백 예시만 기본 ON임을 README(국문·영문)와 `tools.json` 설명에 명시했습니다. 동작·예시 설정 변경은 없습니다.

## [0.4.0] - 2026-12-10

### Added
- `livesync` 하위 명령과 `livesync.py`: 개인 데이터 공급원 읽기 전용 집계(`api-hub-live.v2`), 공급원별 상태·연결 종류·신선도, 원자 저장·잠금
- OwnTracks 좌표 없는 요약 HTTP 어댑터와 계약 문서(`OWNTRACKS_SUMMARY_HTTP.md`, `owntracks-summary.v1`)
- 테스트 25개(`tests/test_livesync.py`) — 전체 63개

### Changed
- 결정적 오류는 재시도 없이 즉시 확정(실측 cold 19.2초 → 2.4초). README "성능 기록" 참조

## [0.3.2] - 2026-12-10

### Changed
- 테스트 픽스처의 시트 ID를 합성값으로 교체했습니다. 기능 변경은 없습니다(0.3.1과 동작 동일). 이 버전부터 소스와 Release 첨부가 모두 합성값만 포함합니다.

## [0.3.1] - 2026-12-10

### Added
- 마감일(D-day)을 조회 시점에 재계산하는 `live_deadline` 처리와 관련 회귀 테스트

## 공개 저장소 첫 배포 - 2026-12-09

공개용 첫 배포입니다(이전 표기 `[1.0.0]`은 코드 버전과 맞지 않아 정정했습니다. 당시 코드 상수는 `0.2.0`).

### Added
- `LICENSE` (MIT), `README.en.md`, `.gitignore`
- `tools.json` 을 개인 설정이 없는 예시로 교체

### Removed
- 내부 비교 문서 `INTERFACE.md` — 내용 중 공개 가능한 부분은 README 로 옮김

## [0.3.0] - 2026-12-07

### Added
- 채용 DB 로컬 캐시 갱신 (`cache-import`, `cache-status`), 신선도 표시
- CLI `call` 매개변수 검증

## [0.2.0] - 2026-12-07

### Added
- 상태판(`report`), `probe`, Sheets values JSON 읽기 경로, MCP stdio 어댑터

## [0.1.0] - 2026-12-06

### Added
- 공통 호출 인터페이스, 읽기 전용 등록소, 인증 분리, 한도 보호, 캐시, 재시도, 오류 정규화, 마스킹
