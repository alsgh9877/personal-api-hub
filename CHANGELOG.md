# Changelog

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
