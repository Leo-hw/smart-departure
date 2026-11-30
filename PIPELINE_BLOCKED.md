# Pipeline Blocked — 해소됨 (2026-11-14)

T-014 외부 트리거는 begonia 폰의 5분 systemd 사용자 타이머로 대체됐다. 폰에서 40회 연속 성공, 재부팅 후 자동 재개, 실제 일정 알림 도착을 확인했다(세부 기록: `deploy/begonia_phone.md`). T-009 차단은 해제됐다. 아래는 당시 미완료였던 검증 기록이다.

T-014의 코드·가이드·워크플로우 설정 검증은 완료되었습니다.

남은 작업:

- 사용자가 fine-grained PAT를 발급하고 cron-job.org 5분 job을 설정
- 약 1시간 동안 `workflow_dispatch` run이 5분 간격으로 들어오는지 확인
- 미래 일정 1건으로 Discord 알림이 목표 시각 ±5분에 도착하는지 확인
- dispatch run 로그에 일정명/주소/원문 event ID가 없는지 확인

당시에는 운영 검증 완료 전까지 T-009를 시작하지 않기로 했으나, 2026-11-14 폰 타이머 검증과 T-017 수정으로 차단을 해제했다.

## 2026-12-01 T-030 전체 테스트 실패 해소

`test_main_sends_commute_morning_brief_with_events_once`에서 고정된 실행 날짜의 dedup 기록이 실제 시각 기준으로 만료된다. 기존 HEAD 구현에서도 같은 실패를 확인했다. 출근 테스트의 모의 dedup 시각을 실행 시각과 맞춘 뒤 대상 31개와 전체 136개가 통과했다. 자세한 결과는 [T-030 리포트](tickets/T-030-report.md)에 기록했다.
