# DAY_QUEUE — 주간 자동 처리 대상

> 디스코드 데스크(ai-dashboard desk.py)가 관리한다. 사용자가 "야간"이라고 하지 않은 요청이 여기로 온다.
> 주간 실행은 verify·QA 통과 후 **배포 전에 디스코드로 사용자 확인**을 받는다.
> 형식은 NIGHT_QUEUE.md와 같다: `- <ID>: <범위>`

<!-- DAY:START -->
- T-037-1: 회장 지시(12/05): T-037이 QA 불합격 뒤 범위가 그대로라 막혀 있었다. T-037은 이미 DONE이라 범위를 되돌리지 않고, 후속 티켓인 T-037-1을 T-037의 수정 범위로 삼아 주간 큐에서 진행한다. 범위는 T-037-1의 QA 지적 사항을 반영하는 것이다. 대상은 `shared/config/runtime_config.py`의 `load_settings`와 `_parse_simple_yaml`, 그리고 `tests/test_runtime_config.py`다. YAML 루트 또는 `user`·`notification` 섹션이 목록·문자열·블록 스칼라·인라인 형식이면, 원시 AttributeError나 ValueError 대신 필드명이 있는 RuntimeError로 종료하게 한다. 이때 P
<!-- DAY:END -->
