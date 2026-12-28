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


@pytest.mark.parametrize("due,source,shown", [
    ("12월 18일", "결제에 실패했습니다. The next attempt will be on December 18.", "회신"),      # 다시 시도하는 날
    ("12월 11일", "민원 내용 확인하기 2026.12.11 위 버튼을 클릭하시면", "회신"),                    # 보낸 날
    ("5월 1일", "January 안내입니다. 5개 상품을 1일까지", "회신 — 1일까지"),                       # 메일에 없는 달은 뺀다
    ("5월 1일", "January 안내입니다. 상품 5개, 마감 후 1개", "회신"),                              # 숫자는 있지만 그런 날짜가 없음
    ("12월 9일", "신청은 1월 9일까지입니다. 12개", "회신"),                                      # 달이 다름
    ("1월 16일", "「1/16 1:59まで」と変更してください", "회신"),                                  # 고쳐 달라는 문구 속 날짜
    ("12월 9일", "Kindly provide it by 9th December", "회신 — 12월 9일까지"),
    ("12월 30일", "payment by the due date 12/30/2026", "회신 — 12월 30일까지"),
    ("2024년 12월 28일", "입금예정일 : (선입금, 12/28이내)", "회신 — 12월 28일까지"),                # AI가 붙인 연도는 뺀다
    ("12월 24일", "목요일 까지 (24일) 발행 부탁드립니다. 12월분", "회신 — 24일까지"),
    ("2027년 1월 31일", "2027年1月31日までに", "회신 — 2027년 1월 31일까지"),
    ("12월 30일", "Please reply by 30-Dec-2026", "회신 — 12월 30일까지"),
    ("12월 30일 18시", "18개 항목을 12월 30일까지 확인 부탁드립니다", "회신 — 12월 30일까지"),        # 메일에 없는 시각은 뺀다
    ("12월 8일 23시 59분", "입금마감일 2026년 12월 08일 23시 59분", "회신 — 12월 8일 23시 59분까지"),
    ("2026/12/15 23:59:59", "입금기한 2026/12/15 23:59:59", "회신 — 2026/12/15 23:59:59까지"),
    ("12월 1일", "행사는 12월 1일부터 12월 5일까지입니다", "회신"),                               # 시작하는 날
    ("12월 5일", "행사는 12월 1일부터 12월 5일까지입니다", "회신 — 12월 5일까지"),
])
def test_only_real_deadlines_become_due(due, source, shown):
    """실제 메일 채점에서 나온 잘못: 마감이 아닌 날짜를 기한으로 붙였다."""
    assert split_todo(f"할 일: 회신\n기한: {due}", source)[1] == shown


def test_due_written_inside_todo_is_moved_to_the_end():
    assert split_todo("할 일: 12월 9일까지 인보이스 제출\n기한: 12월 9일까지", "12월 9일까지")[1] == "인보이스 제출 — 12월 9일까지"


def test_auto_debited_bills_never_say_pay():
    """자동이체되는 요금을 직접 내면 두 번 낸다."""
    pay = "할 일: 청구서 확인 후 기한 내 결제\n기한: 없음"
    assert split_todo(pay, "출금예정일 2026-12-15, CMS 자동납부")[1] is None
    assert split_todo(pay, "12월 30일까지 결제 부탁드립니다")[1] == "청구서 확인 후 기한 내 결제"
    assert split_todo("할 일: 결제 수단 변경\n기한: 없음", "자동 결제에 실패했습니다")[1] == "결제 수단 변경"
    assert split_todo(pay, "자동이체가 실패했습니다. 미납 요금을 결제해 주세요")[1] == "청구서 확인 후 기한 내 결제"
    assert split_todo(pay, "출금일에 자동이체됩니다. 자동이체 실패 시 연체료가 붙습니다. 전월미납요금 0")[1] is None


def test_counts_made_by_ai_are_removed_but_the_task_stays():
    mail = "발송실패로 결제취소 처리 필요합니다"
    assert split_todo("할 일: 안내된 21개 주문의 결제 취소 처리\n기한: 없음", mail)[1] == "안내된 주문의 결제 취소 처리"
    assert split_todo("할 일: 주문번호 21개에 대해 결제 취소\n기한: 없음", mail)[1] == "주문번호에 대해 결제 취소"
    assert split_todo("할 일: 3가지 항목 수정\n기한: 없음", "아래 3가지를 고쳐 주세요")[1] == "3가지 항목 수정"


def test_huge_number_in_the_subject_does_not_stop_the_mail():
    """4,300자리가 넘는 숫자는 int()가 오류를 내 그 메일이 5분마다 실패한다."""
    assert split_todo("할 일: 회신\n기한: 없음", "9" * 5000)[1] == "회신"
    assert split_todo("할 일: 90원 결제\n기한: 없음", "주문번호 12345678901234567890")[1] is None, "긴 번호의 일부를 금액으로 보지 않는다"


def test_due_line_inside_the_summary_stays():
    text = "• 행사 안내\n• 기한: 12월 30일\n• 셋째 줄\n\n할 일: 없음 (단순 안내)\n기한: 없음"
    assert split_todo(text, "12월 30일") == ("• 행사 안내\n• 기한: 12월 30일\n• 셋째 줄", None)
    assert split_todo("할 일: 해당사항 없음\n기한: 없음", "")[1] is None


def test_condition_in_the_middle_is_kept():
    assert split_todo("할 일: 해외 접속 필요 시 신청서 제출\n기한: 없음", "본문")[1] == "해외 접속 필요 시 신청서 제출"


@pytest.mark.parametrize("todo", ["필요시 문의", "내용 확인 후 필요 시 승인", "인증번호 입력", "화면에 코드 482913 입력", "인증메일의 링크를 클릭하여 승인", '"아니요" 버튼을 눌러 신고'])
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
    names = lambda blocks: [b["text"]["text"] for b in blocks[-1]["elements"]]
    assert names(_blocks(files=["a.pdf"], files_allowed=False)) == names(_blocks()) == ["Gmail 열기", "읽음 처리", "알림 끄기"]
    blocks = _blocks(files=["a.pdf"])
    assert names(blocks) == ["Gmail 열기", "첨부 받기", "읽음 처리", "알림 끄기"], "보는 버튼 둘을 앞에, 끄기는 맨 끝에"
    assert not any("accessory" in b for b in blocks), "줄 옆에 버튼을 두면 칸이 좁아져 파일 이름이 두 줄이 된다"
    button = blocks[-1]["elements"][1]
    assert button["action_id"] == "get_attachments" and json.loads(button["value"]) == {"message_id": "<m1@x>", "owner": "team@example.com"}


def test_mail_text_cannot_become_links_or_mentions():
    assert "<" not in attachment_line(["<https://evil.com|견적서>.pdf"]) and "<" not in todo_line("<!channel> 확인")


def test_risky_todo_tells_to_check_the_sender():
    assert todo_line("변경된 계좌로 송금 — 1월 5일까지") == "*할 일*: 변경된 계좌로 송금 — *1월 5일까지* (보낸 주소 먼저 확인)"
    assert "먼저 확인" not in todo_line("견적서 회신")


@pytest.mark.parametrize("todo", ["판매자센터 로그인 후 본인 확인", "카드 정보 재등록", "보안 프로그램 설치", "상품권 구매 후 번호 회신", "naver-pay.top 접속", "회신 — Login.shop까지"])
def test_requests_typical_of_scams_get_a_caution(todo):
    assert todo_line(todo).endswith("(보낸 주소 먼저 확인)")
    assert "확인)" not in todo_line("주문 수량을 정해 회신 — 12월 30일까지")


def test_addresses_in_new_lines_do_not_become_links():
    new = [b for b in _blocks(todo="naver-pay.top 접속", files=["a.com"]) if "할 일" in str(b) or "첨부파일" in str(b)]
    assert len(new) == 2 and all(b["text"]["verbatim"] for b in new)


def test_name_that_used_to_wrap_is_now_shown_in_full():
    name = "가나다_가나다라마_가나다라마_가나다_가나다_가나다_가나-2 (1).pdf"  # 옆 버튼에 밀려 두 줄이 되던 길이 (2026-12-28 사용자 지적)
    assert attachment_line([name]) == f"*첨부파일*: 1개 — {name}"


def test_attachment_line_limits():
    line = attachment_line(["가" * 200 + ".xlsx", "b.pdf", "c.pdf", "d.pdf", "e.pdf"])
    assert line.startswith("*첨부파일*: 5개 — 가") and line.endswith("….xlsx 외 4개") and len(line) < 65
    assert attachment_line(["견적서.xlsx", "목록.pdf"]) == "*첨부파일*: 2개 — 견적서.xlsx, 목록.pdf"
    assert attachment_line(["견적서.xlsx", "가" * 40 + ".pdf", "c.pdf"]) == "*첨부파일*: 3개 — 견적서.xlsx 외 2개"
    assert len(attachment_line(["<" * 200] * 20)) < 3000  # Slack 한 칸 한도


@pytest.mark.parametrize("name", [
    "가" * 80, "W" * 80 + ".docx", "invoice_statement_for_the_month_of_december_2026_final_version_signed.pdf", "20261228" * 9 + ".xlsx", "<&>" * 40 + ".zip"])
@pytest.mark.parametrize("others", [0, 1, 25])
def test_attachment_names_stay_on_one_line(name, others):
    from app.services.slack_service import ATTACHMENT_NAMES_WIDTH, _width
    names = attachment_line([name] + ["첨부.pdf"] * others).partition(" — ")[2]
    shown = names.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    assert _width(shown) <= ATTACHMENT_NAMES_WIDTH and "…" in shown
    assert name.rpartition(".")[1] == "" or f".{name.rpartition('.')[2]}" in shown, "종류를 알 수 있게 확장자는 남긴다"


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
    assert g.list_attachments("<a@b> OR from:boss", "team@example.com") == [], "검색 조건을 끼워 넣지 못한다"
    messages.list = None  # Message-ID가 없는 메일은 Gmail 내부 번호로 바로 연다
    assert [f["gmail_id"] for f in g.list_attachments("19f0abc", "team@example.com")][:1] == ["19f0abc"]


# ── [첨부 받기] ─────────────────────────────────────
class _Client:
    def __init__(self, error=None):
        self.error, self.done, self.said, self.shown = error, [], [], {}

    def files_getUploadURLExternal(self, filename, length):
        if self.error:
            raise SlackApiError("x", {"error": self.error})
        return {"upload_url": f"https://files/{filename}", "file_id": f"F-{filename}"}

    def files_completeUploadExternal(self, **k):
        self.done.append(k)

    def chat_postMessage(self, **k):
        self.said.append(k["text"])
        ts = f"9.{len(self.said)}"
        self.shown[ts] = k["text"]
        return {"ts": ts}

    def chat_delete(self, channel, ts):
        del self.shown[ts]


@pytest.fixture
def sender(monkeypatch):
    def make(files, error=None, broken=()):
        def read(f, owner):
            if f["name"] in broken:
                raise OSError
            return b"data"
        client = _Client(error)
        gmail = SimpleNamespace(list_attachments=lambda mid, owner: files, read_attachment=read)
        s = AttachmentService(SimpleNamespace(client=client), lambda: gmail, lambda user, *_: user != "U-전담당")
        s.posts = []
        monkeypatch.setattr(att.requests, "post", lambda url, data, timeout: s.posts.append(url) or SimpleNamespace(raise_for_status=lambda: None))
        return s, client
    return make


F = lambda name, size=10: {"name": name, "size": size}
JOB = {"message_id": "<m@x>", "owner": "o@x", "channel": "D1", "thread_ts": "1.2", "user_id": "U1"}


def test_files_arrive_as_one_reply_under_the_card(sender):
    s, c = sender([F("견적서.xlsx"), F("목록.pdf")])
    assert s.send(JOB)
    assert len(c.done) == 1 and c.done[0]["channel_id"] == "D1" and c.done[0]["thread_ts"] == "1.2"
    assert [f["title"] for f in c.done[0]["files"]] == ["견적서.xlsx", "목록.pdf"] and c.said == []


def test_one_bad_file_does_not_stop_the_rest(sender):
    s, c = sender([F("a.pdf"), F("b.pdf"), F("큰파일.zip", att.MAX_FILE_BYTES + 1)], broken={"a.pdf"})
    assert s.send(JOB)
    assert [f["title"] for f in c.done[0]["files"]] == ["b.pdf"] and "a.pdf" in c.said[0] and "큰파일.zip" in c.said[0]


def test_reasons_are_told_when_nothing_can_be_sent(sender):
    s, c = sender([F("a.pdf")], error="missing_scope")
    assert not s.send(JOB) and "권한" in c.said[0] and not c.done
    s, c = sender([])
    assert not s.send(JOB) and "찾지 못했습니다" in c.said[0]


def test_double_click_sends_once(sender):
    s, c = sender([F("a.pdf")])
    started, go = threading.Event(), threading.Event()
    original = s._collect
    s._collect = lambda *a: (started.set(), go.wait(5), original(*a))[-1]
    first = s.start(JOB); started.wait(5)
    assert s.start(JOB) is None and not s.send(JOB, "")
    go.set(); assert first.done.wait(5)
    assert len(c.done) == 1
    s.send(JOB)
    assert len(c.done) == 2, "다 끝난 뒤 다시 누르면 다시 보낸다"


def test_only_people_on_the_mailbox_get_files(sender):
    s, c = sender([F("a.pdf")])
    assert not s.send({**JOB, "user_id": "U-전담당"}) and "알림을 받는 분만" in c.said[0] and not c.done


def test_who_may_get_files(monkeypatch):
    from app import main
    from app.services import learning_store
    record = {}
    monkeypatch.setattr(main.router, "get_targets", lambda e: [SimpleNamespace(target_id=t) for t in {"team@x": ["U1", "C9"]}.get(e.owner, [])])
    monkeypatch.setattr(learning_store, "get_email_event", lambda mid: record)
    monkeypatch.setattr(main.Config, "ROUTING_SOURCE", "firestore")
    monitored = ["team@x"]
    monkeypatch.setattr(main.router, "routing_store", SimpleNamespace(get_all_monitored_emails=lambda: monitored))
    assert main._may_get_files("U1", "D1", "team@x", "m") and main._may_get_files("U7", "C9", "team@x", "m"), "담당자, 담당 채널"
    assert not main._may_get_files("U2", "D2", "team@x", "m") and not main._may_get_files("U1", "D1", "other@x", "m")
    record["manual_targets"] = ["U2"]
    assert main._may_get_files("U2", "D2", "team@x", "m"), "관리자가 직접 보내 준 메일은 받은 사람이 꺼낼 수 있다"
    assert not main._may_get_files("U3", "D3", "team@x", "m"), "다른 사람에게 보내 준 것으로 전 담당자가 꺼낼 수는 없다"
    monitored.clear()  # 담당자 목록을 아예 못 읽었을 때는 '담당이 아님'이 아니라 '잠시 뒤 다시'
    with pytest.raises(RuntimeError):
        main._may_get_files("U1", "D1", "other@x", "m")


def _until(ok):
    for _ in range(500):
        if ok(): return True
        time.sleep(0.01)


def _slow(s):
    """파일을 꺼내는 도중에 멈춰 세운다."""
    started, go, original = threading.Event(), threading.Event(), s._collect
    s._collect = lambda *a: (started.set(), go.wait(5), original(*a))[-1]
    return started, go


def test_wait_notice_shows_at_once_and_disappears(sender):
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    task = s.start(JOB); started.wait(5)
    for _ in range(100):
        if c.shown: break
        time.sleep(0.01)
    assert "가져오는 중" in list(c.shown.values())[0] and not c.done, "파일을 꺼내기 전에 안내부터 보인다"
    go.set(); assert task.done.wait(5)
    assert len(c.done) == 1 and not c.shown


def test_reason_stays_but_wait_notice_goes(sender):
    s, c = sender([])
    task = s.start(JOB); assert task.done.wait(5)
    assert len(c.shown) == 1 and "찾지 못했습니다" in list(c.shown.values())[0]


def test_hold_waits_only_for_work_on_this_server(sender):
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    task = s.start(JOB); started.wait(5)
    t = time.time()
    assert not s.hold("다른 서버의 일") and time.time() - t < 1 and not task.held.is_set()
    ended = []
    waiter = threading.Thread(target=lambda: ended.append(s.hold(task.id))); waiter.start()
    assert task.held.wait(5) and not ended, "끝날 때까지 요청을 붙잡고 있는다"
    t = time.time()
    assert s.hold(task.id) and time.time() - t < 1, "이미 붙잡고 있으면 자리를 하나 더 차지하지 않는다"
    go.set(); waiter.join(5)
    assert ended == [True] and len(c.done) == 1


@pytest.mark.parametrize("lands_here", [False, True])
def test_handed_over_work_is_sent_exactly_once(sender, lands_here):
    """넘긴 일이 다른 서버로 가든, 결국 같은 서버로 돌아오든 한 번만 올린다. 그만둔 쪽은 이유도 말하지 않는다."""
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    task = s.start(JOB); started.wait(5)
    assert _until(lambda: task.notice) and s.give_up(task) == task.notice and s.give_up(task) is None
    other = s if lands_here else sender([F("a.pdf")])[0]
    other.slack = s.slack
    go.set()
    assert other.send(JOB, task.notice) and task.done.wait(5)
    assert len(c.done) == 1 and not s._busy


def test_finished_old_work_does_not_drop_the_handed_over_one(sender):
    """그만둔 일이 끝나면서 같은 카드의 새 일을 지우면, 파일도 안내도 없이 끝난다."""
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    old = s.start(JOB); started.wait(5)
    s.give_up(old); started.clear()
    slow = s._collect  # 새 일은 따로 멈춰 세운다
    go2 = threading.Event()
    s._collect = lambda task, job: (started.set(), go2.wait(5), slow(task, job))[-1]
    sent = []
    new = threading.Thread(target=lambda: sent.append(s.send(JOB))); new.start(); started.wait(5)
    go.set(); assert old.done.wait(5) and len(s._busy) == 1
    go2.set(); new.join(5)
    assert sent == [True] and len(c.done) == 1


def test_late_wait_notice_removes_itself_after_hand_over(sender):
    s, c = sender([F("a.pdf")])
    posting, post, original = threading.Event(), threading.Event(), c.chat_postMessage
    c.chat_postMessage = lambda **k: (posting.set(), post.wait(5), original(**k))[-1]
    started, go = _slow(s)
    task = s.start(JOB); posting.wait(5); started.wait(5)
    assert s.give_up(task) == "", "아직 번호가 없다"
    go.set(); post.set()
    assert _until(lambda: c.said and not c.shown) and not c.done


def test_late_wait_notice_removes_itself_after_a_normal_finish(sender, monkeypatch):
    monkeypatch.setattr(att, "NOTICE_SECONDS", 0.05)
    s, c = sender([F("a.pdf")])
    post, original = threading.Event(), c.chat_postMessage
    c.chat_postMessage = lambda **k: (post.wait(5), original(**k))[-1]
    task = s.start(JOB)
    assert task.done.wait(5) and len(c.done) == 1 and not c.said
    post.set()
    assert _until(lambda: c.said and not c.shown)


def test_pressing_again_while_another_server_is_on_it_does_nothing(sender, monkeypatch):
    """넘긴 서버가 카드를 잊으면, 기다리다 한 번 더 눌렀을 때 두 서버가 각각 올린다."""
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    task = s.start(JOB); started.wait(5)
    s.give_up(task); go.set(); assert task.done.wait(5)
    assert s.start(JOB) is None and s.start({**JOB, "thread_ts": "다른 카드"})
    assert s.send(JOB), "넘긴 일이 이 서버로 돌아오면 한다"
    s.handed_over(JOB)
    again = s.start(JOB)
    assert again and again.done.wait(5), "다 끝난 뒤에는 다시 받을 수 있다"
    s._handed[("D1", "1.2")] = time.monotonic() - att.HANDED_SECONDS - 1
    assert s.start(JOB), "끝났다는 답을 못 받아도 영영 막히지는 않는다"


def test_wait_notice_is_removed_even_if_the_other_server_is_already_on_it(sender):
    s, c = sender([F("a.pdf")])
    started, go = _slow(s)
    task = s.start(JOB); started.wait(5); _until(lambda: c.shown)
    extra = s.say("D1", "1.2", "가져오는 중")
    assert not s.send(JOB, extra) and extra not in c.shown
    go.set(); assert task.done.wait(5) and len(c.done) == 1


def test_failure_at_the_last_step_is_told(sender):
    s, c = sender([F("a.pdf")])
    def fail(**k): raise SlackApiError("x", {"error": "channel_not_found"})
    c.files_completeUploadExternal = fail
    assert not s.send(JOB) and "올리지 못했습니다" in c.said[0] and not s._busy


def test_cannot_give_up_once_files_are_going_up(sender):
    s, c = sender([F("a.pdf")])
    going, go, original = threading.Event(), threading.Event(), c.files_completeUploadExternal
    c.files_completeUploadExternal = lambda **k: (going.set(), go.wait(5), original(**k))
    task = s.start(JOB); going.wait(5)
    assert s.give_up(task) is None, "올리는 중에 넘기면 두 번 간다"
    go.set(); assert task.done.wait(5) and len(c.done) == 1


def test_unreadable_attachment_list_does_not_lose_the_mail(monkeypatch):
    """첨부 이름을 못 읽는다고 메일 알림까지 빠지면 안 된다."""
    from app.services.gmail_service import GmailService
    assert GmailService._attachment_names({"parts": [{"filename": "a.pdf", "headers": None, "body": {"attachmentId": "A", "size": 1}, "mimeType": None}]}) in ([], ["a.pdf"])
    monkeypatch.setattr(GmailService, "_attachment_parts", staticmethod(lambda p: 1 / 0))
    assert GmailService._attachment_names({}) == []


@pytest.mark.parametrize("todo, due, source, want", [
    ("참석 여부 회신", "오전 9시 30분", "오늘 오전 9시 30분까지 회신해 주세요. 정산서는 30일까지 보내 드립니다.", "참석 여부 회신 — 오전 9시 30분까지"),
    ("회신", "12월 18일", "카드가 만료되었습니다. 12월 18일에 결제를 다시 시도합니다.", "회신"),
    ("회신", "December 18", "your card has expired. We'll retry on December 18.", "회신"),
    ("회신", "12월 11일", "2026-12-11 문의가 접수되었습니다. 마감 전 회신 부탁드립니다", "회신"),
    ("회신", "12월 30일", "제출 마감: 2026. 12. 30. 까지입니다", "회신 — 12월 30일까지"),
    ("12월 22일경까지 1월 15일까지 분량의 라인업 제시", "12월 22일경", "～1/15迄の分につきましては、～12/22頃までにご提示頂ければ", "12월 22일경까지 1월 15일까지 분량의 라인업 제시"),
    ("없음 - 단순 안내 메일", "없음", "안내", None),
    ("별도 조치 불필요", "없음", "안내", None),
    ("N/A", "없음", "안내", None),
    ("없는 재고 확인 후 회신", "없음", "재고 확인", "없는 재고 확인 후 회신"),
    ("기한 내 납부", "없음", "잔액이 부족하여 자동이체가 미처리되었습니다. 납부해 주세요", "기한 내 납부"),
])
def test_last_review_cases(todo, due, source, want):
    assert split_todo(f"할 일: {todo}\n기한: {due}", source)[1] == want


def test_too_many_requests_are_asked_to_come_back(sender):
    """기다리는 요청이 서버 자리를 다 차지하면 다른 버튼까지 멈춘다."""
    s, c = sender([F("a.pdf")])
    s._busy = {("D", str(i)): att._Task(("D", str(i))) for i in range(att.MAX_WAITING)}
    assert not s.send(JOB) and "몰려" in c.said[0] and not c.done
    s._busy.popitem()
    assert s.send(JOB)


# ── 버튼 → 내부 호출 ────────────────────────────────
def _press(main, monkeypatch, secret="s", action=None, blocks=()):
    monkeypatch.setattr(Config, "SLACK_SIGNING_SECRET", secret)
    action = action or {"action_id": "get_attachments", "value": json.dumps({"message_id": "<m@x>", "owner": "o@x"})}
    payload = {"type": "block_actions", "user": {"id": "U1"}, "channel": {"id": "D1"}, "message": {"ts": "1.2", "blocks": list(blocks)},
               "response_url": "https://slack.example/r", "actions": [action]}
    from urllib.parse import urlencode
    body, ts = urlencode({"payload": json.dumps(payload)}), str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    return main.app.test_client().post("/slack/interactive", data=body, content_type="application/x-www-form-urlencoded",
                                       headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig})


@pytest.mark.parametrize("old_card", [False, True])
def test_turning_alerts_off_and_on_keeps_the_card_and_other_buttons(monkeypatch, old_card):
    """[알림 끄기] → [다시 알림 받기] → [알림 끄기]. 이름을 바꾸기 전에 받은 카드의 버튼과 안내 줄도 그대로 이어진다."""
    from app import main
    from app.services import learning_store as ls
    done, sent = [], []
    monkeypatch.setattr(ls, "save_user_silent_preference", lambda **k: done.append("끔") or True)
    monkeypatch.setattr(ls, "delete_user_silent_preference", lambda **k: done.append("켬") or True)
    monkeypatch.setattr(main, "_send_slack_response", lambda url, data: sent.append(data))

    class Now:  # 스레드를 바로 실행
        def __init__(self, target, args): self.run = lambda: target(*args)
        def start(self): self.run()
    monkeypatch.setattr(main.threading, "Thread", Now)

    names = lambda bs: [b["text"]["text"] for b in bs[-1]["elements"]]
    status = lambda bs: [b["elements"][0]["text"].split("*")[1] for b in bs if b["type"] == "context"]
    blocks = _blocks("회신", ["a.pdf"])
    kinds = [b["type"] for b in blocks]
    if old_card:
        blocks[-1]["elements"][-1]["text"]["text"] = "이런 알림 차단"
        blocks.insert(-1, {"type": "context", "elements": [{"type": "mrkdwn", "text": "✅ *알림 차단 해제됨* — `견적` 종류의 메일 알림을 다시 받습니다."}]})
    for want_name, want_status in (("다시 알림 받기", "알림 꺼짐"), ("알림 끄기", "알림 다시 켜짐"), ("다시 알림 받기", "알림 꺼짐")):
        assert _press(main, monkeypatch, action=blocks[-1]["elements"][-1], blocks=blocks).status_code == 200
        blocks = sent[-1]["blocks"]
        assert names(blocks) == ["Gmail 열기", "첨부 받기", "읽음 처리", want_name] and status(blocks) == [want_status]
        assert [b["type"] for b in blocks if b["type"] != "context"] == kinds
    assert done == ["끔", "켬", "끔"]


def test_button_starts_the_work_for_the_card_that_was_pressed(monkeypatch):
    from app import main
    jobs = []
    monkeypatch.setattr(main.attachment_service, "start", lambda job: jobs.append(job))
    assert _press(main, monkeypatch).status_code == 200 and jobs == [JOB]


@pytest.fixture
def cloud(monkeypatch, sender):
    """Cloud Run 흉내 — 스스로에게 보낸 요청이 몇 번째부터 이 서버에 닿는지 정한다."""
    from app import main
    monkeypatch.setattr(main, "HOLD_WAIT", 0.1)  # 시험은 5배 빠르게

    def make(lands_from, slow=0.3, status=200, finish=0.0):
        s, c = sender([F("a.pdf")])
        complete = c.files_completeUploadExternal
        c.files_completeUploadExternal = lambda **k: (time.sleep(finish), complete(**k))[-1]
        read = s.get_gmail().read_attachment
        s.get_gmail().read_attachment = lambda f, o: (time.sleep(slow), read(f, o))[-1]
        calls = []

        def call(body, host):
            calls.append(body)
            if "hold" in body:
                if len(calls) >= lands_from:
                    s.hold(body["hold"])
                return 200
            if status == 200:
                other, _ = sender([F("a.pdf")])  # 새로 켜진 다른 서버
                other.slack = s.slack
                other.send({k: v for k, v in body.items() if k != "notice"}, body["notice"])
            return status
        monkeypatch.setenv("K_SERVICE", "x")
        monkeypatch.setattr(main, "attachment_service", s)
        monkeypatch.setattr(main, "_call_ourselves", call)
        t = time.time()
        assert _press(main, monkeypatch).status_code == 200
        return s, c, calls, time.time() - t
    return make


def test_answer_is_quick_when_the_request_comes_back_here(cloud):
    s, c, calls, took = cloud(lands_from=1)
    assert took < 0.09 and [list(b) for b in calls] == [["hold"]]
    assert _until(lambda: c.done and not c.shown and not s._busy) and len(c.done) == 1


def test_try_again_when_a_request_went_to_a_new_server(cloud):
    """2026-12-28: 요청이 새로 켜지는 서버로 가서 23초가 걸렸다."""
    s, c, calls, took = cloud(lands_from=3, slow=0.6)
    assert 0.19 < took < 0.35 and len(calls) == 3 and all("hold" in b for b in calls)
    assert _until(lambda: c.done and not c.shown) and len(c.done) == 1


@pytest.mark.parametrize("slow", [0.28, 0.29, 0.295, 0.3, 0.305, 0.31, 0.32, 0.8])
def test_hand_over_when_nothing_comes_back(cloud, slow):
    s, c, calls, took = cloud(lands_from=99, slow=slow)
    from app import main
    assert took < 0.6 and main.HOLD_TRIES == 3, "진짜 간격(0.5초)이면 2.5초 — 슬랙은 3초 안에 답해야 한다"
    assert _until(lambda: c.done and not c.shown and not s._busy)
    time.sleep(0.3)
    assert len(c.done) == 1, "여기서 그만둔 일과 넘긴 일이 둘 다 올리면 안 된다"


def test_never_hand_over_while_files_are_going_up(cloud):
    """막 올리는 중이면 넘기지 않고 이 서버를 계속 붙잡아 본다."""
    s, c, calls, took = cloud(lands_from=4, slow=0.2, finish=0.4)
    assert len(calls) == 4 and all("hold" in b for b in calls) and took < 0.45
    assert _until(lambda: c.done and not c.shown and not s._busy) and len(c.done) == 1


def test_on_a_local_computer_nothing_is_called(cloud, monkeypatch):
    from app import main
    s, c = cloud(lands_from=1)[:2]
    _until(lambda: c.done and not s._busy)
    monkeypatch.delenv("K_SERVICE")
    calls = []
    monkeypatch.setattr(main, "_call_ourselves", lambda *a: calls.append(a))
    assert _press(main, monkeypatch).status_code == 200 and _until(lambda: len(c.done) == 2) and not calls


def test_failed_hand_over_is_told(cloud):
    s, c, calls, _ = cloud(lands_from=99, slow=0.8, status=503)
    assert _until(lambda: any("다시 눌러" in t for t in c.shown.values())) and len(c.shown) == 1 and not c.done
    assert not s._handed, "다시 누르라고 했으니 누르면 시작해야 한다"


def test_timeout_does_not_send_the_same_files_again(monkeypatch):
    from app import main
    said = []
    monkeypatch.setattr(main.attachment_service, "say", lambda *a: said.append(a))
    monkeypatch.setattr(main.attachment_service, "start", lambda *a: said.append(a))
    def slow(*a, **k):
        raise main.requests.exceptions.ReadTimeout
    monkeypatch.setattr(main.requests, "post", slow)
    main._hand_over_attachments(JOB, "h", "")
    assert not said


def test_internal_key_goes_only_to_our_address(monkeypatch):
    from app import main
    calls = []
    monkeypatch.setattr(Config, "INTERNAL_OIDC_AUDIENCE", "https://our-service/")
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "key")
    monkeypatch.setattr(main.requests, "post", lambda url, **k: calls.append((url, k["json"], k["headers"])) or SimpleNamespace(status_code=200))
    assert main._call_ourselves(JOB, "evil.example") == 200
    assert calls == [("https://our-service/send-attachments", JOB, {"X-Internal-Key": "key"})]


def test_internal_endpoint_needs_the_key_and_all_fields(monkeypatch):
    from app import main
    got = []
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "key")
    monkeypatch.setattr(main.attachment_service, "send", lambda job, notice: got.append((job, notice)) or True)
    client, ok = main.app.test_client(), {"X-Internal-Key": "key"}
    assert client.post("/send-attachments", json=JOB).status_code == 401
    assert client.post("/send-attachments", json={"hold": "x"}).status_code == 401
    assert client.post("/send-attachments", json={**JOB, "owner": ""}, headers=ok).status_code == 400 and not got
    assert client.post("/send-attachments", json={**JOB, "notice": "9.1"}, headers=ok).get_json() == {"success": True, "data": {"sent": True}}
    assert got == [(JOB, "9.1")]
    assert client.post("/send-attachments", json={"hold": "없는 일"}, headers=ok).get_json() == {"success": True, "data": {"here": False}}


def test_server_opens_its_door_only_after_loading_and_makes_no_connection():
    """부품은 문을 열기 전에 다 읽되, Firestore 연결은 프로세스를 나눈 뒤에만 만든다(미리 만들면 멈출 수 있다)."""
    import subprocess, sys
    code = """
import sys, threading, runpy
from google.cloud import firestore
def no(*a, **k): raise AssertionError('미리 연결을 만들면 안 된다')
firestore.Client.__init__ = no
runpy.run_path('gunicorn.conf.py')['on_starting'](None)
assert threading.active_count() == 1
assert 'app.main' not in sys.modules
before = set(sys.modules)
firestore.Client.__init__ = lambda *a, **k: None
import app.main
heavy = ('anthropic', 'google.cloud', 'googleapiclient', 'slack_sdk', 'flask', 'httpx', 'pydantic', 'grpc', 'requests')
print(sorted(m for m in set(sys.modules) - before if m.startswith(heavy)))
"""
    r = subprocess.run([sys.executable, "-W", "ignore", "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip().splitlines()[-1] == "[]", r.stdout + r.stderr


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
    assert world.main._may_get_files("U9", "D9", "nobody@x", event.message_id) and not world.main._may_get_files("U8", "D8", "nobody@x", event.message_id)
