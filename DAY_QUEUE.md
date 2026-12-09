# DAY_QUEUE — 주간 자동 처리 대상

> 디스코드 데스크(ai-dashboard desk.py)가 관리한다. 사용자가 "야간"이라고 하지 않은 요청이 여기로 온다.
> 주간 실행은 verify·QA 통과 후 **배포 전에 디스코드로 사용자 확인**을 받는다.
> 형식은 NIGHT_QUEUE.md와 같다: `- <ID>: <범위>`

<!-- DAY:START -->
- T-044: 할 것: (1) main.py에서 아침 브리프를 보내야 하는 조건(코디 명령 설정됨, 08:00~08:45 창 안, morning_brief_wanted True, 오늘 브리프 키 미발송)인데 call_day_brief가 사유(timeout, exit_nonzero, not_ok, invalid_* 등)를 돌려주거나 calendar_error가 난 경우, 'smart-departure 아침 브리프 실패: <사유 분류만>' 짧은 실패 알림을 Discord로 보낸다. 같은 날 한 번만 가도록 별도 중복 키를 쓰고, 실패 알림이 성공한 아침 브리프의 키를 소모하면 안 된다. (2) 아침 창 안에서 브리프를 보내지 않기로 한 이유를 로그에 한 줄 남긴다(예: morning=skipped reason=outfit_d
<!-- DAY:END -->
