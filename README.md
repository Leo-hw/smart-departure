# smart-departure

Google Calendar 일정과 지도 API를 기반으로 당일 알림 계획을 계산하고, Discord webhook, Telegram 또는 둘 다로 알림을 보내는 스케줄링 worker입니다.

## Requirements

- Python 3.11+
- 필수 환경변수
  - `GOOGLE_SERVICE_ACCOUNT_JSON`
  - `GOOGLE_CALENDAR_IDS`
  - `GOOGLE_MAPS_API_KEY`
  - 자동차 길찾기 사용 시: `KAKAO_REST_API_KEY`
  - `HOME_ADDRESS`
- 채널별 환경변수
  - Discord 사용 시: `DISCORD_WEBHOOK_URL`
  - Telegram 사용 시: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- 선택 환경변수: `OUTFIT_BRIEF_CMD`, `OUTFIT_BRIEF_CWD`, `WORK_ADDRESS`, `PCA_CMD` (이름 목록은 [`.env.example`](./.env.example) 참고)

## Notification Channels

`shared/config/settings.yaml`의 `notification.enabled_channels`로 활성 채널을 선택합니다.

```yaml
notification:
  enabled_channels:
    - discord
    - telegram
```

- `discord`만 넣으면 Discord webhook만 사용합니다.
- `telegram`만 넣으면 Telegram만 사용합니다.
- 둘 다 넣으면 두 채널 모두 전송합니다.

## Local Run

1. 가상환경을 생성하고 활성화합니다.
2. 의존성을 설치합니다.
3. 환경변수를 설정합니다.
4. 엔트리포인트를 실행합니다.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export GOOGLE_SERVICE_ACCOUNT_JSON='{"type":"service_account"}'
export GOOGLE_CALENDAR_IDS='primary'
export GOOGLE_MAPS_API_KEY='your-google-maps-key'
export KAKAO_REST_API_KEY='your-kakao-rest-api-key'
export DISCORD_WEBHOOK_URL='your-discord-webhook-url'
export HOME_ADDRESS='서울시 강남구 테헤란로 123'
python3 main.py
```

Telegram도 함께 쓰려면 아래를 추가합니다.

```bash
export TELEGRAM_BOT_TOKEN='your-telegram-bot-token'
export TELEGRAM_CHAT_ID='your-telegram-chat-id'
```

정상 실행 시 `settings.yaml`을 로드하고, 당일 계획 수와 현재 due alert 수, 채널 전송 시도 수를 출력합니다.

`.env` 파일에 같은 값을 넣어도 로컬 실행 시 자동으로 읽습니다. 다만 이미 export된 값이 있으면 그 값을 우선합니다.

## Scheduling

- 당일 일정 계획은 `.runtime/schedule_today.json`에 저장됩니다.
- 기본값 `schedule.snapshot_ttl_minutes: 0`에서는 매 실행 캘린더를 다시 조회하고 계획을 재계산합니다.
- TTL을 양수로 설정하면 같은 날짜의 신선한 스냅샷만 해당 시간 동안 재사용합니다.
- TTL이 켜져 있어도 출발 `alert_window_minutes + 10`분 전부터 출발 `alert_window_minutes`분 후까지(일정 시작 전)는 스냅샷을 재사용하지 않고 이동 시간을 다시 조회합니다.
- 준비 알림은 `prep_profiles`에서 일정 제목 키워드로 선택된 단계별로 계산됩니다. 매칭되지 않으면 `casual`을 사용하며, 캘린더 설명에 `occasion: formal`처럼 적어 지정할 수 있습니다.
- 놓친 출발 알림은 기본적으로 `schedule.departure_catchup_minutes: 45`까지 catch-up합니다.
- 대중교통은 같은 일정·시각·장소의 정상 Maps API 이동 시간이 늘어나면 출발을 앞당기고, 줄어도 출발을 다시 늦추지 않습니다. 캐시·추정값은 이 기준을 높이지 않으며 일정 시각·장소 변경 시 새로 계산합니다.

### Daily Brief

- 기본은 꺼짐입니다. `.env`에 `OUTFIT_BRIEF_CMD`를 지정하면 폰의 별도 CLI를 stdin/stdout JSON으로 호출합니다. 빈 값이면 추가 캘린더 조회나 코디 호출 없이 기존 알림을 보냅니다.
- CLI는 요청 JSON 하나를 stdin으로 받아 응답 JSON 하나를 stdout으로 출력해야 합니다. 명령은 shell 없이 실행하며 요청의 제목·장소는 인자로 넣지 않습니다. `.venv/bin/python -m ...` 형태면 작업 디렉터리를 추론하고, 그 외에는 `OUTFIT_BRIEF_CWD`로 명시할 수 있습니다.
- `daily_brief.morning_time` 기본값은 `08:00`, `home_city`는 `Seoul,KR`입니다. 일정이 없으면 아침 구간에 집 도시 브리프를 한 번 보냅니다. 출근 설정이 적용되는 날에는 일정이 있어도 같은 구간에 출근 구간과 그날 일정을 담은 브리프를 한 번 보냅니다. 여행 기간으로 확인된 날에는 이 일반 아침 브리프를 생략합니다. 새 일정이 생긴 뒤의 준비 알림은 별도로 처리합니다.
- `OUTFIT_BRIEF_CMD`가 설정되면 종일 일정 또는 여러 날에 걸친 시간 지정 일정 중 제목에 `prep_profiles.travel.keywords`의 여행 키워드가 있거나, 장소가 비어 있지 않고 집 도시 별칭(`daily_brief.home_aliases`)을 포함하지 않는 일정을 여행으로 판단합니다.
- 짐 챙기기 알림은 여행 시작일 전날 `daily_brief.packing_time`부터 45분간 발송 대상이 됩니다. 설정을 생략하거나 잘못 지정하면 `21:00`을 사용하며, 기본 구간은 KST `21:00` 이상 `21:45` 미만입니다.
- 아침 여행 브리프는 캘린더에서 정규화한 여행 시작일과 종료일을 포함해 매일 발송 대상이 됩니다. 아침 구간은 `daily_brief.morning_time`부터 45분간이며, 기본 구간은 KST `08:00` 이상 `08:45` 미만입니다. 여행 기간으로 확인된 날에는 여행용 CLI 호출이 실패해도 일반 아침 브리프 생략이 유지됩니다. 여행 후보 조회 자체가 실패하면 기존 일반 아침 브리프 조건을 적용합니다.
- 실제 수신은 CLI 응답과 전송 성공 여부에 달려 있습니다. 전송 성공이 기록된 짐 알림과 해당 날짜의 여행 아침 브리프는 다시 보내지 않습니다.
- `commute.enabled` 기본값은 `false`입니다. 켜고 선택 환경변수 `WORK_ADDRESS`에 값을 지정하면 `commute.weekdays`에 해당하는 날의 전체 브리프에 `leave`~`return` 구간(기본 월~금 08:20~19:00 KST)을 포함합니다.
- CLI 실패나 시간 초과는 기존 준비 알림을 막지 않습니다. 한 실행의 CLI 호출 총 시간 예산은 90초이며 원문 에러·요청 데이터는 로그에 남기지 않습니다.
- 개인 비서(PCA) 연동은 기본 꺼짐입니다. `.env`에 `PCA_CMD`를 지정하면 코디 알림(아침·여행 브리프, 코디 본문이 붙는 준비 알림)만 대상으로 합니다. 출발·출발 갱신·실패 알림은 호출하지 않습니다.
  - 발송 전 `$PCA_CMD allow`를 알림당 한 번 호출합니다. stdin JSON은 `kind`, `entity_id`, `topic`, `priority`이며, 코디 응답 `summary.weather_at`이 시간대 포함 ISO-8601이면 `context_at`(원문)이 추가됩니다. 응답은 `{"allow": bool, "rec_id": str}`입니다. `allow:false`이면 브리프는 보내지 않고, 준비 알림은 코디 본문만 뺍니다.
  - 브리프 `allow:false`는 dedup에 기록되지 않아 아침 구간 안에서 5분마다 `allow`를 다시 호출합니다. PCA가 같은 `entity_id`에 같은 답을 준다는 전제입니다. 준비 알림은 `allow:false`여도 모든 채널에 코디 본문만 빼고 발송되며 dedup에는 정상 기록됩니다.
  - Discord 전송 성공 후 응답의 메시지 id가 있으면 `$PCA_CMD sent`에 `{"rec_id","message_id","channel","topic"}` 네 값을 모두 줍니다(필수, 비어 있으면 거절). 코디 응답 `summary`에 유효한 값이 있으면 `summary`(`outer`, `feels_min_c`, `feels_max_c` 중 있는 키만, null 없음)가 추가됩니다. `allow:false`가 `reason:"CONTEXT_OUTDATED"`로 와도 일반 `allow:false`와 같게 처리합니다. `topic`은 같은 알림의 `allow` 때와 같은 값입니다. 이 경우에만 웹훅에 `wait=true`가 붙습니다. Telegram은 `sent`를 호출하지 않습니다.
  - 각 호출은 shell 없이 실행하며 10초 제한이 있고, 한 실행의 PCA 호출 전체 시간 예산은 30초입니다. 예산이 소진되면 이후 호출은 실행하지 않고 실패로 처리합니다. 실패(비정상 종료·시간 초과·잘못된 응답)해도 알림은 그대로 나가고, `sent`만 생략됩니다. 메시지 본문, 일정명, 장소, 웹훅 URL은 PCA에 전달하지 않습니다.
- weather-outfit-bot CLI와 폰 실키 확인은 짝 저장소 배포 후 별도로 수행합니다. 로컬 테스트는 `tests/fixtures/fake_outfit_brief.py`만 사용합니다.

## Dedup

- 전송 성공한 알림은 `.runtime/sent_alerts.json`에 기록됩니다.
- 같은 알림 키는 다시 전송하지 않으며, 의도적으로 봉인한 준비 알림도 `skipped`로 기록합니다.
- 일정 시작 60분 후에는 해당 dedup 기록을 자동으로 정리합니다.

## Deployment

현재 운영 배포는 begonia 폰의 systemd 사용자 타이머입니다. 5분마다 `main.py`를 실행합니다.
운영 정보와 확인 명령은 [deploy/begonia_phone.md](./deploy/begonia_phone.md)에 있습니다.

### 과거 배포안

- [Oracle crontab](./deploy/oracle_crontab.md)과 [외부 Actions 트리거](./deploy/external_trigger_setup.md)는 현재 사용하지 않는 이전 배포안입니다.
- [GitHub Actions](./.github/workflows/departure_check.yml)는 필요할 때만 수동 실행할 수 있습니다. 폰과 동시에 실행하면 각 환경의 dedup 기록이 달라 중복 알림이 생길 수 있습니다.
