"""
bundle_service.py - 새벽 알림과 앱 심사 진행 소식을 아침에 한 통으로 모아 보내기

[왜 필요한가]
  - 새벽 알림 (2026-12-28): 자정~오전 9시 30분에 한 달 219건이 갔고, 아침까지 기다리면 안 되는 것은 10건 남짓이었다.
    보안 경고·결제 문제·인증번호·긴급(business_mail.urgent_kind)만 바로 보내고 나머지는 아침까지 기다린다.
  - 앱 심사 진행 소식 (2026-12-26): 한 달 406건이 '심사 대기 → 심사 중 → 완료 → 출시' 같은 읽기만 하면 되는 소식이다.
    낮에 와도 모은다. 거절·메시지·파일 문제·출시 승인 대기는 낮이면 바로, 새벽이면 아침 한 통에 넣는다.
  둘 다 사람별로 쌓아 두었다가 매일 BUNDLE_TIME_KST(기본 09:30)에 한 통으로 보낸다.

[흐름]
  배치 중 대상 메일 발견 → queue()로 bundle_queue에 저장 → 시각이 지난 첫 배치가 send_due()로 전송
  → '보냄' 기록 후 대기열에서 삭제

[빠지거나 두 번 가지 않게]
  - 전송에 실패하면 대기열에 그대로 남아 다음 배치(5분 뒤)가 다시 보낸다.
  - 그 시각에 서버가 멈춰 있었어도 다시 켜진 뒤 첫 배치가 보낸다(시각이 아니라 '그 전에 온 메일'을 찾기 때문).
    직전에 온 메일이 시각을 넘겨 처리돼도 다음 날로 밀리지 않고 그 배치가 바로 보낸다.
    다만 새벽에 다시 켜졌으면 아침까지 기다린다.
  - 사람별로 '보내는 중' 표시를 잡은 뒤 대기열을 다시 읽어, 배치가 겹쳐도 한쪽만 보낸다.
  - '보냄' 기록이 저장되지 않으면 대기열을 지우지 않고 보냈다고 적어 둔다. 지우면 다른 서버가 새 메일로 보고 또 쌓는다.
  - 기다리는 사이 그 사람이 차단했거나, 따로 받았거나, 더는 그 메일함을 받지 않는 메일은 보내지 않고 뺀다.

[Firestore] bundle_queue/{메일+사람 해시}: target_id, message_id, sender, subject, summary, owner, received_at, queued_at, first_failed_at, sent_at
"""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from app.config import Config
from app.core.business_mail import NOTIFY, classify_app_review, urgent_kind
from app.models import GmailEvent, NotificationTarget
from app.services.settings_store import QUICK
from app.services.slack_service import KST, escape_mrkdwn, to_kst
from app.utils.logger import get_logger

logger = get_logger("bundle_service")

COLLECTION_BUNDLE_QUEUE = "bundle_queue"
LEASE_KEY = "bundle"            # 사람별 '묶음 보내는 중' 표시 이름
MAX_ITEMS_PER_MESSAGE = 40      # Slack 메시지 한 통의 블록·글자 한도 안에 들도록 메일 수와 글자 수를 함께 제한한다
MAX_CHARS_PER_MESSAGE = 9000
GIVE_UP_DAYS = 7                # 처음 실패한 뒤 이만큼 계속 못 보낸 것(탈퇴한 계정 등)은 포기한다
MERGE_MINUTES = 10              # 메일함 여러 곳에 온 같은 소식을 한 줄로 합치는 간격


class StorageStuck(Exception):
    """'보내는 중' 표시를 저장하지 못함. 한 사람에 1분씩 기다리다 배치 제한 시간(9분)을 넘기지 않게 나머지는 다음 배치로 미룬다."""


def last_bundle_time(now: Optional[datetime] = None) -> datetime:
    """가장 최근에 지난 '모아 보내는 시각'(UTC). 이보다 먼저 온 메일이 보낼 차례다."""
    kst = (now or datetime.now(timezone.utc)).astimezone(KST)
    at = kst.replace(hour=Config.BUNDLE_TIME_KST.hour, minute=Config.BUNDLE_TIME_KST.minute, second=0, microsecond=0)
    return (at if kst >= at else at - timedelta(days=1)).astimezone(timezone.utc)


def is_night(at: datetime) -> bool:
    """자정부터 '모아 보내는 시각' 전까지인지 (한국 시간)."""
    return to_kst(at).time() < Config.BUNDLE_TIME_KST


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

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    # ── 쌓기 ──────────────────────────────────────────
    def waits_for_morning(self, event: GmailEvent) -> bool:
        """새벽이라 아침까지 기다릴 알림인지. 급한 종류는 기다리지 않는다.

        지금 시각도 본다 — 자정 직전에 와서 자정에 처리되거나, 멈췄다가 새벽에 다시 켜져 밀린 메일을 처리할 때도 울리면 안 된다.
        """
        return (is_night(event.timestamp) or is_night(self._now())) and not urgent_kind(event.sender, event.subject)

    def queue(self, targets: List[NotificationTarget], event: GmailEvent, summary: Optional[str] = None) -> None:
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
                    "summary": _first_line(summary),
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
                self.db.collection(COLLECTION_BUNDLE_QUEUE).where("message_id", "==", message_id).stream(**QUICK)]

    # ── 보내기 ────────────────────────────────────────
    def send_due(self, now: Optional[datetime] = None) -> int:
        """보낼 차례가 된 묶음을 사람별로 보낸다. 보낸 메일 수를 돌려준다."""
        if not self.available():
            return 0
        now = now or self._now()
        if is_night(now):  # 멈췄다가 새벽에 다시 켜졌어도 밀린 묶음은 아침에 보낸다
            return 0
        due = self.db.collection(COLLECTION_BUNDLE_QUEUE).where("received_at", "<", last_bundle_time(now)).stream(**QUICK)
        people: Dict[Tuple[str, str], list] = OrderedDict()
        for doc in due:
            d = doc.to_dict() or {}
            people.setdefault((d.get("target_id"), d.get("target_type") or "user"), []).append(doc.reference)
        sent = 0
        for (target_id, target_type), refs in people.items():
            try:  # 한 사람의 문제로 다른 사람 묶음이 막히지 않게
                sent += self._send_to(NotificationTarget(target_id=target_id, target_type=target_type), refs, now)
            except StorageStuck:
                logger.error("Cannot save anything now, the remaining bundles wait for the next batch")
                break
            except Exception as e:
                logger.error(f"Bundle failed for {target_id}, will retry next batch: {e}")
        return sent

    def _send_to(self, target: NotificationTarget, refs: list, now: datetime) -> int:
        from app.services.learning_store import get_user_decision, get_user_preferences
        claimed = self.state_store.claim(LEASE_KEY, target.target_id)
        if claimed is None:
            raise StorageStuck()
        if not claimed:
            return 0  # 다른 배치가 이 사람 것을 보내는 중
        items: List[Dict[str, Any]] = []
        sent = 0
        try:
            # 표시를 잡은 뒤에 다시 읽는다 — 방금 다른 배치가 보내고 지운 것을 또 보내지 않도록
            prefs = get_user_preferences(target.target_id) if target.target_type == "user" else []
            for doc in self.db.get_all(refs):
                if not doc.exists:
                    continue
                item = doc.to_dict()
                item["_ref"] = doc.reference
                if item.get("sent_at"):  # 보냈는데 기록만 못 남긴 것 → 기록부터 다시
                    self._finish(item, target, now)
                    continue
                done = self.state_store.is_sent(item["message_id"], target.target_id)
                blocked = get_user_decision(target.target_id, item["sender"], item["subject"], prefs) == "silent"
                if done or blocked or not _still_receives(target, item["owner"]):
                    self._remove(doc.reference)
                    continue
                if self.state_store.claim(item["message_id"], target.target_id):
                    items.append(item)  # 못 잡았으면 관리자가 막 [알림 전송]한 것 → 남겨 두고 다음 배치가 확인한다
            items.sort(key=lambda i: (_is_app_news(i), i["received_at"]))

            title, parts = bundle_title(items), _split(items)
            for n, part in enumerate(parts, 1):
                text, blocks = build_bundle_message(part, title + (f" ({n}/{len(parts)})" if len(parts) > 1 else ""), now)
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
            for item in items[sent:]:
                self.state_store.release(item["message_id"], target.target_id)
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
def _is_app_news(item: Dict[str, Any]) -> bool:
    """'앱 심사 소식' 칸에 넣을 메일인지. 애플이 보낸 처음 보는 문구는 일반 메일로 요약과 함께 보여 준다."""
    return classify_app_review(item["sender"], item["subject"]) is not None


def _cut(text: Optional[str], limit: int) -> str:
    text = " ".join((text or "").split())  # 제목에 줄바꿈이 든 메일이 있다
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _first_line(summary: Optional[str]) -> str:
    """요약 세 줄 중 첫 줄 (글머리·강조 기호 없이)."""
    line = next((l for l in (summary or "").splitlines() if l.strip(" •-*\t")), "")
    return _cut(line.replace("*", "").strip().lstrip("•- "), 150)


def _when(at: datetime, now: datetime) -> str:
    at, today = to_kst(at), to_kst(now).date()
    day = {0: "오늘", 1: "어제"}.get((today - at.date()).days) or f"{at.month}/{at.day}"
    return f"{day} {at:%H:%M}"


def _link(item: Dict[str, Any]) -> str:
    message_id = quote(item["message_id"].strip("<>"), safe="@._-+=")
    if len(message_id) > 1000:  # 일부러 길게 만든 메일 번호 하나가 Slack 한도를 넘겨 묶음 전체를 막지 않게
        return "(메일함에서 확인)"
    return f"<https://mail.google.com/mail/u/0/#search/rfc822msgid:{message_id}|메일 보기>"


def _merge(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """10분 안에 여러 메일함으로 온 같은 앱 심사 소식을 한 줄로 합친다.

    같은 메일함에 또 온 것은 취소 후 다시 제출한 새 소식이라, 합치면 마지막 상태가 틀리게 보인다.
    일반 메일은 제목이 같아도 내용이 다를 수 있어(가게별 정산, 손님별 문의) 합치지 않는다.
    """
    lines: List[Dict[str, Any]] = []
    latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for item in items:
        key, owner = (item["sender"], item["subject"]), item.get("owner")
        same = latest.get(key)
        if (same and _is_app_news(item) and owner not in same["owners"]
                and item["received_at"] - same["received_at"] <= timedelta(minutes=MERGE_MINUTES)):
            same["count"] += 1
            same["owners"].add(owner)
            continue
        line = {**item, "count": 1, "owners": {owner}}
        latest[key] = line
        lines.append(line)
    return lines


def _split(items: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Slack 한 통에 들어갈 만큼씩 나눈다."""
    parts: List[List[Dict[str, Any]]] = []
    size = 0
    for item in items:
        length = len(_line(item, item["received_at"]))
        if not parts or len(parts[-1]) >= MAX_ITEMS_PER_MESSAGE or size + length > MAX_CHARS_PER_MESSAGE:
            parts.append([])
            size = 0
        parts[-1].append(item)
        size += length
    return parts


def _night_range() -> str:
    """메시지에 적는 모으는 시간 (사용자 지정 표기, 2026-12-28)."""
    at = Config.BUNDLE_TIME_KST
    return f"00시부터 {at:%H}시{f' {at:%M}분' if at.minute else ''}까지"


def bundle_title(items: List[Dict[str, Any]]) -> str:
    news = sum(map(_is_app_news, items))
    return " · ".join(f"{name} {n}통" for name, n in ((f"{_night_range()} 온 메일", len(items) - news), ("앱 심사 소식", news)) if n)


def _line(item: Dict[str, Any], now: datetime) -> str:
    """메일 한 통. 일반 메일과 할 일이 있는 앱 심사 메일은 제목을 굵게 쓰고 아래 인용 칸에 요약을 붙인다."""
    count = f" ({item['count']}통)" if item.get("count", 1) > 1 else ""
    kind = classify_app_review(item["sender"], item["subject"])
    if kind:
        text, detail = _cut(kind[1], 200), []
        if kind[0] == NOTIFY:
            detail = [item.get("summary") or "확인이 필요합니다."]
    else:
        text, detail = _cut(item["subject"], 100) or "(제목 없음)", [_cut(item["sender"], 60), item.get("summary")]
    text = escape_mrkdwn(text)
    if not detail:
        return f"• {_when(item['received_at'], now)}  {text}{count}  {_link(item)}"
    text = text.replace("*", "∗")  # 제목 속 별표에서 굵은 글씨가 끊기지 않게
    return (f"• {_when(item['received_at'], now)}  *{text}*{count}  {_link(item)}\n"
            f"> {' — '.join(escape_mrkdwn(d) for d in detail if d)}")


def build_bundle_message(items: List[Dict[str, Any]], title: str, now: datetime) -> Tuple[str, list]:
    """(미리보기 글, Slack 블록). 새벽에 온 메일을 먼저, 앱 심사 소식은 앱별로 묶어 시간 순서로 적는다. 이모지는 쓰지 않는다(사용자 요청)."""
    groups: Dict[str, List[str]] = OrderedDict()
    for line in _merge(items):
        kind = classify_app_review(line["sender"], line["subject"])
        groups.setdefault(_cut(kind[2], 80) if kind else "", []).append(_line(line, now))

    blocks: list = [{"type": "header", "text": {"type": "plain_text", "text": title, "emoji": True}}]
    # verbatim: 메일 제목·요약에 든 주소가 저절로 눌리는 링크로 바뀌지 않게 한다
    section = lambda text: blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}})
    for app, lines in groups.items():
        text = f"*[앱 심사] {escape_mrkdwn(app)}*" if app else ""
        for line in lines:
            if len(text) + len(line) > 2800:  # section 한 칸은 3,000자까지
                section(text)
                text = ""
            text += ("\n" if text else "") + line
        section(text)
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"{_night_range()} 온 알림과 앱 심사 진행 소식을 모았습니다. "
        "보안 경고·결제 문제·인증번호·긴급 메일은 모으지 않고 바로 알립니다."}]})
    return title, blocks
