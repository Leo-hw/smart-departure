# 의뢰서: 하루 비서 — 출발 알림에 날씨·옷차림 붙이기 (smart-departure 쪽)

> 의뢰: 총괄(ai-dashboard 터미널 세션), 2026-11-29. 회장 결정 사항을 정리한 것이다.
> 받는 쪽: 이 저장소 PM(Claude). 이 문서를 읽고 티켓(T-023~)으로 나눠 `PIPELINE.md`에 올린 뒤 Codex에 맡긴다.
> 짝 문서: weather-outfit-bot(비공개 저장소) `DAILY_ASSISTANT_REQUEST.md`. **5절 연동 계약은 두 문서가 같다. 바꾸려면 양쪽을 같이 바꾼다.**
> 이 저장소는 공개다. 티켓·로그·테스트에 실제 일정명·주소·개인 정보를 넣지 않는다(T-013 원칙).

## 1. 배경

- weather-outfit-bot의 아침 날씨·옷차림 알림은 GitHub Actions 예약 실행이라 4~7시간씩 늦게 왔다. 또 아침 기온 하나로 외투를 정해서, 오후 외출에는 너무 두껍게 추천했다.
- 회장 결정: **옷차림 알림은 실제 외출 준비 시점에 와야 한다.** 그 시점을 이미 계산하고 있는 smart-departure가 알림의 중심이 된다. 날씨·코디 문구는 weather-outfit-bot이 만들고, 이 저장소는 **언제 보낼지와 하루 구간 계산**을 맡는다.
- 목표는 "일정 + 날씨 + 옷차림"을 하나로 덮는 하루 비서다.

## 2. 만들 것

| 경우 | 언제 보내나 | 무엇을 |
|---|---|---|
| 일정 있는 날 | 그날 첫 외출 일정의 "옷 입기" 단계. 그 단계가 없는 프로필이면 첫 준비 단계 | 기존 준비 알림 + 하루 구간 날씨·코디 문구 |
| 같은 날 뒤 일정 | 각 일정의 준비 알림 | 그 일정 시간대 날씨 한 줄. 하루 구간 문구를 다시 보내지 않는다 |
| 일정 없는 날 | 아침 고정 시각(설정, 기본 08:00) | 날씨 요약 문구 (`day`, `segments: []`) |
| 여행 | 출발 전날 저녁(설정, 기본 21:00) / 여행 중 매일 아침 고정 시각 | 짐 목록 / 그 도시 기준 그날 코디 |

### 하루 구간 계산 (`window`)
- 시작 = 그날 첫 일정의 `departure_time`. 끝 = 마지막 일정 끝 + 귀가 이동 시간(갈 때 이동 시간을 그대로 써도 된다).
- 지금은 `lookahead_hours: 3` 안의 일정만 읽는다. 하루 구간용으로 **그날 00:00~24:00 일정을 따로 한 번 읽는다**(하루 1회 캐시 가능).
- `CalendarEvent`에 끝 시각을 추가한다. 없으면 시작 + 60분.
- **출근 기본값 (2단계):** `settings.yaml`에 `commute: {enabled: false, weekdays: [mon..fri], leave: "08:20", return: "19:00"}`를 둔다. 직장 주소는 `.env` `WORK_ADDRESS`. 켜면 평일 구간이 최소 `leave~return`이 되고, 퇴근 후 일정이 있으면 그 일정 끝 + 귀가까지 늘어난다. 기본값은 꺼짐이다. 지금 회장은 출근하지 않는다.

### 여행 판단 (3단계)
- 종일·여러 날 일정이면서 장소가 집 도시와 다르거나, `prep_profiles.travel` 키워드에 걸리면 여행으로 본다. 지금 `_normalize_event`가 종일 일정을 어떻게 다루는지 먼저 확인한다.
- 여행 중에는 출발 알림 계산 대상이 아니어도 아침 코디는 보낸다.

### 중복·실패
- 새 알림 종류마다 중복 방지 키를 둔다. 예: `brief:day:{date}`, `brief:trip-pack:{trip_id}`, `brief:trip-day:{trip_id}:{date}`. 5분마다 돌아도 한 번만 간다.
- 일정 없는 날 아침 알림을 보낸 뒤 그날 일정이 새로 생기면, 그 일정의 준비 알림에 코디 문구를 붙인다(`day` 요청을 그 시점에 한 번 더).
- 코디 호출 실패·시간 초과는 **원래 알림을 막지 않는다.** 문구 없이 보내고 로그에 `outfit=skipped reason=…`만 남긴다.
- 한 번 실행이 길어질 수 있다(코디 호출 최대 90초). 서비스 `TimeoutStartSec=240` 안에 끝나는지 확인한다.

## 3. 단계

1. **일정 있는 날·없는 날**: 구간 계산, 하루 일정 읽기, 끝 시각, 코디 문구 붙이기, 아침 알림, 중복 키. `OUTFIT_BRIEF_CMD`가 비어 있으면 지금과 똑같이 동작해야 한다.
2. **출근 기본값**: `commute` 설정 + `WORK_ADDRESS`. 기본 꺼짐.
3. **여행**: 종일·여러 날 일정 감지, 전날 짐 알림, 여행 중 아침 알림.

weather-outfit-bot 쪽 같은 번호 단계와 짝이다. 1단계는 weather-outfit-bot의 `core.day_brief`가 폰에 올라온 뒤 실키로 확인한다. 그 전까지는 가짜 명령(고정 JSON을 출력하는 스크립트)으로 테스트한다.

## 4. 완료 기준 (1단계)

- 단위 테스트: 일정 2개인 날 → `window`가 첫 출발~마지막 끝+귀가. 일정 0개인 날 → 08:00에 `day` 요청 1회. 5분 간격으로 여러 번 돌려도 한 번만 보낸다.
- 코디 명령 실패(종료 코드 1, 시간 초과, `ok:false`, 깨진 JSON) → 원래 알림이 그대로 간다.
- 폰 실키 확인: 시험 일정 1건 → "옷 입기" 단계 알림에 코디 문구가 붙어 한 번만 온다.

## 5. 연동 계약 (smart-departure ↔ weather-outfit-bot) — 양쪽 문서 동일

- 둘 다 폰에서 돈다. 이 저장소는 weather-outfit-bot을 import하지 않고 subprocess로 CLI를 부른다.
- 실행 명령은 `.env`의 `OUTFIT_BRIEF_CMD`(예: `/home/phablet/apps/weather-outfit-bot/.venv/bin/python -m core.day_brief`, 작업 폴더는 그 저장소). 비어 있으면 코디 없이 보낸다.
- 요청: stdin으로 JSON 한 개. 응답: stdout으로 JSON 한 개. 제한 시간 90초. 종료 코드가 0이 아니거나, 시간이 초과되거나, `ok:false`면 코디 없이 보낸다.

요청 `day` (일정 없는 날은 `segments: []`):
```json
{
  "version": 1,
  "kind": "day",
  "date": "2026-11-30",
  "window": {"start": "2026-11-30T14:50:00+09:00", "end": "2026-11-30T18:40:00+09:00"},
  "home_city": "Seoul,KR",
  "segments": [
    {"start": "2026-11-30T16:00:00+09:00", "end": "2026-11-30T17:00:00+09:00",
     "title": "…", "location": "…", "occasion": "formal"}
  ]
}
```
- `window`: 집 나서는 시각 ~ 마지막 일정 끝 + 귀가 이동 시간. 출근을 켜면 출근 출발·퇴근 시각까지 포함한다.
- 일정 `end`가 캘린더에 없으면 시작 + 60분.
- `occasion`은 `prep_profiles` 이름(`formal`/`semi_formal`/`casual`/`travel`)을 그대로 쓴다.
- **지역 규칙 (회장 결정 11/29):** 일정 `location`에 지역을 알아볼 수 있으면 그 지역 날씨를 쓴다. 비었거나 알아볼 수 없으면 `home_city`(기본 `Seoul,KR`) 날씨를 쓴다. 휴대폰 현재 위치는 쓰지 않는다.

요청 `trip`:
```json
{"version": 1, "kind": "trip", "start_date": "2026-12-05", "end_date": "2026-12-07",
 "location": "…", "home_city": "Seoul,KR", "mode": "packing" }
```
- `mode`: `packing`(출발 전날 짐 목록) | `daily`(여행 중 그날 코디. 이때 `date`를 추가한다)

응답:
```json
{"version": 1, "ok": true, "text": "디스코드에 그대로 붙일 문구(1,500자 이내)",
 "summary": {"outer": "가디건", "feels_min": 9, "feels_max": 15}, "used_gemini": true}
```
- 일정 제목·주소는 stdin으로만 넘긴다. 명령줄 인자·로그에 넣지 않는다.

## 6. 하지 않을 것

- weather-outfit-bot 코드 수정. 그쪽 PM이 짝 의뢰서로 한다.
- 비밀값 읽기·출력, `.env` 커밋.
- GitHub Actions 예약 실행 다시 켜기.
