"""
2026-12-29 반송 메일(보낸 메일이 전달되지 않음)은 바로 알림

거래처 메일 서버가 보낸 '배달되지 않음: Re: …'을 AI가 중요하지 않다고 보고 무시해, 답장이 가지 않은 것을 몰랐다.
"""
import base64

import pytest

from app.models import GmailEvent, ImportanceCategory
from app.services.gmail_service import GmailService
from tests.test_bundle_and_ops import db, kst, store, world  # noqa: F401 (fixture)
from tests.test_business_mail_rescue import clf  # noqa: F401 (fixture)

NOTIFY, SILENT = ImportanceCategory.NOTIFY, ImportanceCategory.SILENT
b64 = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")
text = lambda s: {"mimeType": "text/plain", "filename": "", "body": {"data": b64(s)}}
REPORT = "Original-Recipient: rfc822;who@partner.co.kr\r\nFinal-Recipient: rfc822;who@partner.co.kr\r\nAction: {}\r\nStatus: 5.1.10\r\n"


def _status(action, name="", mime="message/delivery-status"):
    return {"mimeType": mime, "filename": name, "body": {"attachmentId": "A1", "size": 363} if name else {},
            "parts": [text(REPORT.format(action))]}


def _mail(subject, sender, parts, mime="multipart/report"):
    return {"id": "g1", "payload": {"mimeType": mime, "parts": parts, "headers": [
        {"name": "Subject", "value": subject}, {"name": "From", "value": sender}, {"name": "Message-ID", "value": "<b1@x>"}]}}


def _read(mail):
    return GmailService._parse_gmail_message(GmailService.__new__(GmailService), mail, "team@example.com")


HEADERS = {"mimeType": "text/rfc822-headers", "filename": "ATT00002", "body": {"attachmentId": "A2", "size": 7441}}
ICON = {"mimeType": "image/png", "filename": "icon.png", "body": {"attachmentId": "A3", "size": 9},
        "headers": [{"name": "Content-ID", "value": "<icon.png>"}, {"name": "Content-Disposition", "value": "attachment; filename=\"icon.png\""}]}
MY_FILE = {"mimeType": "message/rfc822", "filename": "", "parts": [
    {"mimeType": "application/pdf", "filename": "제안서.pdf", "body": {"attachmentId": "A4", "size": 9}}]}

# 실제로 받은 반송 메일들의 모양 (제목·보낸 주소·구성)
REAL = [
    ("배달되지 않음: Re: 월 이용료 확인 요청", "postmaster <postmaster@partner.co.kr>", [text("배달하지 못함"), _status("failed", "ATT00001"), HEADERS]),
    ("Undeliverable: 資料請求の御礼", "postmaster@partner.co.jp", [text("too large"), _status("failed")]),
    ("Returned mail: see transcript for details", "Mail Delivery Subsystem <MAILER-DAEMON@www1.partner.ne.jp>", [text("no such user"), _status("failed"), MY_FILE]),
    ("Undelivered Mail Returned to Sender", "MAILER-DAEMON@partner.ne.jp", [text("quota"), _status("failed")]),
    ("Delivery Status Notification (Failure)", "Mail Delivery Subsystem <mailer-daemon@googlemail.com>",
     [{"mimeType": "multipart/related", "parts": [text("주소를 찾을 수 없음"), ICON]}, _status("failed")]),
]


@pytest.mark.parametrize("subject,sender,parts", REAL)
def test_real_bounces_are_notified_without_ai_judgment(clf, subject, sender, parts):
    event = _read(_mail(subject, sender, parts))
    assert event.bounced and event.attachments == [], "아이콘·진단 기록·내가 보냈던 파일은 첨부로 보이지 않는다"
    r = clf.classify(event)
    assert r.category == NOTIFY and r.summary and "반송" in r.reason and clf.asked == []


@pytest.mark.parametrize("subject", ["配信不能: お見積り", "无法投递: 报价", "Unzustellbar: Angebot", "배달되지 않음: 세미나 할인 이벤트 안내"])
def test_language_and_subject_do_not_matter(clf, subject):
    assert clf.classify(_read(_mail(subject, "postmaster@partner.com", [text("x"), _status("failed")]))).category == NOTIFY


@pytest.mark.parametrize("action", ["failed", "Failed", "failed (user unknown)"])
def test_ways_to_write_failed(action):
    assert _read(_mail("s", "postmaster@x.com", [text("x"), _status(action)])).bounced
    assert _read(_mail("s", "postmaster@x.com", [text("x"), _status(action, mime="message/global-delivery-status")])).bounced


def test_one_failed_recipient_among_many_is_a_bounce():
    many = {"mimeType": "message/delivery-status", "parts": [text(REPORT.format("relayed")), text(REPORT.format("failed"))]}
    assert _read(_mail("s", "postmaster@x.com", [text("x"), many])).bounced


@pytest.mark.parametrize("action", ["delayed", "delivered", "relayed", "expanded"])
def test_delay_and_receipt_are_not_bounces(clf, action):
    event = _read(_mail("Delivery Status Notification (Delay)", "mailer-daemon@googlemail.com", [text("Action: failed"), _status(action)]))
    assert not event.bounced and clf.classify(event).category == SILENT, "다시 보내는 중이라는 안내는 지금처럼 알리지 않는다"


def test_other_mail_is_not_a_bounce():
    bounce = _mail("s", "postmaster@x.com", [text("x"), _status("failed")])["payload"]
    forwarded = _mail("이거 왜 안 갔을까요", "kim@x.com", [text("봐 주세요"), {"mimeType": "message/rfc822", "parts": [bounce]}], "multipart/mixed")
    assert not _read(forwarded).bounced, "동료가 반송 메일을 첨부해 물어본 메일"
    assert not _read(_mail("Dmarc Aggregate Report", "postmaster@amazonses.com", [text("Action: failed")], "multipart/mixed")).bounced
    assert not _read(_mail("ご連絡ありがとうございます", "postmaster@shop.jp", [], "text/plain")).bounced


@pytest.mark.parametrize("wrapper", ["multipart/signed", "multipart/mixed"])
def test_bounce_wrapped_once_more_is_still_a_bounce(wrapper):
    """전자서명을 하거나 그룹 주소의 안내 문구를 붙이면 반송 메일이 한 겹 더 감싸인다."""
    report = {"mimeType": "multipart/report", "parts": [text("x"), _status("failed", mime="Message/Delivery-Status")]}
    assert _read(_mail("배달되지 않음: 회의 자료", "postmaster@x.com", [report, text("-- 안내")], wrapper)).bounced


@pytest.mark.parametrize("report", [
    {"mimeType": "message/delivery-status"}, {"mimeType": "message/delivery-status", "parts": [None]},
    {"mimeType": "message/delivery-status", "parts": [{"body": None}, {"body": {"data": 7}}]},
])
def test_broken_report_never_loses_the_mail(report):
    """전달 기록이 깨져도 판정만 '반송 아님'이 된다 — 메일 읽기까지 실패하면 알림이 아예 사라진다."""
    event = _read(_mail("배달되지 않음: 회의 자료", "postmaster@x.com", [text("본문"), report]))
    assert event and not event.bounced and event.raw_data["body_text"] == "본문"


@pytest.mark.parametrize("subject,sender", [
    ("배달되지 않음: (광고) 12월 특가", "postmaster@x.com"), ("배달되지 않음: 12월 뉴스레터", "postmaster@x.com"), ("Undeliverable: hi", "postmaster@notion.so"),
])
def test_blocked_words_and_senders_still_win(clf, subject, sender):
    event = _read(_mail(subject, sender, [text("x"), _status("failed")]))
    assert event.bounced and clf.classify(event).category == SILENT


# ── 전송 ──────────────────────────────────────────────
def _bounce(mid, bounced=True, at=None):
    return GmailEvent(timestamp=at or kst(25, 20), message_id=mid, subject="Delivery Status Notification (Failure)",
                      sender="mailer-daemon@googlemail.com", owner="team@example.com", event_type="UNREAD", bounced=bounced)


def test_bounces_returning_together_are_all_sent_at_once(world):
    """구글 반송은 제목이 늘 같다. 세 명에게 보낸 메일이 한꺼번에 돌아와도 세 통 모두 바로, 한 번씩만 간다."""
    world.users = ["U1"]
    for _ in range(2):
        for i in range(3):
            world.main.process_single_event(_bounce(f"<b{i}@g>"))
    assert world.slack.cards == [("U1", f"<b{i}@g>") for i in range(3)]


def test_other_mail_with_the_same_subject_still_waits(world):
    world.users = ["U1"]
    for i in range(3):
        world.main.process_single_event(_bounce(f"<n{i}@g>", bounced=False))
    assert world.slack.cards == [("U1", "<n0@g>")]


def test_bounce_at_night_waits_for_the_morning(world):
    world.users, world.at = ["U1"], kst(26, 2)
    world.main.process_single_event(_bounce("<b@g>", at=kst(26, 2)))
    assert world.slack.cards == [] and world.bundles.waiting("<b@g>") == ["U1"]
