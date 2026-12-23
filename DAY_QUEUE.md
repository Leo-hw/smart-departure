# DAY_QUEUE — 주간 자동 처리 대상

> 디스코드 데스크(ai-dashboard desk.py)가 관리한다. 사용자가 "야간"이라고 하지 않은 요청이 여기로 온다.
> 주간 실행은 verify·QA 통과 후 **배포 전에 디스코드로 사용자 확인**을 받는다.
> 형식은 NIGHT_QUEUE.md와 같다: `- <ID>: <범위>`

<!-- DAY:START -->
- T-047
- T-049a: 할 것: `routes[].properties.totalTime`을 분으로 바꾸고 추천 경로(첫 경로)를 고르는 규칙을 순수 함수와 가짜 응답 테스트로 고정한다. 하지 않을 것: `_select_provider` 변경, 실제 HTTP 호출 코드, 설정·API 키 변경, 단계 안내 파싱, 비교 도구(T-048 범위).
- T-047-1
- T-049a-1
- T-049b
- T-049c
<!-- DAY:END -->
