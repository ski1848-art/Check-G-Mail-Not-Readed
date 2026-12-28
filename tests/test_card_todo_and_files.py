"""
2026-12-28 카드에 더한 것: 할 일 한 줄, 첨부파일 표시, [첨부 받기]
"""
import base64
import hashlib
import hmac
import json
import threading
import time
import unicodedata
from types import SimpleNamespace

import pytest
from slack_sdk.errors import SlackApiError

import app.services.attachment_service as att
from app.config import Config
from app.models import AnalysisResult, GmailEvent, ImportanceCategory
from app.services.attachment_service import AttachmentService
from app.services.gmail_service import GmailService
from app.services.slack_service import SlackService, attachment_line, todo_line
from app.utils.text_utils import split_todo
from tests.test_bundle_and_ops import _event, db, kst, store, world  # noqa: F401 (fixture)

SUMMARY = "• 첫째 줄 요약입니다\n• 둘째 줄\n• 셋째 줄"
b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")


# ── 할 일 한 줄 ─────────────────────────────────────
def test_todo_and_due_are_split_from_summary():
    text = f"{SUMMARY}\n할 일: 주문 수량을 정해 회신\n기한: 12월 30일"
    assert split_todo(text, "12/30까지 수량 회신 부탁드립니다") == (SUMMARY, "주문 수량을 정해 회신 — 12월 30일까지")


@pytest.mark.parametrize("line", ["할 일: 없음", "할 일: 없음.", "할일: 해당 없음", "할 일:", "• 할 일: 없음", "**할 일:** 없음"])
def test_no_todo_means_no_line(line):
    assert split_todo(f"{SUMMARY}\n{line}\n기한: 없음", "본문") == (SUMMARY, None)


def test_text_without_todo_lines_is_unchanged():
    assert split_todo(SUMMARY, "본문") == (SUMMARY, None) and split_todo(None, "본문") == (None, None)


def test_numbers_not_in_the_mail_are_never_shown():
    """AI가 지어낸 금액·날짜가 카드에 오르면 안 된다."""
    assert split_todo("할 일: 50,000원 결제\n기한: 없음", "30,000원을 결제해 주세요")[1] is None
    assert split_todo("할 일: 견적서 회신\n기한: 1월 5일", "빠른 회신 부탁드립니다")[1] == "견적서 회신"
    assert split_todo("할 일: 1,200,000원 결제\n기한: 01월 05일", "1200000원, 1월 5일까지")[1] == "1,200,000원 결제 — 01월 05일까지"


@pytest.mark.parametrize("due,source,shown", [
    ("1월 5일", "Please reply by Jan 5", "회신 — 1월 5일까지"),            # 영어 달 이름
    ("오늘 중", "오늘 중 회신 부탁드립니다", "회신 — 오늘 중"),                # 메일에 그대로 있는 말
    ("금요일", "please reply by Friday", "회신"),                          # 옮긴 말은 믿지 않는다
    ("20261129", "사용기간 만료일 20261129", "회신 — 2026-11-29까지"),
    ("1월 5일까지", "1월 5일까지 회신", "회신 — 1월 5일까지"),
])
def test_due_date_rules(due, source, shown):
    assert split_todo(f"할 일: 회신\n기한: {due}", source)[1] == shown


def test_due_already_in_todo_is_not_repeated():
    assert split_todo("할 일: 12월 9일까지 인보이스 제출\n기한: 12월 9일까지", "12월 9일까지")[1] == "12월 9일까지 인보이스 제출"


@pytest.mark.parametrize("todo", ["필요시 문의", "내용 확인 후 필요 시 승인", "인증번호 입력"])
def test_phrases_that_are_not_tasks_are_dropped(todo):
    assert split_todo(f"할 일: {todo}\n기한: 없음", "본문")[1] is None


def test_long_todo_is_cut():
    assert len(split_todo("할 일: " + "가" * 300, "본문")[1]) == 80


def test_classifier_puts_todo_in_result(world):  # noqa: F811
    world.main.classifier.llm_service.summarize_email = lambda e: (f"{SUMMARY}\n할 일: 견적서 회신\n기한: 없음", None)
    result = world.main.classifier.classify(_event("견적 요청"))
    assert (result.summary, result.todo) == (SUMMARY, "견적서 회신")


# ── 카드 모양 ───────────────────────────────────────
def _slack(files_allowed=True):
    s = SlackService()
    s.can_send_files = lambda: files_allowed
    return s


def _blocks(todo=None, files=(), files_allowed=True):
    event = _event().model_copy(update={"attachments": list(files)})
    return _slack(files_allowed)._build_blocks(event, AnalysisResult(score=1, category=ImportanceCategory.NOTIFY, reason="r", summary=SUMMARY, todo=todo))


def test_card_without_todo_or_files_is_exactly_as_before():
    assert [b["type"] for b in _blocks()] == ["header", "section", "section", "actions"]


def test_todo_sits_right_above_the_ai_summary():
    blocks = _blocks("수량 회신 — 12월 30일까지", ["a.pdf"])
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert texts[0].startswith("*보낸사람*") and texts[1] == "*첨부파일*: 1개 — a.pdf"
    assert texts[2] == "*할 일*: 수량 회신 — *12월 30일까지*" and texts[3].startswith("📝 *AI 핵심 요약*")


def test_download_button_only_when_bot_may_upload():
    assert "accessory" not in _blocks(files=["a.pdf"], files_allowed=False)[2]
    button = _blocks(files=["a.pdf"])[2]["accessory"]
    assert button["action_id"] == "get_attachments" and json.loads(button["value"]) == {"message_id": "<m1@x>", "owner": "team@example.com"}


def test_mail_text_cannot_become_links_or_mentions():
    assert "<" not in attachment_line(["<https://evil.com|견적서>.pdf"]) and "<" not in todo_line("<!channel> 확인")


def test_risky_todo_tells_to_check_the_sender():
    assert todo_line("변경된 계좌로 송금 — 1월 5일까지") == "*할 일*: 변경된 계좌로 송금 — *1월 5일까지* (보낸 주소 먼저 확인)"
    assert "먼저 확인" not in todo_line("견적서 회신")


def test_attachment_line_limits():
    line = attachment_line(["가" * 200 + ".xlsx", "b.pdf", "c.pdf", "d.pdf", "e.pdf"])
    assert line.startswith("*첨부파일*: 5개 — 가") and "….xlsx, b.pdf, c.pdf 외 2개" in line and len(line) < 100
    assert len(attachment_line(["<" * 200] * 20)) < 3000  # Slack 한 칸 한도


# ── 파일 권한 확인 ──────────────────────────────────
def _scoped(scopes):
    s = SlackService()
    s.calls = []
    s.client = SimpleNamespace(auth_test=lambda: s.calls.append(1) or SimpleNamespace(headers={"X-OAuth-Scopes": scopes}))
    return s


def test_scope_is_read_from_slack_and_remembered():
    s = _scoped("chat:write,files:write,im:write")
    assert s.can_send_files() and s.can_send_files() and len(s.calls) == 1
    assert not _scoped("chat:write,im:write").can_send_files() and not SlackService().can_send_files()


def test_button_appears_after_scope_is_granted_without_redeploy():
    s = _scoped("chat:write")
    assert not s.can_send_files()
    s.client.auth_test = lambda: SimpleNamespace(headers={"x-oauth-scopes": "chat:write,files:write"})
    s._file_scope = (0, False)  # 10분이 지난 것과 같다
    assert s.can_send_files()


def test_card_still_goes_out_when_scope_check_fails():
    s = _scoped("")
    def boom():
        raise ConnectionError
    s.client.auth_test = boom
    assert s.can_send_files() is False


# ── 메일에서 첨부 찾기 ──────────────────────────────
def _part(name, mime="application/pdf", headers=(), **body):
    return {"filename": name, "mimeType": mime, "headers": [{"name": k, "value": v} for k, v in headers],
            "body": body or {"attachmentId": "A-" + name, "size": 1}}


MESSAGE = {"id": "g1", "payload": {"mimeType": "multipart/mixed", "headers": [
    {"name": "Subject", "value": "견적"}, {"name": "From", "value": "Kim <kim@x.com>"}, {"name": "Message-ID", "value": "<m1@x>"}], "parts": [
    {"mimeType": "multipart/related", "filename": "", "parts": [
        {"mimeType": "text/plain", "filename": "", "body": {"data": b64("본문".encode())}},
        _part("logo.png", "image/png", [("Content-ID", "<logo>"), ("Content-Disposition", "inline; filename=logo.png")])]},
    _part(unicodedata.normalize("NFD", "견적서.xlsx")),
    _part("사진.jpg", "image/jpeg", [("Content-ID", "<p>"), ("Content-Disposition", "attachment; filename=x")]),
    _part("memo.txt", "text/plain", data=b64(b"hello"), size=5)]}}


def test_attachments_are_listed_without_embedded_images():
    event = GmailService._parse_gmail_message(GmailService.__new__(GmailService), MESSAGE, "team@example.com")
    assert event.attachments == ["견적서.xlsx", "사진.jpg", "memo.txt"] and event.raw_data["body_text"] == "본문"


def test_mail_without_attachments_has_empty_list():
    plain = {"id": "g", "payload": {"headers": [{"name": "From", "value": "a@b.c"}], "mimeType": "text/plain", "body": {"data": b64(b"hi")}}}
    assert GmailService._parse_gmail_message(GmailService.__new__(GmailService), plain, "o@x").attachments == []


def test_file_content_is_read_whole():
    g = GmailService.__new__(GmailService)
    content = bytes(range(256)) * 5
    got = {}
    call = lambda result: SimpleNamespace(execute=lambda: result)
    files = SimpleNamespace(get=lambda **k: got.update(k) or call({"data": b64(content)}))
    messages = SimpleNamespace(list=lambda **k: call({"messages": [{"id": "g1"}]}), get=lambda **k: call(MESSAGE), attachments=lambda: files)
    g._get_gmail_client_for_user = lambda who: SimpleNamespace(users=lambda: SimpleNamespace(messages=lambda: messages))
    listed = g.list_attachments("<m1@x>", "team@example.com")
    assert g.read_attachment(listed[0], "team@example.com") == content and got["messageId"] == "g1"
    assert g.read_attachment(listed[2], "team@example.com") == b"hello"


# ── [첨부 받기] ─────────────────────────────────────
class _Client:
    def __init__(self, error=None):
        self.error, self.done, self.said = error, [], []

    def files_getUploadURLExternal(self, filename, length):
        if self.error:
            raise SlackApiError("x", {"error": self.error})
        return {"upload_url": f"https://files/{filename}", "file_id": f"F-{filename}"}

    def files_completeUploadExternal(self, **k):
        self.done.append(k)

    def chat_postMessage(self, **k):
        self.said.append(k["text"])


@pytest.fixture
def sender(monkeypatch):
    def make(files, error=None, broken=()):
        def read(f, owner):
            if f["name"] in broken:
                raise OSError
            return b"data"
        client = _Client(error)
        gmail = SimpleNamespace(list_attachments=lambda mid, owner: files, read_attachment=read)
        s = AttachmentService(SimpleNamespace(client=client), lambda: gmail)
        s.posts = []
        monkeypatch.setattr(att.requests, "post", lambda url, data, timeout: s.posts.append(url) or SimpleNamespace(raise_for_status=lambda: None))
        return s, client
    return make


F = lambda name, size=10: {"name": name, "size": size}


def test_files_arrive_as_one_reply_under_the_card(sender):
    s, c = sender([F("견적서.xlsx"), F("목록.pdf")])
    assert s.send("<m@x>", "o@x", "D1", "1.2")
    assert len(c.done) == 1 and c.done[0]["channel_id"] == "D1" and c.done[0]["thread_ts"] == "1.2"
    assert [f["title"] for f in c.done[0]["files"]] == ["견적서.xlsx", "목록.pdf"] and c.said == []


def test_one_bad_file_does_not_stop_the_rest(sender):
    s, c = sender([F("a.pdf"), F("b.pdf"), F("큰파일.zip", att.MAX_FILE_BYTES + 1)], broken={"a.pdf"})
    assert s.send("<m@x>", "o@x", "D1", "1.2")
    assert [f["title"] for f in c.done[0]["files"]] == ["b.pdf"] and "a.pdf" in c.said[0] and "큰파일.zip" in c.said[0]


def test_reasons_are_told_when_nothing_can_be_sent(sender):
    s, c = sender([F("a.pdf")], error="missing_scope")
    assert not s.send("<m@x>", "o@x", "D1", "1.2") and "권한" in c.said[0] and not c.done
    s, c = sender([])
    assert not s.send("<m@x>", "o@x", "D1", "1.2") and "찾지 못했습니다" in c.said[0]


def test_double_click_sends_once(sender):
    s, c = sender([F("a.pdf")])
    started, go = threading.Event(), threading.Event()
    original = s._send
    s._send = lambda *a: (started.set(), go.wait(5), original(*a))[-1]
    first = threading.Thread(target=s.send, args=("<m@x>", "o@x", "D1", "1.2"))
    first.start(); started.wait(5)
    s.send("<m@x>", "o@x", "D1", "1.2")
    go.set(); first.join(5)
    assert len(c.done) == 1
    s.send("<m@x>", "o@x", "D1", "1.2")
    assert len(c.done) == 2, "다 끝난 뒤 다시 누르면 다시 보낸다"


# ── 버튼 → 내부 호출 ────────────────────────────────
def _press(main, monkeypatch, secret="s"):
    monkeypatch.setattr(Config, "SLACK_SIGNING_SECRET", secret)
    payload = {"type": "block_actions", "user": {"id": "U1"}, "channel": {"id": "D1"}, "message": {"ts": "1.2", "blocks": []},
               "actions": [{"action_id": "get_attachments", "value": json.dumps({"message_id": "<m@x>", "owner": "o@x"})}]}
    from urllib.parse import urlencode
    body, ts = urlencode({"payload": json.dumps(payload)}), str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return main.app.test_client().post("/slack/interactive", data=body, content_type="application/x-www-form-urlencoded",
                                       headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})


JOB = {"message_id": "<m@x>", "owner": "o@x", "channel": "D1", "thread_ts": "1.2"}


def test_button_sends_files_to_the_card_that_was_pressed(monkeypatch):
    from app import main
    jobs = []
    monkeypatch.setattr(main.attachment_service, "send", lambda **k: jobs.append(k))
    assert _press(main, monkeypatch).status_code == 200 and jobs == [JOB]


def test_on_cloud_run_the_work_moves_to_its_own_request(monkeypatch):
    from app import main
    calls, direct = [], []
    monkeypatch.setenv("K_SERVICE", "x")
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "key")
    monkeypatch.setattr(main.attachment_service, "send", lambda **k: direct.append(k))
    status = [200]
    monkeypatch.setattr(main.requests, "post", lambda url, **k: calls.append((url, k["json"], k["headers"])) or SimpleNamespace(status_code=status[0]))
    _press(main, monkeypatch)
    assert calls == [("https://localhost/send-attachments", JOB, {"X-Internal-Key": "key"})] and not direct
    status[0] = 500
    _press(main, monkeypatch)
    assert direct == [JOB], "넘기지 못하면 직접 보낸다"


def test_timeout_does_not_send_the_same_files_again(monkeypatch):
    from app import main
    direct = []
    monkeypatch.setenv("K_SERVICE", "x")
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "key")
    monkeypatch.setattr(main.attachment_service, "send", lambda **k: direct.append(k))
    def slow(*a, **k):
        raise main.requests.exceptions.ReadTimeout
    monkeypatch.setattr(main.requests, "post", slow)
    _press(main, monkeypatch)
    assert not direct


def test_internal_endpoint_needs_the_key_and_all_fields(monkeypatch):
    from app import main
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "key")
    monkeypatch.setattr(main.attachment_service, "send", lambda **k: True)
    client, ok = main.app.test_client(), {"X-Internal-Key": "key"}
    assert client.post("/send-attachments", json=JOB).status_code == 401
    assert client.post("/send-attachments", json={**JOB, "owner": ""}, headers=ok).status_code == 400
    assert client.post("/send-attachments", json=JOB, headers=ok).get_json() == {"success": True, "data": {"sent": True}}


# ── 저장했다가 다시 보내도 같은 카드 ──────────────────────
def test_todo_and_files_survive_in_the_record(world, monkeypatch):  # noqa: F811
    world.main.classifier.llm_service.summarize_email = lambda e: (f"{SUMMARY}\n할 일: 견적서 회신\n기한: 없음", None)
    cards = []
    original = world.slack.deliver
    world.slack.deliver = lambda targets, event, analysis: cards.append((analysis.todo, event.attachments)) or original(targets, event, analysis)
    event = _event("견적 요청").model_copy(update={"attachments": ["a.pdf"]})
    world.slack.fail = {"U1", "U2"}
    world.main.process_single_event(event)
    world.slack.fail = set()
    world.main.process_single_event(event)  # 다음 배치: 저장된 결과로 다시 보냄
    assert cards and set(map(str, cards)) == {str(("견적서 회신", ["a.pdf"]))}
    cards.clear()
    monkeypatch.setattr(world.main, "_check_internal_auth", lambda: None)
    world.main.app.test_client().post("/trigger-notification", json={"email_id": event.message_id, "target_ids": ["U9"], "learn": False})
    assert cards == [("견적서 회신", ["a.pdf"])]
