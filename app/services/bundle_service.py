"""
bundle_service.py - 앱 심사 진행 소식을 하루 한 번 모아 보내기

[왜 필요한가] (2026-12-26)
  앱 심사 메일은 한 달 개인 알림 1,855건 중 544건이고, 그중 406건이 '심사 대기 → 심사 중 → 완료 → 출시' 같은
  진행 소식이다. 거절·메시지·파일 문제·출시 승인 대기는 바로 보내고(app/core/business_mail.py),
  진행 소식은 사람별로 쌓아 두었다가 매일 BUNDLE_HOUR_KST시(기본 오전 9시)에 한 통으로 보낸다.

[흐름]
  배치 중 대상 메일 발견 → queue()로 bundle_queue에 저장 → 시각이 지난 첫 배치가 send_due()로 전송
  → '보냄' 기록 후 대기열에서 삭제

[빠지거나 두 번 가지 않게]
  - 전송에 실패하면 대기열에 그대로 남아 다음 배치(5분 뒤)가 다시 보낸다.
  - 9시에 서버가 멈춰 있었어도 다시 켜진 뒤 첫 배치가 보낸다(시각이 아니라 '9시 전에 온 메일'을 찾기 때문).
    9시 직전에 온 메일이 9시 넘어 처리돼도 다음 날로 밀리지 않고 바로 다음 배치가 보낸다.
  - 사람별로 '보내는 중' 표시를 잡은 뒤 대기열을 다시 읽어, 배치가 겹쳐도 한쪽만 보낸다.
  - '보냄' 기록이 저장되지 않으면 대기열을 지우지 않고 보냈다고 적어 둔다. 지우면 다른 서버가 새 메일로 보고 또 쌓는다.
  - 기다리는 사이 그 사람이 차단했거나, 따로 받았거나, 더는 그 메일함을 받지 않는 메일은 보내지 않고 뺀다.

[Firestore] bundle_queue/{메일+사람 해시}: target_id, message_id, sender, subject, owner, received_at, queued_at, first_failed_at, sent_at
"""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from app.config import Config
from app.core.business_mail import classify_app_review
from app.models import GmailEvent, NotificationTarget
from app.services.slack_service import KST, escape_mrkdwn, to_kst
from app.utils.logger import get_logger

logger = get_logger("bundle_service")

COLLECTION_BUNDLE_QUEUE = "bundle_queue"
LEASE_KEY = "bundle"            # 사람별 '묶음 보내는 중' 표시 이름
MAX_ITEMS_PER_MESSAGE = 40      # Slack 메시지 한 통의 블록·글자 한도 안에 들도록
GIVE_UP_DAYS = 7                # 처음 실패한 뒤 이만큼 계속 못 보낸 것(탈퇴한 계정 등)은 포기한다
MERGE_MINUTES = 10              # 메일함 여러 곳에 온 같은 소식을 한 줄로 합치는 간격


def last_bundle_time(now: Optional[datetime] = None) -> datetime:
    """가장 최근에 지난 '모아 보내는 시각'(UTC). 이보다 먼저 온 메일이 보낼 차례다."""
    kst = (now or datetime.now(timezone.utc)).astimezone(KST)
    at = kst.replace(hour=Config.BUNDLE_HOUR_KST, minute=0, second=0, microsecond=0)
    return (at if kst >= at else at - timedelta(days=1)).astimezone(timezone.utc)


class BundleService:
    def __init__(self, state_store, slack_service):
        self.state_store = state_store
        self.slack_service = slack_service

    @property
    def db(self):
        return getattr(self.state_store, "db", None)

    def available(self) -> bool:
        """쌓아 둘 저장소가 있는지. 없으면(로컬 개발) 호출자가 평소처럼 바로 보낸다."""
        return self.db is not None

    # ── 쌓기 ──────────────────────────────────────────
    def queue(self, targets: List[NotificationTarget], event: GmailEvent) -> None:
        """대기열에 넣는다. 이미 있으면 그대로 둔다. 저장 오류는 예외로 알려 다음 배치가 다시 넣게 한다."""
        from google.api_core.exceptions import AlreadyExists
        for t in targets:
            ref = self.db.collection(COLLECTION_BUNDLE_QUEUE).document(self.state_store._make_doc_id(event.message_id, t.target_id))
            if ref.get().exists:
                continue
            try:
                ref.create({
                    "target_id": t.target_id,
                    "target_type": t.target_type,
                    "message_id": event.message_id,
                    "sender": event.sender,
                    "subject": (event.subject or "")[:300],
                    "owner": event.owner,
                    "received_at": event.timestamp,
                    "queued_at": datetime.now(timezone.utc),
                })
                logger.info(f"Queued for daily bundle: {event.message_id} -> {t.target_id}")
            except AlreadyExists:
                pass

    def waiting(self, message_id: str) -> List[str]:
        """이 메일이 묶음으로 가기를 기다리는 사람들 (같은 메일이 여러 메일함에 온 경우 처리 기록에는 첫 메일함 직원만 있다)."""
        if not self.available():
            return []
        return [(d.to_dict() or {}).get("target_id") for d in
                self.db.collection(COLLECTION_BUNDLE_QUEUE).where("message_id", "==", message_id).stream()]

    # ── 보내기 ────────────────────────────────────────
    def send_due(self, now: Optional[datetime] = None) -> int:
        """보낼 차례가 된 묶음을 사람별로 보낸다. 보낸 메일 수를 돌려준다."""
        if not self.available():
            return 0
        now = now or datetime.now(timezone.utc)
        due = self.db.collection(COLLECTION_BUNDLE_QUEUE).where("received_at", "<", last_bundle_time(now)).stream()
        people: Dict[Tuple[str, str], list] = OrderedDict()
        for doc in due:
            d = doc.to_dict() or {}
            people.setdefault((d.get("target_id"), d.get("target_type") or "user"), []).append(doc.reference)
        sent = 0
        for (target_id, target_type), refs in people.items():
            try:  # 한 사람의 문제로 다른 사람 묶음이 막히지 않게
                sent += self._send_to(NotificationTarget(target_id=target_id, target_type=target_type), refs, now)
            except Exception as e:
                logger.error(f"Bundle failed for {target_id}, will retry next batch: {e}")
        return sent

    def _send_to(self, target: NotificationTarget, refs: list, now: datetime) -> int:
        from app.services.learning_store import get_user_decision, get_user_preferences
        if not self.state_store.claim(LEASE_KEY, target.target_id):
            return 0  # 다른 배치가 이 사람 것을 보내는 중
        try:
            # 표시를 잡은 뒤에 다시 읽는다 — 방금 다른 배치가 보내고 지운 것을 또 보내지 않도록
            prefs = get_user_preferences(target.target_id) if target.target_type == "user" else []
            items = []
            for doc in self.db.get_all(refs):
                if not doc.exists:
                    continue
                item = doc.to_dict()
                item["_ref"] = doc.reference
                if item.get("sent_at"):  # 보냈는데 기록만 못 남긴 것 → 기록부터 다시
                    self._finish(item, target, now)
                    continue
                done = self.state_store.is_processed(item["message_id"], target.target_id)
                blocked = get_user_decision(target.target_id, item["sender"], item["subject"], prefs) == "silent"
                if done or blocked or not _still_receives(target, item["owner"]):
                    self._remove(doc.reference)
                    continue
                items.append(item)
            items.sort(key=lambda i: i["received_at"])

            parts = [items[i:i + MAX_ITEMS_PER_MESSAGE] for i in range(0, len(items), MAX_ITEMS_PER_MESSAGE)]
            sent = 0
            for n, part in enumerate(parts, 1):
                text, blocks = build_bundle_message(part, len(items), n, len(parts), now)
                if not self.slack_service.send_message(target, text, blocks):
                    self._give_up_old(items[sent:], target, now)
                    break
                sent += len(part)
                for item in part:
                    self._finish(item, target, now)
            if sent:
                logger.info(f"Sent daily bundle to {target.target_id}: {sent} mails")
            return sent
        finally:
            self.state_store.release(LEASE_KEY, target.target_id)

    def _finish(self, item: Dict[str, Any], target: NotificationTarget, now: datetime) -> None:
        """'보냄' 기록을 남긴 다음에 지운다 — 지우다 실패해도 다음 배치가 기록을 보고 정리만 한다."""
        if self.state_store.mark_processed(item["message_id"], target.target_id):
            self._remove(item["_ref"])
        elif not item.get("sent_at"):
            try:
                item["_ref"].update({"sent_at": now})
            except Exception as e:
                logger.error(f"Could not note a sent bundle item: {e}")

    @staticmethod
    def _give_up_old(items: list, target: NotificationTarget, now: datetime) -> None:
        for item in items:
            # 쌓인 때가 아니라 처음 실패한 때부터 잰다 — 오래 멈췄다 다시 켜진 첫 전송이 실패했다고 버리지 않도록
            if not item.get("first_failed_at"):
                item["_ref"].update({"first_failed_at": now})
            elif now - item["first_failed_at"] > timedelta(days=GIVE_UP_DAYS):
                logger.error(f"Bundle item dropped after {GIVE_UP_DAYS} days of failures: {item['message_id']} -> {target.target_id}")
                BundleService._remove(item["_ref"])

    @staticmethod
    def _remove(ref) -> None:
        try:
            ref.delete()
        except Exception as e:
            logger.error(f"Could not remove bundle queue record (cleaned up next batch): {e}")


def _still_receives(target: NotificationTarget, mailbox: str) -> bool:
    """쌓인 뒤에 알림을 껐거나 그 메일함을 뺀 사람인지 확인한다. 설정을 못 읽었으면 받는 것으로 본다."""
    from app.services.routing_store import RoutingStore
    routes = RoutingStore()
    if not routes.get_all_monitored_emails():
        return True
    return target.target_id in [t.target_id for t in routes.get_targets_for_gmail(mailbox or "")]


# ── 메시지 모양 ───────────────────────────────────────
def _when(at: datetime, now: datetime) -> str:
    at, today = to_kst(at), to_kst(now).date()
    day = {0: "오늘", 1: "어제"}.get((today - at.date()).days) or f"{at.month}/{at.day}"
    return f"{day} {at:%H:%M}"


def _merge(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """메일함 여러 곳에 온 같은 소식(같은 제목, 10분 안)을 한 줄로 합친다.

    같은 메일함에 또 온 것은 취소 후 다시 제출한 새 소식이므로 합치지 않는다(합치면 마지막 상태가 틀리게 보인다).
    """
    lines: List[Dict[str, Any]] = []
    latest: Dict[str, Dict[str, Any]] = {}
    for item in items:
        same = latest.get(item["subject"])
        owner = item.get("owner")
        if same and owner not in same["owners"] and item["received_at"] - same["received_at"] <= timedelta(minutes=MERGE_MINUTES):
            same["count"] += 1
            same["owners"].add(owner)
            continue
        line = {**item, "count": 1, "owners": {owner}}
        latest[item["subject"]] = line
        lines.append(line)
    return lines


def build_bundle_message(items: List[Dict[str, Any]], total: int, part: int, parts: int, now: datetime) -> Tuple[str, list]:
    """(미리보기 글, Slack 블록). 앱별로 묶고 시간 순서로 적는다."""
    title = f"앱 심사 소식 모음 {total}통" + (f" ({part}/{parts})" if parts > 1 else "")
    apps: Dict[str, List[str]] = OrderedDict()
    for line in _merge(items):
        kind = classify_app_review(line["sender"], line["subject"])
        label, app = (kind[1], kind[2]) if kind else (line["subject"], "그 밖의 소식")
        link = "https://mail.google.com/mail/u/0/#search/rfc822msgid:" + quote(line["message_id"].strip("<>"), safe="@._-+=")
        count = f" ({line['count']}통)" if line["count"] > 1 else ""
        apps.setdefault(app, []).append(f"• {_when(line['received_at'], now)}  {escape_mrkdwn(label)[:300]}{count}  <{link}|메일 보기>")

    blocks: list = [{"type": "header", "text": {"type": "plain_text", "text": f"📱 {title}", "emoji": True}}]
    for app, lines in apps.items():
        text = f"*{escape_mrkdwn(app[:80])}*"
        for line in lines:
            if len(text) + len(line) > 2800:  # section 한 칸은 3,000자까지
                blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
                text = ""
            text += ("\n" if text else "") + line
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        "거절·심사팀 메시지·앱 파일 문제·출시 승인은 모으지 않고 바로 알립니다."}]})
    return title, blocks
