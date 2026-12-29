# Check Gmail Not Readed — Claude Code 가이드

## 사용자 권한 (최우선)
- **사용자 명시 지시 > 하네스 규칙 > 에이전트 자율 판단**
- "오케스트라/팀/사업부" 명시 시 **규모 무관 팀 생성 필수**
- **자기 코드 자기 검증 = 검증 아님** — 메인 작성 코드는 별도 에이전트가 교차 검증
- 예외: 보안 훅과 `## 절대 금지`는 오버라이드 불가

## 기획↔실행
- 기획 최대 2라운드 → 구현 착수. Python 코드 수정 후 **자동 테스트(pytest) 실행** 권장.
- IOV: WHY → OUTCOME → VERIFY 3단 게이트. 상세 → `rules/iov-framework.md`

## 절대 금지
1. Bedrock 키, Slack 토큰, Gmail 서비스 계정 키 코드에 하드코딩 금지 → 환경변수 경유
2. Firestore에 직접 서비스 계정 JSON 내용 노출 금지
3. "안 된다" 즉시 선언 금지 — 최소 2가지 대안 후 불가 보고
4. 정석 우선 — 임시 우회는 정석 불가 시에만
5. 2회 동일 실패 → 근본 원인 분석 필수
6. `/run-batch` 수정 시 멱등성(중복 실행 안전성) 반드시 유지

## 프로젝트 핵심
- **목적**: Google Workspace Gmail → AI 분류 → Slack 라우팅 자동화
- **백엔드**: Python 3 + Flask, `app/` 디렉터리
- **AI**: AWS Bedrock (Claude Haiku) + Token-Watcher 프록시 게이트웨이
- **데이터**: Firebase Firestore (상태/라우팅/학습 저장)
- **관리 UI**: Next.js 14 + TypeScript + Tailwind CSS, `admin-web/` 디렉터리
- **인증(admin-web)**: Firebase Auth (NextAuth.js 연동)
- **배포**: Docker + Google Cloud Run, `deploy.sh` 사용
- **스케줄러**: Google Cloud Scheduler 5분 주기 `/run-batch` 호출

---

## 핵심 경로

| 경로 | 역할 |
|------|------|
| `app/main.py` | Flask 엔트리포인트 — run-batch, trigger-notification, block-notification, slack/interactive |
| `app/core/classifier.py` | 규칙 + AI(Bedrock) 이메일 중요도 분류기 |
| `app/core/business_mail.py` | 제목으로 '꼭 와야 할 업무 메일'(인증번호·계산서·견적서·실패 안내 등)을 알아보는 규칙 |
| `app/core/router.py` | 이메일 → Slack 대상 라우팅 결정 |
| `app/services/gmail_service.py` | Gmail API 클라이언트 (도메인 위임) |
| `app/services/slack_service.py` | Slack Bot 메시지 전송 (카드 순서: 제목 → 보낸/받는 사람 → 첨부파일 → 할 일 → AI 요약 → 버튼) |
| `app/services/attachment_service.py` | 카드의 [첨부 받기] — 메일 첨부를 꺼내 그 카드의 댓글로 올림 (Slack 봇에 `files:write` 권한이 있을 때만 버튼이 나옴) |
| `app/services/bundle_service.py` | 새벽(자정~9시 30분) 알림과 앱 심사 진행 소식을 쌓아 매일 오전 9시 30분(KST, `BUNDLE_TIME_KST`)에 사람별 한 통으로 전송 (`bundle_queue`) |
| `app/services/ops_monitor.py` | 멈춤·한도 초과·메일함 읽기 실패를 운영자에게 DM (`system_control/ops_alerts`, `mailbox_health`) |
| `app/services/llm_service.py` | Bedrock / Token-Watcher LLM 호출 |
| `app/services/routing_store.py` | 라우팅 규칙 저장소 (Firestore 또는 JSON) |
| `app/services/learning_store.py` | 피드백 학습 데이터 저장 |
| `app/services/settings_store.py` | 시스템 설정 (Firestore `system_settings`) |
| `app/utils/state_store.py` | 중복 알림 방지 상태 (File 또는 Firestore) — 보내기 전 `claim` → 전송 → `mark_processed`/`release` |
| `admin-web/app/api/` | Next.js API Routes (Firestore Admin SDK 사용) |
| `admin-web/lib/firebase-admin.ts` | Firebase Admin SDK 초기화 — `getDb()`(Firestore) / `getAuth()` 제공 |
| `admin-web/lib/auth.ts` | 관리자 화면 접근 허용 판단 (로그인 때와 요청마다 같은 기준) — API Route는 반드시 `getAdminSession()` 사용 |
| `admin-web/lib/utils.ts` | 공통 유틸리티 |
| `config/routing_rules.json` | 라우팅 규칙 (JSON 모드 시) |
| `config/spam_filter.json` | 스팸/노이즈 필터 설정 |

---

## Flask 배치 처리 흐름

```
Cloud Scheduler (5분) → POST /run-batch
  → GmailService.get_unread_emails() (모든 사용자)
  → 병렬: process_single_event()
      → Router.get_targets()
      → state_store.is_duplicate() 체크
      → 사람별 지정 확인 [직원 차단 / 관리자가 지정한 '앞으로도 받기']
      → Classifier.classify() [규칙 → AI]
      → Firestore 스냅샷 저장
      → [새벽 알림(급한 종류 제외)·앱 심사 진행 소식] bundle_queue에 쌓기 / [그 밖] deliver_once() [claim → Slack 전송 → 보냄 기록]
  → BundleService.send_due() [오전 9시 30분이 지난 묶음 전송, 새벽에는 보내지 않음]
  → OpsMonitor [멈춤·읽기 실패 운영자 알림]
```

> **AI 비용 절감**: 중요도 판단(AI)은 본문 없이 수행하고, 알림 대상(NOTIFY)으로 확정된 메일만 본문으로 요약한다.
> **업무 메일 살리기**: 규칙 순서는 차단 도메인 → 차단 키워드 → 반송 메일 → 허용 도메인 → 무조건 알림 키워드 → 인증번호 → 발신 전용 주소의 업무 종류. 종류를 더하거나 뺄 때는 한 달 기록에 대입해 알림 증가량을 먼저 잰다.
> **반송 메일**: 제목은 서버·언어마다 달라서 보지 않고, 메일에 표준 형식으로 적힌 결과(`GmailService._is_bounce` — `Action: failed`)로 알아본다. 지연 안내는 반송이 아니다.
> **할 일 한 줄**: 요약할 때 AI가 함께 뽑고 `text_utils.split_todo()`가 거른다. 못 찾으면 줄 자체를 빼고 "할 일 없음"이라고 단정하지 않는다. 기한은 메일에 '까지·마감·by' 등과 함께 적힌 날짜만, 자동이체 청구서에는 '결제하기'를 싣지 않는다(이중 결제). 지시문이나 거름 규칙을 바꾸면 실제 메일 100통 이상으로 전후를 비교한다.
> **첨부 받기**: 지금 그 메일함 알림을 받는 사람이나 관리자가 [알림 전송]한 메일만 꺼내 준다(`main._may_get_files`). Cloud Run은 요청 중에만 CPU를 주므로, 버튼을 받은 서버가 바로 시작하고 스스로에게 `/send-attachments` `{"hold": 번호}` 요청을 보내 CPU를 붙잡는다. 그 요청이 새로 켜지는 서버로만 가면(2026-12-28 실측 23초) 슬랙에 올리기 전일 때만 그만두고 통째로 넘긴다. 슬랙에 보이는 것은 모두 `_commit` 뒤에 보낸다 — 어기면 두 번 간다.
> **서버 켜기**: `gunicorn.conf.py`가 무거운 부품을 다 읽은 뒤 포트를 연다. 여기서는 읽기만 하고 Firestore 연결 같은 것은 만들지 않는다(프로세스를 나눈 뒤 멈출 수 있음 — `--preload`를 쓰지 않는 이유).
> **앱 심사 메일**: 낮에는 거절·심사팀 메시지·앱 파일 문제·출시 승인 대기는 바로, 진행 소식만 묶는다(새벽에는 모두 아침 한 통). 낮에 묶는 것은 `business_mail.py`의 아는 문구뿐이고 처음 보는 문구는 AI가 판단한다.
> **새벽 알림**: 자정~오전 9시 30분에 오거나 처리되는 알림은 기다렸다가 9시 30분에 한 통으로 간다. 이 메시지에는 이모지를 넣지 않고 시간은 "00시부터 09시 30분까지"로 적는다(사용자 지정). 바로 가는 것은 `business_mail.urgent_kind()`가 제목으로 알아본 보안 경고·결제 문제·인증번호·긴급뿐이다. 관리자의 [알림 전송]과 운영자 안내는 새벽에도 바로 간다. 시험에서는 `BundleService._now`로 시각을 고정한다.
> **두 번 보내기 방지**: Slack 전송은 반드시 `main.deliver_once()`(또는 같은 claim 순서)를 거친다. 전송한 뒤에만 기록하면 배치가 겹칠 때 두 번 간다.
> **차단은 본인에게만**: AI에게 보여주는 차단 목록에서 '같은 발신자' 것은 뺀다(동료에게 번짐 방지). 목록 전체나 AI 지시문의 문구를 지우면 다른 메일의 판단까지 달라지므로, 바꿀 때는 실제 메일로 전후를 비교한다.
> **재발 방지**: 일일 한도 외에 월 비용 상한(`MONTHLY_LIMIT_COST_USD`)과 사용량 급증 감지(`SettingsStore.check_usage_spike` — 최근 평균 대비 총비용/통당 비용 급증 시 Slack 알림)를 적용한다.
> **저장소 고장 때의 비용**: AI를 부른 직후 바로 사용량을 센다(`_record_llm_usage`). 적지 못한 사용량(`SettingsStore._unsaved`)과 판단 결과(`learning_store._unsaved_events`)는 서버가 기억해 한도와 중복 판단 방지가 계속 작동하고, 다음 한도 확인 때 다시 적는다. 사용량은 '더하기'라서 다시 보내면 두 번 더해질 수 있으므로 반드시 번호(`usage_writes`)와 함께 적는다. 사용량을 읽거나 적지 못하면 0이 아니라 '모름'으로 보고 AI를 부르지 않는다. 이 흐름을 고치면 `tests/test_storage_outage_cost.py`로 고장을 내서 확인한다.

---

## Admin Web API (Next.js)

| 경로 | 역할 |
|------|------|
| `GET/POST /api/routing-rules` | 전체 라우팅 규칙 목록/생성 |
| `GET/PUT/DELETE /api/routing-rules/[slackUserId]` | 개별 규칙 조회/수정/삭제 |
| `GET/POST /api/routing-rules/[slackUserId]/preferences` | 사용자 알림 선호도 |
| `GET /api/routing-rules/[slackUserId]/history` | 라우팅 이력 |
| `GET/POST /api/email-events` | 이메일 이벤트 목록/조회 |
| `POST /api/email-events/[id]/block` | 이벤트 차단 |
| `POST /api/email-events/[id]/trigger` | 이벤트 수동 트리거 |
| `GET/PUT /api/settings` | 시스템 설정 |
| `GET /api/stats` | 처리 통계 |
| `GET /api/stats/cost` | LLM 비용 통계 |
| `GET /api/audit-logs` | 감사 로그 |
| `GET /api/system` | 시스템 상태 확인 |

---

## 팀메이트 (오케스트라 시 스폰, 실시간 협업)

| 팀메이트 | 모델 | 담당 |
|---------|------|------|
| `code-architect` | Opus | 설계 + 구현 스펙 작성 |
| `api-worker` | Sonnet | Flask API + Next.js API Routes 구현 |
| `ui-worker` | Sonnet | admin-web Next.js 컴포넌트/페이지 구현 |
| `spec-compliance-reviewer` | Opus | 구현 결과 스펙 준수 검증 |

---

## 서브에이전트 (백그라운드 실행, 결과만 반환)

| 서브에이전트 | 모델 | 담당 |
|------------|------|------|
| `test-runner` | Sonnet | pytest (Python) + tsc --noEmit (admin-web) |
| `parallel-reviewer` | Sonnet | 코드 품질/컨벤션 검토 |
| `perf-reviewer` | Sonnet | 성능 분석 (N+1, 불필요 API 호출 등) |
| `security-auditor` | Opus | 보안 감사 (토큰 노출, HMAC 검증 등) |
| `root-cause-analyst` | Opus | 버그 근본 원인 분석 |
| `doc-syncer` | Sonnet | docs/ 문서 동기화 |
| `ui-designer` | Sonnet | admin-web UI/UX 설계+구현 |
| `ui-ux-expert` | Sonnet | UX 검증 |
| `harness-audit` | Sonnet | 하네스 설정 평가 |

경로: `.claude/agents/{name}.md`

---

## 스킬 (자동 주입 + 사용자 직접 호출)

| 스킬 | 자동 트리거 / 용도 |
|------|------------------|
| `security-checklist` | `app/main.py`, `admin-web/app/api/**` 수정 시 |
| `ui-ux-expert` | `admin-web/app/**/*.tsx` 수정 시 |
| `playwright-verify` | admin-web UI 변경 후 3-breakpoint 검증 |
| `tdd` | 신규 기능 개발 시 TDD 워크플로우 |
| `feature-planning` | 신규 기능 스펙 작성 |
| `team-build` | 오케스트라 빌드 |
| `session-handoff` | 컨텍스트 압축 전 상태 저장 |
| `deep-security` | 심층 보안 감사 필요 시 |
| `team-config` | 하네스/에이전트/스킬/설정 수정 시 |
| `team-docs` | 문서 정리 작업 시 |
| `prd-writer` | PRD/스펙 문서 작성 시 |
| `restart-server` | admin-web 개발 서버 재시작 (포트 2222) |

경로: `.claude/skills/{name}/SKILL.md`
> 범용 스킬(`architecture`, `research`, `learn`, `tdd`, `full-sweep` 등)은 글로벌(`~/.claude/skills/`)에서 자동 로딩됩니다.

---

## MCP 서버

| MCP 서버 | 용도 | 연결 에이전트 |
|---------|------|-------------|
| `playwright` | admin-web 스냅샷/UI 검증 (`.mcp.json`에 설정됨) | ui-worker, spec-compliance-reviewer, ui-designer |

> Gmail 조회가 필요하면 claude.ai Gmail 커넥터(`mcp__claude_ai_Gmail__*`)를 사용. 별도 프로젝트 MCP 서버는 미설정.

---

## 테스트

```bash
# Python 단위 테스트 (프로젝트 루트에서)
python -m pytest tests/ -v

# admin-web TypeScript 타입 검증
cd admin-web && npx tsc --noEmit

# admin-web 개발 서버 (포트 2222 — package.json의 next dev -p 2222)
cd admin-web && npm run dev
```
