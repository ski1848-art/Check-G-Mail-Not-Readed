"""
slack_service.py - Slack Bot 알림 전송 서비스

[역할]
  이메일 분석 결과를 Slack Block Kit 메시지로 전송.
  DM(개인 메시지) 또는 채널 메시지 지원.

[메시지 구조] (Block Kit)
  ┌─────────────────────────────────┐
  │ 📧 [메일 제목]                    │  ← header
  │ 보낸사람: xxx / 수신: xxx          │  ← section
  │ 첨부파일: 2개 — a.pdf              │  ← section (첨부가 있을 때만)
  │ 할 일: xxx — 12월 30일까지          │  ← section (할 일이 있을 때만)
  │ 📝 AI 핵심 요약                   │  ← section (optional)
  │ [Gmail 열기] [첨부 받기]            │  ← actions (첨부 받기는 첨부가 있을 때만)
  │ [읽음 처리] [알림 끄기]             │
  └─────────────────────────────────┘

[인터랙티브 버튼]
  - Gmail 열기: URL 버튼 (Gmail 검색 링크)
  - 첨부 받기: get_attachments → 첨부파일을 이 카드의 댓글로 올림 (봇에 files:write 권한이 있을 때만 보임)
  - 읽음 처리: mark_as_read_gmail → Gmail API로 UNREAD 라벨 제거
  - 알림 끄기: silent_forever → 학습 데이터 저장 (발신자+유형 패턴, 누른 본인에게만 적용)
"""
from typing import List, Optional
import json
import re
import time
from datetime import datetime, timedelta, timezone
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

# 한국 시간대 (KST = UTC+9)
KST = timezone(timedelta(hours=9))

def to_kst(dt: datetime) -> datetime:
    """Convert datetime to Korean Standard Time (KST)."""
    if dt.tzinfo is None:
        # naive datetime이면 UTC로 간주
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST)


def escape_mrkdwn(text: str) -> str:
    """Slack 특수문자를 글자 그대로 보이게 바꾼다 (메일에서 온 글자가 링크·멘션으로 바뀌지 않도록)."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def mail_kind_name(sender: Optional[str], subject: Optional[str]) -> str:
    """차단 안내에 보여 줄 메일 종류 이름. 앱 심사 메일은 제목 앞부분이 모두 같아 구분되지 않으므로 판정한 이름을 쓴다."""
    from app.core.business_mail import NOTIFY, classify_app_review
    from app.services.learning_store import extract_email_type_pattern
    review = classify_app_review(sender, subject)
    if review:
        return f"앱 심사 — {review[1]}" if review[0] == NOTIFY else f"앱 심사 진행 소식 ({review[1]} 등)"
    return extract_email_type_pattern(subject)


def build_silence_confirm(sender: Optional[str], subject: Optional[str]) -> dict:
    """[알림 끄기]를 눌렀을 때 뜨는 확인창. 무엇이 꺼지는지와 나에게만 적용된다는 점을 보여 준다."""
    cut = lambda s, n: s if len(s) <= n else s[:n - 1] + "…"
    text = (f"보낸 곳: {cut(sender or '알 수 없음', 60)}\n종류: {cut(mail_kind_name(sender, subject), 50)}\n\n"
            "여기서 오는 같은 종류의 메일 알림이 나에게만 꺼집니다. 동료의 알림은 그대로이고, 메일도 메일함에 그대로 옵니다. "
            "되돌리려면 이 알림의 [다시 알림 받기]를 누르세요.")
    return {  # Slack 한도: 제목 100자, 본문 300자
        "title": {"type": "plain_text", "text": "같은 종류의 알림을 나에게만 끌까요?"},
        "text": {"type": "plain_text", "text": text},
        "confirm": {"type": "plain_text", "text": "끄기"},
        "deny": {"type": "plain_text", "text": "취소"},
    }


_RISKY_TODO = re.compile(r"비밀번호|링크|송금|이체|입금|계좌|납부|결제(?! ?취소)|카드|상품권|로그인|접속|본인 ?(?:확인|인증)|신분증|설치"
                         r"|[a-z0-9-]+\.(?:com|net|org|kr|jp|cn|io|me|ly|link|shop|xyz|top)(?![a-z0-9])", re.IGNORECASE)


ATTACHMENT_NAMES_WIDTH = 500  # 이름이 차지할 폭. 앞의 '첨부파일: 00개 — '까지 약 600px이라 슬랙 창이 조금 좁아도 한 줄이다


def _width(text: str) -> float:
    """슬랙 PC 화면에서 차지하는 대략의 폭(px). 한글은 영어 소문자의 두 배에 가까워 글자 수로는 한 줄인지 알 수 없다."""
    return sum(13 if ch >= "\u1100" and ch != "…" else 11 if ch.isupper() or ch in "mw…" else 8.7 if ch.isalnum() else 6 for ch in text)


def attachment_line(names: List[str]) -> str:
    """'*첨부파일*: 2개 — 견적서.xlsx, 목록.pdf'. 한 줄에 들어가는 만큼만 적는다. 긴 이름은 확장자를 남기고 줄인다."""
    def cut(name: str, room: float) -> str:
        if _width(name) <= room:
            return name
        stem, dot, ext = name.rpartition(".")
        end = f"….{ext}" if dot and len(ext) <= 5 else "…"
        while name and _width(name + end) > room:
            name = name[:-1]
        return name.rstrip(" _-.") + end

    more = lambda shown: f" 외 {len(names) - shown}개" if len(names) > shown else ""
    text = cut(names[0], ATTACHMENT_NAMES_WIDTH - _width(more(1)))
    shown = 1
    while shown < len(names) and _width(f"{text}, {names[shown]}{more(shown + 1)}") <= ATTACHMENT_NAMES_WIDTH:
        text += f", {names[shown]}"
        shown += 1
    return f"*첨부파일*: {len(names)}개 — {escape_mrkdwn(text)}{more(shown)}"


def todo_line(todo: str) -> str:
    """'*할 일*: 수량을 정해 회신 — *12월 30일까지*'. 할 일은 AI가 메일에서 뽑은 글이라 특수문자를 막는다.
    사칭 메일의 요구가 회사 알림의 지시처럼 보이지 않도록, 비밀번호·링크·돈이 걸린 일에는 주의를 붙인다."""
    from app.utils.text_utils import DUE_SEP
    what, sep, due = escape_mrkdwn(todo).replace("*", "").partition(DUE_SEP)
    care = " (보낸 주소 먼저 확인)" if _RISKY_TODO.search(todo) else ""
    return f"*할 일*: {what}" + (f"{sep}*{due}*" if due else "") + care


# 표준 마크다운 → Slack mrkdwn 정규화용 패턴
# (Slack은 굵게가 별표 하나 *text*, 헤더(#) 문법 미지원)
_MD_HEADING_RE = re.compile(r'^[ \t]{0,3}#{1,6}[ \t]+', re.MULTILINE)  # 줄머리 #~###### 마크
_MD_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')                             # **굵게** → *굵게*
_MD_STRIKE_RE = re.compile(r'~~(.+?)~~')                              # ~~취소선~~ → ~취소선~


def normalize_mrkdwn(text: str) -> str:
    """AI가 만든 표준 마크다운을 Slack이 알아듣는 mrkdwn으로 정규화한다.

    두 가지 일을 한다:
    1) 표시 정규화 — Slack mrkdwn은 굵게가 별표 하나(*text*)이고 # 헤더 문법을
       지원하지 않으므로, 표준 마크다운(**굵게**, ~~취소선~~, # 제목)이 화면에
       기호 그대로 노출되는 것을 막는다. 요약 프롬프트에서 이미 장식을 금지하지만,
       그래도 섞여 나올 경우를 대비한 방어적 후처리다.
    2) Slack 특수문자(&, <, >) 이스케이프 — 요약은 외부 이메일 본문에서 파생된
       LLM 자유 텍스트라, 악의적 메일이 요약에 <url|위장문구> 형태를 심으면 Slack에
       위장 링크로 렌더될 수 있다. 이를 리터럴로 무력화한다(링크 위조 심층방어).

    주의: __굵게__(밑줄 두 개)는 변환하지 않는다. __init__ 등 개발 용어를 볼드로
    오변환하는 부작용이 방어 이득보다 크기 때문(요약 프롬프트가 이미 __ 금지).
    """
    if not text:
        return text
    # 1) Slack 특수문자 이스케이프 (위장 링크/멘션 injection 심층방어). & 를 먼저.
    text = escape_mrkdwn(text)
    # 2) 표준 마크다운 → Slack mrkdwn 정규화
    text = _MD_HEADING_RE.sub("", text)            # 줄머리 헤더 마크 제거(텍스트는 유지)
    text = _MD_BOLD_RE.sub(r"*\1*", text)          # **굵게** → *굵게*
    text = _MD_STRIKE_RE.sub(r"~\1~", text)        # ~~취소선~~ → ~취소선~
    return text.strip()


# Slack header 블록(plain_text)은 150자 한도. 한도를 넘기면 chat.postMessage가
# invalid_blocks 로 거절되고, 그러면 처리 완료 표시가 안 남아 메일이 읽지 않음 상태인
# 동안 5분마다 재시도·재실패가 반복된다(운영 관찰 2026-10-28: 제목 175~200자인 AWS
# 안내·일본 거래처 회신 체인 → 알림 영구 누락, 30일간 알림 945건 중 9건 유실).
# 예전 코드는 제목을 150자로 자른 뒤 접두어 "📧 "를 덧붙여 152자가 되는 실수가 있었다.
# 길이는 UTF-16 단위로 센다(이모지처럼 BMP 밖 문자는 2). Slack이 코드포인트로 세더라도
# 이 기준이 항상 같거나 더 보수적이라 안전하다.
SLACK_HEADER_MAX_LEN = 150
HEADER_SAFETY_MARGIN = 5
HEADER_TOTAL_MAX_LEN = SLACK_HEADER_MAX_LEN - HEADER_SAFETY_MARGIN   # 접두어 포함 상한(UTF-16 단위)
HEADER_PREFIX = "📧 "
HEADER_ELLIPSIS = "..."


def utf16_len(text: str) -> int:
    """Slack 길이 한도 계산용 — UTF-16 코드 유닛 수(BMP 밖 문자는 2로 계산)."""
    return len(text.encode("utf-16-le")) // 2


def build_header_text(subject: Optional[str]) -> str:
    """메일 제목으로 Slack header 블록 텍스트를 만든다(접두어 포함 145 유닛 이내 보장).

    상한 안에 들면 제목 그대로, 넘으면 앞부분만 남기고 "..."를 붙인다.
    문자 단위로 누적하므로 서로게이트 쌍(이모지)을 중간에서 자르지 않는다.
    """
    text = subject or "(제목 없음)"
    budget = HEADER_TOTAL_MAX_LEN - utf16_len(HEADER_PREFIX)
    if utf16_len(text) > budget:
        body_budget = budget - utf16_len(HEADER_ELLIPSIS)
        kept, used = [], 0
        for ch in text:
            w = utf16_len(ch)
            if used + w > body_budget:
                break
            kept.append(ch)
            used += w
        text = "".join(kept) + HEADER_ELLIPSIS
    return f"{HEADER_PREFIX}{text}"

from app.config import Config
from app.models import NotificationTarget, GmailEvent, AnalysisResult
from app.utils.logger import get_logger

logger = get_logger("slack_service")

class SlackService:
    def __init__(self):
        self.token = Config.SLACK_BOT_TOKEN
        if self.token:
            # Cloud Run 환경에서는 SSL 검증이 정상 작동
            self.client = WebClient(token=self.token)
            logger.info("Slack WebClient initialized successfully")
        else:
            self.client = None
            logger.warning("SLACK_BOT_TOKEN is not set. Notifications will be skipped.")
        self._file_scope = (0.0, False)  # (다시 확인할 시각, 파일 올리기 권한이 있는지)

    def can_send_files(self) -> bool:
        """봇에 파일 올리기 권한(files:write)이 있는지. 없으면 눌러도 안 되는 버튼을 보이지 않는다.
        권한은 슬랙 설정에서 켜므로, 켠 뒤 배포 없이 버튼이 나오도록 10분마다 다시 본다."""
        if not self.client:
            return False
        until, allowed = self._file_scope
        if time.time() >= until:
            try:
                headers = {k.lower(): v for k, v in self.client.auth_test().headers.items()}
                allowed = "files:write" in [s.strip() for s in str(headers.get("x-oauth-scopes", "")).split(",")]
            except Exception as e:  # 확인하지 못하면 마지막으로 알던 값을 쓴다
                logger.warning(f"Could not check Slack scopes: {e}")
            self._file_scope = (time.time() + 600, allowed)
        return allowed

    def send_notification(
        self,
        targets: List[NotificationTarget],
        event: GmailEvent,
        analysis: AnalysisResult
    ) -> bool:
        """
        Send notification to multiple Slack targets (users/channels).
        Returns True if all notifications succeed.
        """
        return bool(targets) and len(self.deliver(targets, event, analysis)) == len(targets)

    def deliver(
        self,
        targets: List[NotificationTarget],
        event: GmailEvent,
        analysis: AnalysisResult
    ) -> List[NotificationTarget]:
        """
        대상마다 따로 보내고, 실제로 받은 대상만 돌려준다.
        호출자는 받은 대상만 '보냄'으로 기록해야 한다 — 한 명이 실패했다고 전원을 미전송으로 두면
        이미 받은 동료에게 같은 알림이 다음 배치마다 또 간다.
        """
        if not self.client:
            logger.warning(f"Slack client not initialized. Skipping notification for {event.message_id}")
            return []

        blocks = self._build_blocks(event, analysis)
        fallback_text = self._build_fallback_text(event, analysis)
        delivered = []

        for target in targets:
            try:
                if self._post(target, fallback_text, blocks):
                    delivered.append(target)

            except SlackApiError as e:
                logger.error(f"Failed to send notification to {target.target_id}: {e.response['error']}")
            except Exception as e:
                logger.error(f"Unexpected error sending to {target.target_id}: {e}")

        return delivered

    def _post(self, target: NotificationTarget, text: str, blocks: list) -> bool:
        """대상 한 곳에 보낸다. Slack 오류는 예외로 올린다."""
        if target.target_type == "channel":
            channel_id = target.target_id
        elif target.target_type == "user":  # DM 방을 먼저 연다
            channel_id = self.client.conversations_open(users=[target.target_id])["channel"]["id"]
        else:
            logger.error(f"Unknown target type: {target.target_type} ({target.target_id})")
            return False
        self.client.chat_postMessage(channel=channel_id, text=text, blocks=blocks, unfurl_links=False)
        logger.info(f"Sent DM to user: {target.target_id}" if target.target_type == "user"
                    else f"Sent notification to channel: {target.target_id}")
        return True

    def _open(self, recipient_id: str) -> str:
        """보낼 방의 ID. 채널(C·G로 시작)은 그대로, 사람이면 DM 방을 연다."""
        if recipient_id.startswith(("C", "G")):
            return recipient_id
        return self.client.conversations_open(users=[recipient_id])["channel"]["id"]

    def send_message(self, target: NotificationTarget, text: str, blocks: list) -> bool:
        """메일 카드가 아닌 메시지(묶음·운영자 안내)를 보낸다. 실패하면 False."""
        if not self.client:
            logger.warning("Slack client not initialized. Message skipped.")
            return False
        try:
            return self._post(target, text, blocks)
        except SlackApiError as e:
            logger.error(f"Failed to send message to {target.target_id}: {e.response['error']}")
        except Exception as e:
            logger.error(f"Unexpected error sending message to {target.target_id}: {e}")
        return False

    def send_operator_dm(self, recipient_id: str, title: str, lines: List[str]) -> bool:
        """운영자에게 시스템 상태를 알린다 (app/services/ops_monitor.py). lines는 이미 이스케이프된 mrkdwn."""
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}}]
        text = ""
        for line in lines:
            if text and len(text) + len(line) > 2800:
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
                text = ""
            text += ("\n" if text else "") + line
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
        kind = "channel" if recipient_id.startswith(("C", "G")) else "user"
        return self.send_message(NotificationTarget(target_id=recipient_id, target_type=kind), title, blocks)

    def send_cost_alert_dm(
        self,
        recipient_id: str,
        current_cost_usd: float,
        limit_cost_usd: float,
        threshold_percent: float,
        date_str: str,
    ) -> bool:
        """
        비용 알림 전송. recipient_id는 Slack 사람 ID 또는 채널 ID.
        """
        if not self.client:
            logger.warning("Slack client not initialized. Cannot send cost alert.")
            return False
        try:
            percent_used = (current_cost_usd / limit_cost_usd * 100) if limit_cost_usd > 0 else 0
            channel_id = self._open(recipient_id)
            self.client.chat_postMessage(
                channel=channel_id,
                text=f"[비용 경고] AI 사용 비용이 한도의 {percent_used:.0f}%에 도달했습니다.",
                blocks=[
                    {
                        "type": "header",
                        "text": {"type": "plain_text", "text": "⚠️ AI 비용 경고", "emoji": True}
                    },
                    {
                        "type": "section",
                        "fields": [
                            {"type": "mrkdwn", "text": f"*날짜*\n{date_str}"},
                            {"type": "mrkdwn", "text": f"*사용 비율*\n{percent_used:.1f}% (알림 기준: {threshold_percent * 100:.0f}%)"},
                            {"type": "mrkdwn", "text": f"*현재 비용*\n${current_cost_usd:.4f}"},
                            {"type": "mrkdwn", "text": f"*일일 한도*\n${limit_cost_usd:.2f}"},
                        ]
                    },
                    {
                        "type": "context",
                        "elements": [{"type": "mrkdwn", "text": "몇 %에서 알릴지는 관리자 화면 → 설정에서 바꿀 수 있습니다."}]
                    }
                ]
            )
            logger.info(f"Cost alert DM sent to {recipient_id}: ${current_cost_usd:.4f}/${limit_cost_usd:.2f} ({percent_used:.1f}%)")
            return True
        except SlackApiError as e:
            logger.error(f"Failed to send cost alert DM to {recipient_id}: {e.response['error']}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error sending cost alert DM: {e}")
            return False

    def send_usage_spike_alert_dm(self, recipient_id: str, detail: dict) -> bool:
        """AI 사용량 급증 감지 DM. 최근 평균 대비 급증 시 즉시 통보(고정 한도와 무관)."""
        if not self.client:
            logger.warning("Slack client not initialized. Cannot send spike alert.")
            return False
        try:
            kind = detail.get("kind", "사용량 급증")
            mult = detail.get("multiplier", 0) or 0
            today_cost = detail.get("today_cost", 0.0)
            avg_cost = detail.get("avg_cost", 0.0)
            today_cpc = detail.get("today_cost_per_call", 0.0)
            recent_cpc = detail.get("recent_cost_per_call", 0.0)
            days = detail.get("sample_days", 0)
            date_str = detail.get("date", "")
            channel_id = self._open(recipient_id)
            self.client.chat_postMessage(
                channel=channel_id,
                text=f"[급증 경고] AI 사용량이 최근 {days}일 평균 대비 급증({kind})했습니다.",
                blocks=[
                    {"type": "header", "text": {"type": "plain_text", "text": "🚨 AI 사용량 급증 감지", "emoji": True}},
                    {"type": "section", "text": {"type": "mrkdwn",
                        "text": f"*{kind}* — 최근 {days}일 평균의 *{mult:.1f}배 기준*을 넘었습니다."}},
                    {"type": "section", "fields": [
                        {"type": "mrkdwn", "text": f"*날짜*\n{date_str}"},
                        {"type": "mrkdwn", "text": f"*오늘 비용*\n${today_cost:.4f}"},
                        {"type": "mrkdwn", "text": f"*최근 평균(일)*\n${avg_cost:.4f}"},
                        {"type": "mrkdwn", "text": f"*통당 비용(오늘/평균)*\n${today_cpc:.6f} / ${recent_cpc:.6f}"},
                    ]},
                    {"type": "context", "elements": [{"type": "mrkdwn",
                        "text": "고정 한도 이하라도 평소보다 크게 늘면 알립니다. 최근 배포/설정 변경을 확인하세요."}]},
                ]
            )
            logger.info(f"Usage spike alert DM sent to {recipient_id}: {kind}, today=${today_cost:.4f}")
            return True
        except SlackApiError as e:
            logger.error(f"Failed to send spike alert DM to {recipient_id}: {e.response['error']}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error sending spike alert DM: {e}")
            return False

    def _build_fallback_text(self, event: GmailEvent, analysis: AnalysisResult) -> str:
        """
        Build fallback text for notifications that don't support blocks.
        """
        category_text = {
            "notify": "알림",
            "silent": "무시"
        }
        
        category_display = category_text.get(analysis.category.value, "알림")
        return f"[{category_display}] {event.subject or '(제목 없음)'}"
    
    def _build_blocks(
        self,
        event: GmailEvent,
        analysis: AnalysisResult
    ) -> list:
        """
        Build Slack Block Kit message blocks with interactive buttons.
        Simplified design for business users - minimal emoji, clear information hierarchy.
        """
        # Category display mapping
        category_text = {
            "notify": "알림 필요",
            "silent": "알림 불필요"
        }
        category_display = category_text.get(analysis.category.value, "알림")
        
        # Source display mapping (한글화)
        source_text = {
            "rule": "자동 규칙",
            "llm": "AI 분석"
        }
        source_display = source_text.get(analysis.source.value, "시스템")
        
        recipients_str = ", ".join(event.recipients) if event.recipients else event.owner
        
        # Gmail link
        gmail_link = f"https://mail.google.com/mail/u/0/#search/rfc822msgid:{event.message_id}"
        
        # header 블록: 접두어 포함 145 유닛(UTF-16) 이내 보장 — Slack 한도 150, build_header_text 참고
        blocks = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": build_header_text(event.subject),
                    "emoji": True
                }
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*보낸사람*: {event.sender}\n*받는사람*: {event.owner}"
                }
            },
        ]

        if event.attachments:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": attachment_line(event.attachments), "verbatim": True}})

        if analysis.todo:  # verbatim: 메일에서 온 주소가 저절로 눌리는 링크로 바뀌지 않게 한다
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": todo_line(analysis.todo), "verbatim": True}})

        # Add AI Summary if available
        if analysis.summary:
            summary_text = normalize_mrkdwn(analysis.summary)
            blocks.append({
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"📝 *AI 핵심 요약*\n{summary_text}"
                }
            })

        blocks.extend([
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "Gmail 열기",
                            "emoji": False
                        },
                        "style": "primary",
                        "url": gmail_link,
                        "action_id": "open_gmail"
                    },
                    *([{
                        "type": "button",
                        "text": {"type": "plain_text", "text": "첨부 받기", "emoji": False},
                        "value": json.dumps({"message_id": event.message_id, "owner": event.owner}, ensure_ascii=False),
                        "action_id": "get_attachments",
                    }] if event.attachments and self.can_send_files() else []),
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "읽음 처리",
                            "emoji": False
                        },
                        "value": json.dumps({
                            "message_id": event.message_id,
                            "owner": event.owner
                        }, ensure_ascii=False),
                        "action_id": "mark_as_read_gmail"
                    },
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": "알림 끄기",
                            "emoji": False
                        },
                        "style": "danger",
                        # ensure_ascii=False: 한글·일본어 제목이 \uXXXX 로 6배 부풀어
                        # Slack 버튼 value 한도(2000자)를 넘겨 invalid_blocks 가 나는 것을 방지
                        "value": json.dumps({
                            "message_id": event.message_id,
                            "sender": event.sender,
                            "subject": event.subject
                        }, ensure_ascii=False),
                        "action_id": "silent_forever",
                        "confirm": build_silence_confirm(event.sender, event.subject)
                    }
                ]
            }
        ])
        
        return blocks

    def _build_message(self, event: GmailEvent, analysis: AnalysisResult) -> str:
        """
        Build legacy Slack message text (for backward compatibility).
        Used in dry-run mode.
        """
        category_text = {
            "notify": "알림 필요",
            "silent": "알림 불필요"
        }
        
        source_text = {
            "rule": "자동 규칙",
            "llm": "AI 분석"
        }
        
        category_display = category_text.get(analysis.category.value, "알림")
        source_display = source_text.get(analysis.source.value, "시스템")
        
        recipients_str = ", ".join(event.recipients) if event.recipients else event.owner
        
        message = f"""[{category_display}] 메일 감지
        
보낸사람: {event.sender}
제목: {event.subject or '(제목 없음)'}
받는사람: {recipients_str}

분류: {category_display} ({source_display})
이유: {analysis.reason}
시간: {to_kst(event.timestamp).strftime('%Y-%m-%d %H:%M:%S')} KST
"""
        return message

