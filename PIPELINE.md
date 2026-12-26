# PIPELINE.md — 태스크 큐

> Codex가 이 파일을 읽고 파이프라인을 자율 실행합니다.
> Claude(PM)가 큐를 관리합니다.

---

## 현재 활성 파이프라인: begonia 폰 운영

> 운영 실행은 [begonia 폰 타이머](./deploy/begonia_phone.md)가 담당한다. Actions 자동 실행은 중지하고 수동 실행만 남겼다. T-012·T-014의 미검증 GHA AC는 완료로 간주하지 않는다.

| 순서 | 티켓 | 상태 | 설명 |
|------|------|------|------|
| 1 | T-001 | 🟢 DONE | 프로젝트 기반 세팅 |
| 2 | T-002 | 🟢 DONE | Google Calendar 연동 |
| 3 | T-003 | 🟢 DONE | Google Maps 대중교통 이동 시간 |
| 4 | T-004 | 🟢 DONE | 출발 시각 계산 + 알림 판단 엔진 |
| 5 | T-005 | 🟢 DONE | 알림 채널 라우팅 + 전송 |
| 6 | T-006 | 🟢 DONE | 중복 알림 방지 (dedup) |
| 7 | T-007 | 🟢 DONE | 알림 스케줄링 재설계 + 배포 (Oracle/GHA) |
| 8 | T-008 | 🟢 DONE | 카카오 Maps 자동차 길찾기 |
| 9 | T-010 | 🟢 DONE | 견고성 + 놓친 알림 catch-up |
| 10 | T-011 | 🟢 DONE | [핫픽스] 당일 추가 일정 미반영 (스냅샷 staleness) |
| 11 | T-012 | ⚪ SUPERSEDED | GHA 실행 빈도 검증을 폰 타이머로 대체; catch-up 코드는 유지 |
| 12 | T-013 | 🟢 DONE | public 안전화: 로그/캐시 민감정보 제거 |
| 13 | T-014 | ⚪ SUPERSEDED | 외부 트리거 대신 폰 타이머 운영 |
| 14 | T-015 | 🟢 DONE | Google 이동 시간 Routes API 전환·폰 실키 확인 |
| 15 | T-017 | 🟢 DONE | 이동 시간 변동 시 중복 알림 방지 |
| 16 | T-009 | 🟢 DONE | occasion별 준비 단계 알림 |
| 17 | T-018 | 🟢 DONE | 대중교통 이동 시간 변동 정책 |
| 18 | T-019 | 🟢 DONE | 캘린더 일부 실패 시 나머지 일정 처리 |
| 19 | T-020 | 🟢 DONE | 제공자 중립 Google 대중교통 경로 안내 |
| 20 | T-021 | 🟢 DONE | 출발 알림 시각·경로 안내 문구 정합성 |
| 21 | T-022 | 🟢 DONE | Google 대중교통 도착 목표 시각 비교 실험 |
| 22 | T-023 | 🟢 DONE | 하루 브리프 1단계: 일정·아침 알림 (가짜 CLI 검증) |
| 23 | T-024 | 🟢 DONE | 하루 브리프 2단계: 출근 기본값 |
| 24 | T-025 | 🟢 DONE | 하루 브리프 3단계: 여행 |
| 25 | T-026 | READY | 여행 일정의 잘못된 날짜 입력 격리. 메모: `core/calendar_service.py`, `tests/test_trip_brief.py`; 날짜 형식 오류·종료일 역전 항목만 건너뛰고 같은 조회의 정상 여행은 유지한다. AC: `python3 -m unittest tests.test_trip_brief` 및 전체 테스트 통과. 야간: OK — 로컬 가짜 Calendar 응답만 사용 |
| 26 | T-027 | READY | Maps 캐시의 잘못된 이동 시간 무시. 메모: `core/maps_service.py`, `tests/test_maps_service.py`; 캐시의 0·음수·불리언 분은 사용하지 않고 API 실패 시 기존 추정값으로 간다. 정상 캐시와 provider 선택은 유지한다. AC: `python3 -m unittest tests.test_maps_service` 및 전체 테스트 통과. 야간: OK — 로컬 캐시 fixture만 사용 |
| 27 | T-028 | READY | 손상된 일정 스냅샷 복구. 메모: `core/scheduler.py`, `tests/test_scheduler.py`; JSON은 유효하지만 plans 필드가 누락·오염된 스냅샷은 재조회 대상으로 처리하고, 정상 TTL 재사용·dedup은 유지한다. AC: `python3 -m unittest tests.test_scheduler` 및 전체 테스트 통과. 야간: OK — 임시 스냅샷만 사용 |
| 28 | T-029 | READY | Telegram 2xx 응답의 실패 판정. 메모: `core/notifier.py`, `tests/test_notifier.py`; HTTP 200이어도 Telegram JSON `ok:false`·깨진 응답이면 성공으로 기록하지 않고 오류 본문은 로그에 싣지 않는다. Discord 204 성공은 유지한다. AC: `python3 -m unittest tests.test_notifier` 및 전체 테스트 통과. 야간: OK — 가짜 HTTP 응답만 사용 |
| 29 | T-030 | 🟢 DONE | 아침·짐 브리프의 잘못된 시각 설정 처리 |
| 30 | T-031 | 🟢 DONE | dedup 저장 상태 회귀 검사 |
| 31 | T-032 | 🟢 DONE | 알림 채널 설정 오류를 명확히 처리 |
| 32 | T-033 | 🟢 DONE | 운영 문서의 오래된 배포 설명 정정 |
| 33 | T-034 | READY | 잘못된 일반 일정 날짜 격리. 메모: `core/calendar_service.py`, `tests/test_calendar_service.py`; 일반 timed 이벤트의 잘못된 `start.dateTime` 또는 `end.dateTime` 한 건이 같은 응답의 정상 일정을 막지 않게 한다. T-026 이후. AC: `python3 -m unittest tests.test_calendar_service` 및 전체 테스트 통과. 야간: OK — 가짜 Calendar 응답만 사용 |
| 34 | T-035 | READY | 지도 API 비유한 소요 시간 방어. 메모: `core/maps_service.py`, `tests/test_maps_service.py`; Google `NaN`·`Infinity` duration과 Kakao 비유한·불리언 duration을 캐시하지 않고 기존 캐시→추정 fallback을 따른다. T-027 이후. AC: `python3 -m unittest tests.test_maps_service` 및 전체 테스트 통과. 야간: OK — 가짜 HTTP 응답만 사용 |
| 35 | T-036 | READY | 코디 요약의 비정상 체감 온도 무시. 메모: `core/daily_brief.py`, `tests/test_daily_brief.py`; CLI `summary.feels_min/max`가 불리언·NaN·무한대면 숫자 온도로 표시하지 않고 텍스트 첫 줄로 fallback한다. 정상 수치와 원문 비노출 유지. AC: `python3 -m unittest tests.test_daily_brief` 및 전체 테스트 통과. 야간: OK — 가짜 CLI 응답만 사용 |
| 36 | T-037 | READY | 설정 루트·섹션 형식 오류 정리. 메모: `shared/config/runtime_config.py`, `tests/test_runtime_config.py`; YAML 루트 또는 `user`·`notification` 섹션이 목록·문자열이면 원시 AttributeError 대신 필드명 있는 설정 오류로 종료한다. T-032 동작 유지. AC: `python3 -m unittest tests.test_runtime_config` 및 전체 테스트 통과. 야간: OK — 임시 설정 fixture만 사용 |
| 37 | T-038 | READY | 출발 판단 경계 회귀 검사. 메모: `tests/test_departure_engine.py` 중심; 알림 창 양쪽 경계의 포함·1초 초과 제외, 시간대 변환, 출발 시각 정렬을 가짜 Maps 값으로 검증하고 발견된 결함만 `core/departure_engine.py`에서 수정한다. AC: `python3 -m unittest tests.test_departure_engine` 및 전체 테스트 통과. 야간: OK — 가짜 지도 결과만 사용 |
| 38 | T-039 | READY | 전송 실패 로그의 원문 오류 차단. 메모: `main.py`, `tests/test_main_privacy.py`; 전송 결과의 `error` 문자열에 URL·일정명·주소가 섞여도 stderr에 원문을 싣지 않고 채널·안전한 실패 분류만 남긴다. 기존 종료 코드 1과 해시 ID 유지. AC: `python3 -m unittest tests.test_main_privacy` 및 전체 테스트 통과. 야간: OK — 가짜 전송 결과만 사용 |
| 39 | T-040 | READY | 일일 브리프 README 누락 보충. 메모: `README.md` Daily Brief 절에 여행 전날 짐·여행 중 아침 발송 조건, `packing_time` 기본값, 여행 중 집 도시 브리프 생략을 현재 `core/daily_brief.py` 동작대로 기술한다. 코드·설정 변경 없음. AC: `python3 -m unittest tests.test_trip_brief` 및 `git diff --check` 통과. 야간: OK — 문서만 수정 |
| 40 | T-041 | READY | 과거 폰 인계서의 완료 항목 명시. 메모: `deploy/begonia_phone.md` 2~4절의 2026-11-14 관찰·미해결 목록을 과거 기록으로 분명히 표시하고 T-017~T-020 완료 및 T-016 보류 링크를 붙인다. 운영 명령·설정 변경 없음. AC: `python3 -m unittest discover -s tests` 및 `git diff --check` 통과. 야간: OK — 문서만 수정 |
| 41 | T-042 | READY | SPEC 구현 단계와 현 운영 상태 정합화. 메모: `SPEC.md` 9절의 구 Railway·텔레그램 단일 채널 티켓 설명을 이력으로 표시하고 현재 Phase의 폰 타이머·선택 채널·T-016 보류를 `PIPELINE.md` 기준으로 짧게 명시한다. 기능 요구·설정 변경 없음. AC: `python3 -m unittest discover -s tests` 및 `git diff --check` 통과. 야간: OK — 문서만 수정 |
| 42 | T-043 | READY | Discord 메시지 길이 경계 검사. 메모: `core/notifier.py`, `tests/test_notifier.py`; 긴 코디 추가 문구가 있을 때 Discord payload가 2000자를 넘지 않게 하고 Telegram 본문과 알림 키는 유지한다. T-029 이후. AC: `python3 -m unittest tests.test_notifier` 및 전체 테스트 통과. 야간: OK — 가짜 HTTP 응답만 사용 |

**현재 후속 작업**: T-023~T-025 구현과 11/30 후속 결정, T-030~T-033은 완료됐다. 12/01~12/02의 T-026~T-029 및 T-034~T-043은 같은 begonia 폰 운영 Phase 안의 오프라인 견고성·회귀 검사·문서 정합성 작업이다. 각 행의 메모가 범위와 AC이며, 실행기는 시작 전 해당 행으로 `tickets/T-XXX.md`를 작성한 다음 `current-task.md` 심링크를 갱신한다. 공통 완료 명령은 `python3 -m unittest discover -s tests`, `python3 -m compileall -q core main.py`, `git diff --check`다. weather-outfit-bot 실키·폰 수신 검증은 별도 대기다. `arrivalTime` 운영 적용은 T-022의 제한적 결과만으로 결정하지 않는다. T-016 카카오 대중교통 전환 여부는 별도 결정.

> T-016(카카오 대중교통 전환)은 보류한다. Google Routes의 대중교통 경로·단계가 폰에서 확인됐고, T-018에서 출발 시각의 보수적 유지 정책을 적용했다. T-015의 3개 경로 시험에서는 카카오 추천 경로와 Google의 소요 시간 차이가 1~3분이었지만, 포괄적인 품질 검증은 아니다. 전환한다면 소요 시간 계산에 선택한 동일 경로의 승하차·환승·도보 단계를 알림에 간단히 표시하고 카카오맵 길찾기 링크를 제공한다.

---

## 대시보드 Queue

<!-- QUEUE:START -->
| ID | 제목 | 담당 | 상태 | 의존 | 메모 |
|----|------|------|------|------|------|
| T-001 | 프로젝트 기반 세팅 | Codex | DONE | - |  |
| T-002 | Google Calendar 연동 | Codex | DONE | T-001 |  |
| T-003 | Google Maps 대중교통 이동 시간 | Codex | DONE | T-001 |  |
| T-004 | 출발 시각 계산 + 알림 판단 엔진 | Codex | DONE | T-002, T-003 |  |
| T-005 | 알림 채널 라우팅 + 전송 | Codex | DONE | T-004 |  |
| T-006 | 중복 알림 방지 (dedup) | Codex | DONE | T-005 |  |
| T-007 | 알림 스케줄링 재설계 + 배포 | Codex | DONE | T-006 |  |
| T-008 | 카카오 Maps 자동차 길찾기 | Codex | DONE | T-007 |  |
| T-010 | 견고성 + 놓친 알림 catch-up | Codex | DONE | T-007 |  |
| T-011 | [핫픽스] 당일 추가 일정 미반영 (스냅샷 staleness) | Codex | DONE | T-010 |  |
| T-012 | GHA 실행 신뢰성 (빈도↑ + catch-up 보강) | Codex | SUPERSEDED | T-010, T-011 |  |
| T-013 | public 안전화: 로그/캐시 민감정보 제거 | Codex | DONE | T-012 |  |
| T-014 | 외부 트리거 (cron-job.org → workflow_dispatch) | Codex+사용자 | SUPERSEDED | T-012, T-013 |  |
| T-015 | Google 이동 시간 Routes API 전환 | and-to-server | DONE | - |  |
| T-017 | 이동 시간 변동 시 중복 알림 방지 | Codex | DONE | T-015 |  |
| T-009 | occasion별 준비 단계 알림 | Codex | DONE | T-017 |  |
| T-018 | 대중교통 이동 시간 변동 정책 | Codex | DONE | T-017 |  |
| T-019 | 캘린더 일부 실패 시 나머지 일정 처리 | Codex | DONE | - |  |
| T-020 | 제공자 중립 Google 대중교통 경로 안내 | Codex | DONE | T-018, T-019 |  |
| T-021 | 출발 알림 시각·경로 안내 문구 정합성 | Codex | DONE | T-018, T-020 |  |
| T-022 | Google 대중교통 도착 목표 시각 비교 실험 | Codex | DONE | T-020, T-021 |  |
| T-023 | 하루 브리프 1단계: 일정·아침 알림 | Codex | DONE | T-022 |  |
| T-024 | 하루 브리프 2단계: 출근 기본값 | Codex | DONE | T-023 |  |
| T-025 | 하루 브리프 3단계: 여행 | Codex | DONE | T-023 |  |
| T-024-1 | [후속 FOLLOWUP] 하루 브리프 2단계: 출근 기본값 | - | DONE | T-024 | **사용자 결정(디스코드 11/30):** (1) A 출근일엔 아침 브리프 항상 보내기 **11/30 원 티켓 닫힘 알림(T-024)** |
| T-025-1 | [후속 FOLLOWUP] 하루 브리프 3단계: 여행 | - | DONE | T-025 | **사용자 결정(디스코드 11/30):** (2) A 종료가 다음날 00:00이면 하루로 보기 **11/30 원 티켓 닫힘 알림(T-025)** |
| T-025-2 | [후속 DEPLOY-WAIT] 하루 브리프 3단계: 여행 | - | DONE | T-025 / 11/30 총괄이 기록 문서 충돌만 풀어 main 반영(439da54, 테스트 118 OK) |  |
| T-025-3 | [후속 QA-FAIL] 하루 브리프 3단계: 여행 | - | DONE | T-025-1 **11/30 원 티켓 T-025 닫힘 → 자동으로 닫음** |  |
| T-024-2 | [후속 FOLLOWUP] 하루 브리프 2단계: 출근 기본값 | - | DONE | T-024-1 | **사용자 결정(디스코드 11/30):** (1) B 아침 발송 성공 시 한 줄 문구로 줄인다 (2) A 설정 그대로 둔다 **11/30 원 티켓 닫힘 알림(T-024)** |
| T-024-3 | [후속 FOLLOWUP] 하루 브리프 2단계: 출근 기본값 | - | DONE | T-024-2 | **사용자 결정(디스코드 11/30):** (3) A 지금처럼 둔다(드문 경우) **11/30 원 티켓 닫힘 알림(T-024)** |
| T-024-4 | [후속 DEPLOY-WAIT] 하루 브리프 2단계: 출근 기본값 | - | DONE | T-024-1 / 11/30 총괄이 main.py 조건 충돌(여행 중 생략+출근일 발송)을 합쳐 main 반영(67c21ba) |  |
| T-024-5 | [후속 DEPLOY-WAIT] 하루 브리프 2단계: 출근 기본값 | - | DONE | T-024-2 / 11/30 총괄이 main을 합치고 출근일 아침 브리프(T-024-1)와 겹친 테스트 전제를 고쳐 main 반영 |  |
| T-026 | 여행 일정의 잘못된 날짜 입력 격리 | Codex | DONE | T-025 |  |
| T-027 | Maps 캐시의 잘못된 이동 시간 무시 | Codex | DONE | - |  |
| T-028 | 손상된 일정 스냅샷 복구 | Codex | DONE | - |  |
| T-029 | Telegram 2xx 응답의 실패 판정 | Codex | DONE | - |  |
| T-030 | 아침·짐 브리프의 잘못된 시각 설정 처리 | Codex | DONE | T-025 |  |
| T-031 | dedup 저장 상태 회귀 검사 | Codex | DONE | - |  |
| T-032 | 알림 채널 설정 오류를 명확히 처리 | Codex | DONE | - |  |
| T-033 | 운영 문서의 오래된 배포 설명 정정 | Codex | DONE | - |  |
| T-026-1 | [후속 QA-FAIL] 여행 일정의 잘못된 날짜 입력 격리 | - | DONE | T-026 **12/02 원 티켓 T-026 닫힘 → 자동으로 닫음** |  |
| T-027-1 | [후속 QA-FAIL] Maps 캐시의 잘못된 이동 시간 무시 | - | DONE | T-027 **12/02 원 티켓 T-027 닫힘 → 자동으로 닫음** |  |
| T-028-1 | [후속 QA-FAIL] 손상된 일정 스냅샷 복구 | - | DONE | T-028 **12/02 원 티켓 T-028 닫힘 → 자동으로 닫음** |  |
| T-029-1 | [후속 QA-FAIL] Telegram 2xx 응답의 실패 판정 | - | DONE | T-029 **12/02 원 티켓 T-029 닫힘 → 자동으로 닫음** |  |
| T-030-1 | [후속 DEPLOY-WAIT] 아침·짐 브리프의 잘못된 시각 설정 처리 | - | DONE | T-030 |  |
| T-031-1 | [후속 DEPLOY-WAIT] dedup 저장 상태 회귀 검사 | - | DONE | T-031 |  |
| T-032-1 | [후속 DEPLOY-WAIT] 알림 채널 설정 오류를 명확히 처리 | - | DONE | T-032 |  |
| T-033-1 | [후속 DEPLOY-WAIT] 운영 문서의 오래된 배포 설명 정정 | - | DONE | T-033 |  |
| T-034 | 잘못된 일반 일정 날짜 격리 | Codex | DONE | T-026 |  |
| T-035 | 지도 API 비유한 소요 시간 방어 | Codex | DONE | T-027 |  |
| T-036 | 코디 요약의 비정상 체감 온도 무시 | Codex | DONE | - |  |
| T-037 | 설정 루트·섹션 형식 오류 정리 | Codex | DONE | T-032 |  |
| T-038 | 출발 판단 경계 회귀 검사 | Codex | DONE | - |  |
| T-039 | 전송 실패 로그의 원문 오류 차단 | Codex | DONE | - |  |
| T-040 | 일일 브리프 README 누락 보충 | Codex | DONE | - |  |
| T-041 | 과거 폰 인계서의 완료 항목 명시 | Codex | DONE | - |  |
| T-042 | SPEC 구현 단계와 현 운영 상태 정합화 | Codex | DONE | - |  |
| T-043 | Discord 메시지 길이 경계 검사 | Codex | DONE | T-029 |  |
| T-037-1 | [후속 QA-FAIL] 설정 루트·섹션 형식 오류 정리 | - | DONE | T-037 | **사용자 결정(디스코드 12/05): 회장 지시(12/05): T-037이 QA 불합격 뒤 범위가 그대로라 막혀 있었다. T-037은 이미 DONE이라 범위를 되돌리지 않고, 후속 티켓인 T-037-1을 T-037의 수정 범위로 삼아 주간 큐에서 진행한다. 범위는 T-037-1의 QA 지적 사항을 반영하는 것이다. 대상은 `shared/config/runtime_config.py`의 `load_settings`와 `_parse_simple_yaml`, 그리고 `tests/test_runtime_config.py`다. YAML 루트 또는 `user`·`notification` 섹션이 목록·문자열·블록 스칼라·인라인 형식이면, 원시 AttributeError나 ValueError 대신 필드명이 있는 RuntimeError로 종료하게 한다. 이때 PyYAML 경로와 `_parse_simple_yaml` 폴백 경로가 같은 오류 문구를 내야 한다. 구현자는 먼저 현재 코드에서 QA 지적 항목이 아직 재현되는지 확인하고, 재현되는 것만 고친다. 재현 테스트는 임시 설정 fixture와 가짜 값만 쓴다. T-032의 채널 설정 동작(기본값 discord, `get_enabled_channels`)은 그대로 둔다. 하지 않을 것: 운영 설정·API 키 변경, 새 설정 항목 추가, 설정 로더 구조 개편. AC: `python3 -m unittest tests.test_runtime_config`와 전체 테스트가 통과한다. 이 기록은 반영 시점 코드와 PIPELINE.md를 근거로 했다. `tickets/T-037.md`, `tickets/T-037-1.md`, `tickets/T-037-1-report.md`는 이 worktree에 없어서 QA 지적 원문은 읽지 못했다. 그래서 위 범위는 코드 기준으로 구체화한 것이다. 원문이 이 범위와 다르면 T-037-1의 QA 리포트가 우선한다.** **12/05 원 티켓 T-037 닫힘 → 자동으로 닫음** |
| T-040-1 | [후속 QA-FAIL] 일일 브리프 README 누락 보충 | - | DONE | T-040 **12/02 원 티켓 T-040 닫힘 → 자동으로 닫음** |  |
| T-044 | 아침 브리프 미발송·실패를 조용히 넘기지 않고 알림 + 건너뜀 사유 로그 보강 | Codex | DONE | - | - |
| T-045 | 운영 확인: 12/09 아침 브리프 미발송 원인 확정과 12/10 아침 실제 발송 확인 | Codex | DONE | - | - |
| T-044-1 | [후속 FOLLOWUP] 아침 브리프 미발송·실패를 조용히 넘기지 않고 알림 + 건너뜀 사유 로그 보강 | - | DONE | T-044 | **주간 근무 2026-12-09 자동 등록** — QA 통과 후 사용자 판단 필요 3건 — (1) 캘린더 오류 알림이 일정 있는 설계상 브리프 없음 날에도 갈 수 있음(오류 시점엔 판정 불가) (관찰) / (2) 아침 브리프 전송 자체가 실패하면 여전히 stderr·종료 코드 1뿐이고 사용자 알림이 없음 [A 이번엔 그대로 두기 / B 별도 티켓으로 알림 추가 · 추천 A — 전송이 막힌 상황이면 같은 웹훅 알림도 실패할 가능성이 큼] / (3) 12/09 실제 원인 확정을 위한 폰 운영 확인 티켓(타이머·`OUTFIT_BRIEF_CMD`·웹훅 확인)이 아직 필요함 (관찰) **사용자 결정(디스코드 12/13):** (2) A 이번엔 그대로 두기 **사용자 결정(디스코드 12/13): A로 확정한다. 아침 브리프 전송 자체가 실패하면 현재의 채널별 실패 로그와 공통 오류 로그를 남기고 종료 코드 1을 반환한다. 별도 사용자 알림을 추가하지 않고 T-044-1을 닫는다.** |
| T-046 | 대중교통 이동 시간 계획값 이상치 방지 (새벽 조회 134분 고정 문제) | Codex | DONE | - | - |
| T-046-1 | [후속 FOLLOWUP] 대중교통 이동 시간 계획값 이상치 방지 (새벽 조회 134분 고정 문제) | - | DONE | T-046 | **주간 근무 2026-12-09 자동 등록** — QA 통과 후 사용자 판단 필요 3건 — (1) 실제 134분이 어느 조회에서 나왔는지 폰 스냅샷·로그로 확인 [A 운영 확인 티켓 등록 / B 등록하지 않음 · 추천 A — 이번 패치가 실제 원인을 막는지 실측으로 확인할 수 있음] / (2) 임계값(1.5배, +30분, 첫 조회 상한 120분)은 추측값이고, 실제로 120분을 넘는 장거리 첫 조회는 30분으로 대체돼 출발이 늦어질 수 있음 (관찰) / (3) 기존 trusted 134에 정상 100이 들어오면 이상치로 보지 않아 134가 유지됨(테스트 `test_prior_high_trusted_with_high_normal_lookup_is_kept`에 고정) (관찰) **사용자 결정(디스코드 12/09):** (1) A 운영 확인 티켓 등록 **12/09 원 티켓 닫힘 알림(T-046)** |
| T-047 | 출발 직전 이동 시간 재확인(실시간 경로 재확인) | Codex | DONE | - | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "실시간 경로 재확인, 비용·정확도 비교, 폰 자체 알림 등의 아이디어는 후보일 뿐 일정이 확정된 로드맵이 아니다."** **사용자 결정(디스코드 12/23):** (1) A 진행 |
| T-048 | Google·Kakao 경로 비용·정확도 비교 측정 | Codex | DONE | - | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "실시간 경로 재확인, 비용·정확도 비교, 폰 자체 알림 등의 아이디어는 후보일 뿐 일정이 확정된 로드맵이 아니다."** **사용자 결정(디스코드 12/23):** (1) A 진행 |
| T-050 | 코디 알림을 개인 비서(PCA)에 발송 전 확인·발송 후 기록 | Codex | DONE | - | **2026-12-23 회장 승인(PCA 우선).** 할 것: 환경변수 `PCA_CMD`가 있을 때만 하루 비서 코디 알림(옷 입기·아침 브리프) 발송 전에 `allow`, 성공 뒤 `sent`를 subprocess로 부른다(stdin·stdout JSON 하나씩, 각 10초). `allow` 입력은 kind=outfit_alert·메시지마다 안정적인 entity_id·topic·priority이고, 응답 allow=false면 보내지 않는다. 웹훅에 `?wait=true`를 붙여 응답의 id를 message_id, channel_id를 channel로, allow가 준 rec_id와 함께 `sent`에 넘긴다. PCA 실패·시간 초과·형식 오류여도 알림은 그대로 보내고 `sent`만 생략한다. `sent` 실패로 다시 보내지 않는다. `PCA_CMD`가 없으면 지금과 완전히 같다. 하지 않을 것: 출발 알림 등 다른 알림 변경, 개인 텍스트·웹훅 주소를 인자나 로그에 남기기, 폰 설정 변경. 완료 기준: 가짜 PCA 명령과 가짜 웹훅으로 허용·거부·실패·시간 초과·ID 누락·미설정 시험 통과, `.env.example`과 README에 `PCA_CMD` 설명. |
| T-049 | 카카오 대중교통 전환(T-016) 재개 여부 결정 | Codex | SPLIT | 비교 측정(위 2번) 결과, 사용자 결정 | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "T-016 카카오 대중교통 전환은 보류 중이다."** **사용자 결정(디스코드 12/23):** (1) A 진행 |
| T-049a | 카카오 대중교통 응답 요약 파서(운영에 연결하지 않음) | Codex | DONE | - | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "T-016 카카오 대중교통 전환은 보류 중이다."** **사용자 결정(디스코드 12/23):** (1) A 진행 |
| T-049b | T-016 전환 여부 결정 기록 | Codex | DONE | 비교 측정(위 2번) 결과, 사용자 결정 | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "T-016 카카오 대중교통 전환은 보류 중이다."** **사용자 결정(디스코드 12/23):** (1) A 진행 **(총괄 자동 결정 — 추천안):** (1) B 보류(전환하지 않음) |
| T-049c | 카카오 대중교통 제공자 연결, 단계 안내, 카카오맵 링크 | Codex | READY | T-049b | - **로드맵 자동 계획 12/23 — 근거 ROADMAP.md: "T-016 카카오 대중교통 전환은 보류 중이다."** **사용자 결정(디스코드 12/23):** (1) A 진행 **(총괄 자동 결정 — 추천안):** (1) B 전환 보류, 현행 유지 **(총괄 자동 결정 — 추천안):** (1) A 범위를 고쳐 다시(메모로 PM에게) |
| T-047-1 | [후속 FOLLOWUP] 출발 직전 이동 시간 재확인(실시간 경로 재확인) | - | DONE | T-047 | **주간 근무 2026-12-23 자동 등록** — QA 통과 후 사용자 판단 필요 3건 — (1) 알림 발송 뒤 이동 시간이 늘어도 지금은 재알림이 없음. 정정 알림을 보낼지? [A 크게 늘면 정정 알림 1회 / B 현행 유지(재알림 없음) · 추천 B — 사용자에게 보이는 발송이 늘고 중복 방지(T-017) 정책과 충돌함] / (2) TTL을 켠 뒤 재확인 구간에서 전체 일정이 재구축되어 일정 수만큼 Maps 호출이 늘어남. 일정별 부분 재조회를 할지? [A 일정별 부분 재조회 티켓 등록 / B 보류(운영 TTL=0이라 영향 없음) · 추천 B — 운영값이 0이라 호출량이 늘지 않고, TTL을 켤 때 다시 판단하면 됨] / (3) 이번 변경은 운영값(`snapshot_ttl_minutes: 0`)에서 동작이 달라지지 않음. 출발 직전 재확인은 이미 매 실행 이뤄지고 있었음 (관찰) **사용자 결정(디스코드 12/23):** (1) A 크게 늘면 정정 알림 1회 (2) B 보류(운영 TTL=0이라 영향 없음) **12/23 원 티켓 닫힘 알림(T-047)** |
| T-049a-1 | [후속 FOLLOWUP] 카카오 대중교통 응답 요약 파서(운영에 연결하지 않음) | - | DONE | T-049a | **주간 근무 2026-12-23 자동 등록** — QA 통과 후 사용자 판단 필요 3건 — (1) T-048 카카오 대중교통 실측(폰에서 실행)을 승인할지 결정 필요 [A 승인, 실측 진행 / B 보류, 현행 Google 유지 · 추천 A — 파서가 준비돼 있고 전환 여부는 실측 없이 결정할 수 없음] / (2) `transport.*.api` 설정값을 코드가 읽지 않고 `_select_provider`가 하드코딩돼 있음 (조각 3에서 설정 연결 필요, Maps 폴백 정책 변경) (관찰) / (3) 파서가 따르는 응답 필드는 2026-11-13 T-015 기록뿐이라 실제 응답과 맞는지 미확인 (관찰) **사용자 결정(디스코드 12/23):** (1) A 승인, 실측 진행 |
| T-049a-2 | [후속 FOLLOWUP] 카카오 대중교통 응답 요약 파서(운영에 연결하지 않음) | - | DONE | T-049a-1 | **주간 근무 2026-12-23 자동 등록** — (1) T-048 카카오 대중교통 실측(폰 실행)을 승인할지? [A 승인, 실측 진행 / B 보류, 현행 Google 유지 · 추천 A — 파서는 준비돼 있고 전환 여부는 실측 없이 결정할 수 없음] / (2) `transport.*.api` 설정을 코드가 읽지 않고 `_select_provider`가 하드코딩돼 있음. 설정 연결은 T-049c(Maps 폴백 정책 변경)에서 다룸 (관찰) / (3) 파서가 따르는 응답 필드는 T-015(2026-11-13) 기록뿐이라 실제 응답과 맞는지 미확인. T-048 실측에서 확인 (관찰) **(PM 결정 — 위험 낮음·추천안):** (1) A 승인, 실측 진행 <!--pm:["smart\u002ddeparture","T\u002d049a\u002d2",{"1":{"A":"승인, 실측 진행","B":"보류, 현행 Google 유지"}},{"1":"A"}]--> **12/23 원 티켓 닫힘 알림(T-049a)** |
| T-050-1 | [후속 FOLLOWUP] 코디 알림을 개인 비서(PCA)에 발송 전 확인·발송 후 기록 | - | DONE | T-050 | **주간 근무 2026-12-23 자동 등록** — (1) 브리프가 allow:false일 때 dedup에 기록되지 않아 08:00~08:45 창에서 5분마다 allow가 다시 불린다. 지시서에서 알려진 한계로 미리 수용한 사항이다. PCA가 같은 entity_id에 같은 답을 주는 것이 전제이다. (관찰) / (2) allow와 sent에 각 10초 제한이 있지만 실행 전체 시간 예산은 없다. 알림이 여러 건이면 5분 주기 안에서 누적될 수 있다. (관찰) / (3) PCA의 실제 allow/sent 필드명과 서브커맨드 방식은 가정(`allow`, `rec_id`, `topic=outfit`, `priority=normal`)이다. 폰의 실제 PCA 명령과 맞는지 확인이 필요하다. 어긋나도 알림은 나가고 sent만 빠진다. (관찰) / (4) 준비 알림이 allow:false이면 코디 본문만 빼고 준비 알림은 보낸다. 이 방식이 맞는지 정해야 한다. [A 코디 본문만 빼고 발송 (현재) / B 준비 알림 전체를 보내지 않음 · 추천 A — 준비 알림 누락을 막고 dedup도 정상 기록된다] **(PM 결정 — 위험 낮음·추천안):** (4) A 코디 본문만 빼고 발송 (현재) <!--pm:["smart\u002ddeparture","T\u002d050\u002d1",{"4":{"A":"코디 본문만 빼고 발송 (현재)","B":"준비 알림 전체를 보내지 않음"}},{"4":"A"}]--> **12/23 원 티켓 닫힘 알림(T-050)** |
| T-051 | [버그] PCA 발송 기록(`sent`)에 `topic`이 빠져 거절됨 | Codex | DONE | T-050 | **2026-12-23 총괄 터미널 발견.** 실제 PCA CLI로 시험: `allow`는 통과하지만 `sent`는 종료 코드 2 `invalid request`. PCA 규격은 `rec_id`·`channel`·`message_id`·`topic`이 모두 필수인데 `core/pca.py`의 `pca_sent`가 `topic`을 보내지 않는다. 할 것: `pca_sent`가 `allow` 때와 같은 `topic`을 함께 보내고, 시험용 가짜 PCA도 네 값이 모두 있는지 검사하게 고친다(지금 가짜는 빠진 값을 잡지 못했다). README의 `sent` 설명도 고친다. 하지 않을 것: `.env`에 `PCA_CMD` 켜기, 출발 계산 변경. 이 티켓이 끝나야 폰에서 켠다. |
| T-053 | 코디 알림의 PCA 확인·기록에 날씨 조회 시각과 근거 전달 | Codex | DONE | - | **2026-12-24 총괄 등록.** 할 것: 코디 명령 응답 `summary`에 `weather_at`(시간대 포함 ISO-8601)이 있으면 `allow` 요청의 `context_at`으로 넘기고, `sent`에는 `summary` 객체 `{outer, feels_min_c, feels_max_c}` 중 있는 값만 넣는다(값이 하나도 없으면 `summary`를 생략, null 금지). 값이 없거나 형식이 틀리면 지금 동작 그대로. `CONTEXT_OUTDATED`로 allow:false가 오면 기존 allow:false 처리와 같게 한다. 가짜 PCA 시험. 하지 않을 것: 실제 일정·장소를 PCA에 전달, 출발 계산 변경, `.env` 변경. |
| T-052 | 폰 자체 알림 채널 추가(로컬 알림) | Codex | CLOSED | - | - **로드맵 자동 계획 12/24 — 근거 ROADMAP.md: "실시간 경로 재확인, 비용·정확도 비교, 폰 자체 알림 등의 아이디어는 후보일 뿐 일정이 확정된 로드맵이 아니다."** **사용자 결정(디스코드 12/24):** (1) B 안 함 |
| T-049b-1 | [후속 FOLLOWUP] T-016 전환 여부 결정 기록 | - | DONE | T-049b | **주간 근무 2026-12-24 자동 등록** — (1) 보류 중인 T-049c 티켓을 어떻게 둘지 [A HOLD로 두고 재요청 때 재개 / B 취소 처리하고 필요하면 새로 등록 · 추천 A — 문서만 바꾸면 되고 파서·양식 자산과 연결돼 있어 되돌리기 쉬움] **(PM 결정 — 위험 낮음·추천안):** (1) A HOLD로 두고 재요청 때 재개 <!--pm:["smart\u002ddeparture","T\u002d049b\u002d1",{"1":{"A":"HOLD로 두고 재요청 때 재개","B":"취소 처리하고 필요하면 새로 등록"}},{"1":"A"}]--> **12/24 원 티켓 닫힘 알림(T-049b)** |
| T-049b-2 | [후속 FOLLOWUP] T-016 전환 여부 결정 기록 | - | DONE | T-049b-1 | **주간 근무 2026-12-24 자동 등록** — (1) DAY_QUEUE.md에 T-049c가 남아 있어 HOLD 상태에서도 주간 실행기가 꺼낼 수 있다. 큐에서 뺄지 정해야 한다. [A desk에서 T-049c를 큐에서 제거 / B 그대로 두고 실행기가 HOLD를 건너뛰는지 확인 · 추천 A — 시작 조건이 미충족이라 실행되면 의도와 어긋난다.] **(PM 결정 — 위험 낮음·추천안):** (1) A desk에서 T-049c를 큐에서 제거 <!--pm:["smart\u002ddeparture","T\u002d049b\u002d2",{"1":{"A":"desk에서 T\u002d049c를 큐에서 제거","B":"그대로 두고 실행기가 HOLD를 건너뛰는지 확인"}},{"1":"A"}]--> **12/24 원 티켓 닫힘 알림(T-049b)** **사용자 결정(디스코드 12/24): 사용자 답 (1) A: 기존 후속 티켓을 정리하고 다시 판단한다. 검토 결과: (a) T-049b-1이 이미 T-049c를 HOLD로 확정했다. PIPELINE.md:139 상태 HOLD, tickets/T-049c.md 상태 절에 재개 조건이 있다. (b) 이 티켓(T-049b-2)의 남은 일은 DAY_QUEUE.md:8의 `- T-049c` 한 줄을 빼는 것뿐이다. 이것은 코드나 설정 변경이 아니고, DAY_QUEUE.md는 desk가 관리하는 파일이라 별도 구현 실행이 필요 없다. (c) 후속 티켓을 더 만들지 않는다. T-049c는 HOLD를 유지하고 주간 큐에서 뺀다. 재개 조건은 T-049c 문서 그대로다: 사용자가 실측을 승인하고 전환을 결정하며 익명화한 응답 샘플을 확보한 뒤 PIPELINE.md의 T-049c 행을 READY로 되돌리고 큐에 다시 넣는다. 이 티켓은 닫고 큐에 넣지 않는다.** |
| T-054 | 출발 알림을 코디·브리프 조회보다 먼저 발송 | Codex | DONE | - | - **로드맵 자동 계획 12/26 — 근거 GOALS.md: "지도나 다른 봇이 응답하지 않아도 출발 알림은 제때 나가게 한다."** |
| T-055 | 여러 일정의 지도 조회에 실행당 대기 시간 상한 적용 | Codex | DONE | - | - **로드맵 자동 계획 12/26 — 근거 GOALS.md: "지도나 다른 봇이 응답하지 않아도 출발 알림은 제때 나가게 한다."** |
| T-056 | 놓친 준비 단계를 건너뛸 때 코디 안내 누락 방지 | Codex | DONE | - | - **로드맵 자동 계획 12/26 — 근거 GOALS.md: "준비·출발·코디 알림이 겹치거나 빠지지 않게 한다."** |
| T-056-1 | [후속 FOLLOWUP] 놓친 준비 단계를 건너뛸 때 코디 안내 누락 방지 | - | HOLD | T-056 | **주간 근무 2026-12-26 자동 등록** — QA 통과 후 사용자 판단 필요 1건 — (1) 최신 준비 알림 전송 실패 후 재시도 시 코디도 유지할까요? [A 별도 티켓으로 재시도 시 코디 유지 / B 현재 동작 유지 · 추천 A — 전송 실패로 인한 코디 누락까지 예방] |
| T-057 | 출발 시각에 뒤늦은 준비 알림이 함께 나가는 문제 방지 | Codex | TODO | T-054, T-056 | - **로드맵 자동 계획 12/26 — 근거 GOALS.md: "준비·출발·코디 알림이 겹치거나 빠지지 않게 한다."** |
<!-- QUEUE:END -->

---

## 자율 실행 규칙

### 티켓 N 시작 전
1. `current-task.md` → `tickets/T-00N.md` 심링크 업데이트
2. `git status`로 레포 확인
3. `git checkout -b feature-T-00N-설명`

### 파이프라인 중단 조건
- AC ❌ 항목 존재
- 환경변수 누락으로 테스트 불가
- Maps API 응답 구조 예상과 다름

중단 시 `PIPELINE_BLOCKED.md`에 사유 기록 후 Claude(PM)에게 알림.
