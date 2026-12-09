# DAY_QUEUE — 주간 자동 처리 대상

> 디스코드 데스크(ai-dashboard desk.py)가 관리한다. 사용자가 "야간"이라고 하지 않은 요청이 여기로 온다.
> 주간 실행은 verify·QA 통과 후 **배포 전에 디스코드로 사용자 확인**을 받는다.
> 형식은 NIGHT_QUEUE.md와 같다: `- <ID>: <범위>`

<!-- DAY:START -->
- T-046: 할 것: (1) core/maps_service.py `_fetch_route_from_api`(약 172줄)에서 transit 요청에 일정 시작 시각을 `arrivalTime`(RFC3339, KST 오프셋)으로 넣을 수 있게 한다. 이를 위해 `get_travel_time` 호출 경로에 도착 목표 시각을 선택 인자로 전달하고 core/ 호출부(decision 생성부)에서 일정 시작 시각을 넘긴다. 목표 시각이 없거나 과거면 지금처럼 시각 미지정으로 조회한다. 캐시 키가 목표 시각 때문에 달라지지 않는지 확인한다. (2) core/scheduler.py `_stable_transit_minutes`(약 161~180줄)의 '그날 최댓값 고정'은 유지하되, 비정상적으로 튀는 값은 최댓값에 반영하지 않는다.
- T-046-1
<!-- DAY:END -->
