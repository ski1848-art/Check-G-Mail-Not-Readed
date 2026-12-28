"""
'꼭 와야 할 메일 살리기' (2026-12-25) 회귀 테스트

사례는 2026-11-25~12-25 운영 기록에서 실제로 무시된 제목을 바탕으로 했다(이름은 바꿈).
  1. 발신 전용 주소로 온 업무 메일      2. 한 명의 차단이 동료에게 번짐
  3. '접수'를 끄면 '반려'까지 막힘      4. 무조건 알림 키워드 미작동
  5. 인증번호 재요청 지연               6. '광고' 단어만 있어도 버림
  7. 한 통·한 명의 오류가 번짐          8. [알림 전송]의 '앞으로도'가 한 통만 보냄
"""
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest

import app.services.learning_store as ls
from app.core import business_mail as bm
from app.core.classifier import Classifier
from app.models import AnalysisResult, AnalysisSource, GmailEvent, ImportanceCategory, NotificationTarget
from app.services.gmail_service import GmailService
from app.services.llm_service import LLMService
from app.services.slack_service import SlackService

NOTIFY, SILENT = ImportanceCategory.NOTIFY, ImportanceCategory.SILENT
nfd = lambda s: unicodedata.normalize("NFD", s)

CONFIG = {
    "blacklist_domains": ["notion.so"], "whitelist_domains": [],
    "spam_keywords": ["광고", "뉴스레터", "무료 체험", "unsubscribe"],
    "urgent_keywords": ["긴급", "장애", "계약", "제안서", "투자", "견적서"],
    "noreply_patterns": ["noreply@", "no-reply@", "notifications@", "mailer-daemon@"],
    "score_threshold_notify": 0.7,
}


def _event(subject, sender="noreply@example.com", mid="<m1@x>"):
    return GmailEvent(timestamp=datetime(2026, 12, 25, 3), message_id=mid, subject=subject,  # 한국 시간 낮 12시
                      sender=sender, owner="team@example.com", event_type="UNREAD")


@pytest.fixture
def clf(monkeypatch):
    c = Classifier()
    monkeypatch.setattr(c, "_get_filter_config", lambda: dict(CONFIG))
    c.asked = []

    def analyze(event, muted_patterns=None, noreply_kind=None):
        c.asked.append(noreply_kind)
        return AnalysisResult(score=0.1, category=SILENT, reason="AI", source=AnalysisSource.LLM)

    monkeypatch.setattr(c.llm_service, "analyze_email", analyze)
    monkeypatch.setattr(c.llm_service, "summarize_email", lambda e: ("• 요약 첫째 줄입니다", {"input_tokens": 1}))
    return c


# ── 1. 발신 전용 주소 ─────────────────────────────────────
@pytest.mark.parametrize("subject", [
    "홍길동님 ‘[경기 가평] PARA2’ 견적서가 수정되었어요.",
    "[이너트립] 견적 요청이 접수됐어요.",
    "주식회사 무신사(으)로 부터 세금계산서가 발행 되었습니다.",
    "주식회사 무신사(으)로부터 (세금)계산서 승인요청 메일이 수신되었습니다",
    nfd("[기프티쇼 비즈] 쿠폰 발송 실패 안내"),        # 기프티쇼는 한글이 풀린 형태로 보낸다
    "[채용 지원] 홍길동 · 신입",
    "Action required: security vulnerabilities detected in your projects",
    "Production deployment failed for my-app",
    "Delivery Status Notification (Failure)",
    "결제가 실패했습니다", "결제에 실패했습니다", "[토스페이먼츠] 자동결제가 실패하였습니다", "정산금 지급 실패 안내",
    "Your subscription payment has failed", "We couldn’t process your payment", "Undelivered Mail Returned to Sender",
])
def test_noreply_business_mail_is_notified(clf, subject):
    r = clf.classify(_event(subject))
    assert r.category == NOTIFY and r.source == AnalysisSource.RULE and r.summary
    assert clf.asked == [], "종류가 분명하면 AI 판단을 부르지 않는다"


@pytest.mark.parametrize("subject", [
    "보안 알림", "피드에서 홍길동 님 외 여러 사람들을 확인해보세요", "あなたの経験職種に関連する求人があります",
    "What's New: Web Experiments", "[기프티쇼 비즈]개인정보 분리보관 확인서 전송 안내", "", None,
])
def test_noreply_noise_is_still_silent_without_ai(clf, subject):
    r = clf.classify(_event(subject))
    assert r.category == SILENT and r.reason == "no-reply sender"
    assert clf.asked == []


@pytest.mark.parametrize("subject,kind", [
    ("폰만보기이(가) 7일 후 완전 삭제됩니다.", "정지·삭제 예고"),
    ("[ご対応のお願い] お客様のアカウントは 7 日後に一時停止されます", "정지·삭제 예고"),
    ("[카카오디벨로퍼스] 개인정보 동의항목 권한 신청 반려", "반려·거절"),
    ("조치 필요: 홍길동 님의 추가 사용량 요청", "조치 요청"),
    ("Your Bright Data invoice for November 2026 (paid)", "청구·결제 내역"),
    ("배송 실패를 줄이는 5가지 방법", "실패 안내"), ("세금계산서 자동화 서비스 소개", "계산서"),
])
def test_noreply_ambiguous_mail_is_judged_by_ai_with_hint(clf, subject, kind):
    clf.classify(_event(subject))
    assert clf.asked == [kind]


def test_ordinary_sender_gets_no_hint(clf):
    clf.classify(_event("Your invoice", sender="kim@example.com"))
    assert clf.asked == [None]


def test_hint_reaches_ai_prompt(monkeypatch):
    svc, seen = LLMService(), []
    monkeypatch.setattr(svc, "_call_llm", lambda sp, up, **k: seen.append(up))
    svc.analyze_email(_event("조치 필요"), noreply_kind="조치 요청")
    svc.analyze_email(_event("조치 필요"))
    assert "'조치 요청' 종류" in seen[0] and "### 참고" not in seen[1]


def test_muted_patterns_keep_the_format_ai_was_tuned_on():
    p = LLMService()._build_user_prompt(_event("s"), {"U1": [_pref("U1", "a@x.com", "주간 보고")]}, include_body=False)
    assert p.endswith("\n\n### MUTED PATTERNS\n- User:U1 Sender:a@x.com Type:주간 보고\n")


def test_pet_words_are_not_rejection():
    assert bm.classify_noreply("KB증권 · 반려생활 · 플릭 앱이 추가됐어요") is None


# ── 4·5·6. 키워드와 인증번호 ──────────────────────────────
@pytest.mark.parametrize("subject,sender", [
    ("[긴급] 서버 점검", "ops@example.com"),
    ("[서명완료] 대행계약서 문서에 서명이 완료되었습니다", "sign@example.com"),
    (nfd("서비스 장애 공지"), "ops@example.com"),
])
def test_urgent_keyword_notifies_without_ai(clf, subject, sender):
    r = clf.classify(_event(subject, sender=sender))
    assert r.category == NOTIFY and "무조건 알림 키워드" in r.reason and clf.asked == []


@pytest.mark.parametrize("subject", [
    "(광고) 출력·스캔 없이 계약서에 서명하세요", "[산기협] 제안서 작성 과정 안내(6.1(월)~6.3(수), 마감임박, 광고)",
    "[광고] 견적서 무료", "( 광 고 ) 긴급 할인", "（광고） 투자 설명회",
])
def test_ad_label_beats_urgent_keyword(clf, subject):
    r = clf.classify(_event(subject, sender="ad@example.com"))
    assert r.category == SILENT and "광고" in r.reason and clf.asked == []


@pytest.mark.parametrize("subject", [
    "(광고) 견적서 무료 발급", "[광고] 인증번호 없이 가입", "(광고) 세금계산서 자동화",
])
def test_ad_label_is_never_rescued_even_if_admin_removed_the_block_word(clf, monkeypatch, subject):
    monkeypatch.setattr(clf, "_get_filter_config", lambda: {**CONFIG, "spam_keywords": []})
    assert clf.classify(_event(subject)).category == SILENT


@pytest.mark.parametrize("subject", [
    "[제휴, 광고] 샘플 송부드립니다", "회신: 디자인(영상, 광고) 검토 요청", "직장 내 장애인 인식개선 교육 무료 안내",
    "네이버 광고계정 탈취 대응을 위한 대행사 보안 조치 재안내", "회신: TikTok 광고 게재 중지 관련 문의",
    "[광고제휴] 12월 촬영 건", "[광고/마케팅] 협의 일정", "디자인, 광고, 영상 견적 문의", "[버즈빌] 전체 매체 공지 - 광고 서버 인프라 작업 안내",
])
def test_word_ad_without_label_goes_to_ai(clf, subject):
    clf.classify(_event(subject, sender="kim@example.com"))
    assert clf.asked == [None]


def test_other_block_keywords_still_match_anywhere(clf):
    r = clf.classify(_event("12월 뉴스레터입니다", sender="kim@example.com"))
    assert r.category == SILENT and "뉴스레터" in r.reason


@pytest.mark.parametrize("subject,sender", [
    ("[유아이볼] 로그인 인증 코드 123456", "no-reply@uibowl.io"),
    ("[11번가] 요청하신 인증번호를 안내드립니다.", "admin@11st.co.kr"),
    ("123456 is your verification code", "group@example.com"),
    ("123456 is your 6-digit code", "noreply@account.tiktok.com"),
    ("Your request for OTP:123456", "core@example.com"),
    ("Admin two-factor authentication code", "noreply@n.example.com"),
    ("Your CPX Research sign-in code", "noreply@cpx-research.com"),
    ("Verify your identity", "no-reply@login.awsapps.com"),
    ("Slack 확인 코드: ABC-DEF", "no-reply@slack.com"), ("Slack confirmation code: ABC-DEF", "no-reply@slack.com"),
    ("123456 is your Instagram code", "no-reply@mail.instagram.com"), ("[보안코드] 123456", "noreply@example.com"),
    ("Your OTP is 123456", "noreply@example.com"), ("Your ChatGPT code is 123456", "noreply@example.com"),
    ("Your Acme code is A1B2C3", "noreply@example.com"), ("Your Google code is G-482913", "noreply@example.com"),
])
def test_verification_code_notifies_from_any_sender(clf, subject, sender):
    r = clf.classify(_event(subject, sender=sender))
    assert r.category == NOTIFY and clf.asked == []


@pytest.mark.parametrize("subject", ["할인 코드 도착", "Is your code secure? Find out with Snyk", "What is your code coverage?",
                                     "KC인증 번호 조회 방법 안내", "[신규 기능] 인증번호 없이 간편 로그인", "예약 확인 번호 안내",
                                     "Security code scanning alert", "Your promo code inside", "OTP 솔루션 도입 제안", "Claude Code scripts"])
def test_other_codes_are_not_verification(subject):
    assert bm.is_verification_code(subject) is False


def test_blocked_domain_still_wins(clf):
    assert clf.classify(_event("로그인 인증 코드", sender="no-reply@notion.so")).category == SILENT


# ── 2·3·8. 사람별 지정 ────────────────────────────────────
def _pref(uid, sender, subject, preference="silent"):
    return {"user_id": uid, "sender": sender, "subject_pattern": ls.extract_email_type_pattern(subject), "preference": preference}


@pytest.fixture
def prefs(monkeypatch):
    rows = []
    monkeypatch.setattr(ls, "get_user_preferences", lambda uid: [r for r in rows if r["user_id"] == uid])
    return rows


@pytest.mark.parametrize("blocked,mail", [
    ("권한 신청이 접수되었습니다", "권한 신청이 반려되었습니다"),
    ("상품 등록 접수되었습니다", "상품 등록 반려됐어요"),
    ("[카카오] 권한 신청 검수 완료", "[카카오] 권한 신청 검수 반려가 있습니다"),
    ("정산금 이체가 완료되었습니다", "정산금 이체가 실패했습니다"),
    ("[서명시작] '대행계약서_데이데이_이재복 담당자'의 서명", "[서명요청] '대행계약서_데이데이_이재복 담당자'에 서명할 차례"),
    ("[서명시작] '대행계약서_데이데이_이재복 담당자'의 서명", "[서명완료] '대행계약서_데이데이_이재복 담당자' 문서"),
    ("광고 소재 심사 승인 결과", "광고 소재 심사 미승인 결과"),
])
def test_blocking_receipt_does_not_block_rejection(prefs, blocked, mail):
    prefs.append(_pref("U1", "a@x.com", blocked))
    assert ls.get_user_decision("U1", "a@x.com", blocked) == "silent"
    assert ls.get_user_decision("U1", "a@x.com", mail) is None


def test_block_works_across_unicode_forms(prefs):
    prefs.append(_pref("U1", "a@x.com", nfd("[기프티쇼 비즈] 쿠폰 발송 실패 안내")))
    assert ls.get_user_decision("U1", "a@x.com", nfd("[기프티쇼 비즈] 쿠폰 발송 실패 안내")) == "silent"
    assert ls.get_user_decision("U1", "a@x.com", "[기프티쇼 비즈] 쿠폰 발송 실패 안내") == "silent"
    assert ls.get_user_decision("U1", "a@x.com", nfd("[기프티쇼 비즈] 쿠폰 발송 완료 안내")) is None


def test_exact_notify_beats_similar_block(prefs):
    prefs.append(_pref("U1", "a@x.com", "주간 매출 현황 보고 서울"))
    prefs.append(_pref("U1", "a@x.com", "주간 매출 현황 보고 부산", "notify"))
    assert ls.get_user_decision("U1", "a@x.com", "주간 매출 현황 보고 부산") == "notify"
    assert ls.get_user_decision("U1", "a@x.com", "주간 매출 현황 보고 대구") == "silent", "비슷한 것끼리는 직원 차단이 우선"


class _FakeDoc:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def set(self, data):
        self.store[self.key] = data

    def get(self):
        return self

    def to_dict(self):
        return self.store.get(self.key)

    def delete(self):
        self.store.pop(self.key, None)


class _FakeDb:
    """user_feedback 흉내: 저장·조회·삭제가 실제 함수를 그대로 지나가게 한다."""

    def __init__(self):
        self.store, self.uid = {}, None

    def collection(self, name):
        return self

    def document(self, key):
        return _FakeDoc(self.store, key)

    def where(self, field, op, value):
        assert (field, op) == ("user_id", "==")
        self.uid = value
        return self

    def stream(self, **_):
        return [_FakeDoc(self.store, k) for k, v in list(self.store.items()) if v["user_id"] == self.uid]

    def batch(self):
        return _FakeBatch()


class _FakeBatch:
    """commit 전에는 아무것도 저장되지 않는다."""

    def __init__(self):
        self.ops = []

    def set(self, ref, data):
        self.ops.append((ref, data))

    def commit(self):
        for ref, data in self.ops:
            ref.set(data)


def _keep(uid, sender, subject):
    return ls.save_user_notify_preferences([uid], sender, subject)


@pytest.fixture
def db(monkeypatch):
    d = _FakeDb()
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: d)
    return d


def test_notify_and_block_overwrite_each_other(db):
    assert ls.save_user_silent_preference("U1", "a@x.com", "주간 보고")
    assert _keep("U1", "a@x.com", "주간 보고")
    assert [d["preference"] for d in db.store.values()] == ["notify"]
    assert ls.save_user_silent_preference("U1", "a@x.com", "주간 보고")
    assert [d["preference"] for d in db.store.values()] == ["silent"]


def test_saved_notify_is_read_back_and_survives_block_then_unblock(db):
    args = ("U1", "no-reply@toss.com", "정산액을 안내해드려요.")
    assert ls.get_user_decision(*args) is None
    _keep(*args)
    assert ls.get_user_decision(*args) == "notify"
    assert ls.get_user_decision("U2", *args[1:]) is None
    ls.delete_user_silent_preference(*args)          # 예전 메시지에 남은 [다시 알림 받기]
    assert ls.get_user_decision(*args) == "notify"
    ls.save_user_silent_preference(*args)
    ls.save_user_silent_preference(*args)            # 두 번 눌러도 되돌릴 표시는 남는다
    assert ls.get_user_decision(*args) == "silent"
    ls.delete_user_silent_preference(*args)
    assert ls.get_user_decision(*args) == "notify"


def test_plain_block_then_unblock_leaves_nothing(db):
    args = ("U1", "a@x.com", "주간 보고")
    ls.save_user_silent_preference(*args)
    ls.delete_user_silent_preference(*args)
    assert db.store == {}


def test_last_click_wins_even_if_sender_case_differs(prefs):
    subject = "[네이버페이] 판매현황"
    a = {**_pref("U1", "Pay@naver.com", subject, "notify"), "created_at": "2026-12-01T00:00:00"}
    b = {**_pref("U1", "pay@naver.com", subject), "created_at": "2026-12-02T00:00:00"}
    for order in ([a, b], [b, a]):
        prefs[:] = order
        assert ls.get_user_decision("U1", "PAY@naver.com", subject) == "silent"
    a["created_at"] = "2026-12-03T00:00:00"
    assert ls.get_user_decision("U1", "PAY@naver.com", subject) == "notify"


def _blocked(blocked):
    return [{**_pref("U1", "a@x.com", blocked), "original_subject": blocked}]


@pytest.mark.parametrize("blocked,mail", [
    # 유형 이름이 같게 뽑히거나 30자에서 잘려 결과가 가려지는 제목
    ("[크몽] 정산 신청이 접수되었습니다", "[크몽] 정산 신청이 반려되었습니다"),
    ("정기결제가 완료되었습니다", "정기결제가 완료되지 않았습니다"),
    ("[NHN Domain] a.co.kr 도메인명 기간연장 안내", "[NHN Domain] a.co.kr 도메인명 기간연장 결제 실패 안내"),
    ("면접 일정 확정", "면접 일정 취소"), ("12월 청구서 발행", "12월 청구서 미납"),
    ("[네이버 검색광고] 요청하신 파워링크 소재(광고그룹 여름신상)의 검수가 승인되었습니다", "[네이버 검색광고] 요청하신 파워링크 소재(광고그룹 여름신상)의 검수가 반려되었습니다"),
    (nfd("[카카오디벨로퍼스] 개인정보 동의항목 권한 신청 접수"), nfd("[카카오디벨로퍼스] 개인정보 동의항목 권한 신청 반려")),
    # 어미가 붙은 형태
    ("상품 심사 결과 안내", "상품 심사 결과 반려됨"), ("상품 심사 결과 안내", "상품 심사 결과 반려처리되었습니다"),
    ("[카카오] 권한 신청 검수 승인됨", "[카카오] 권한 신청 검수 반려됨"),
    ("고객님, 웹호스팅 서비스 안내 메일입니다.", "고객님의 웹호스팅 서비스 이용이 중지됩니다."),
    ("고객님, 웹호스팅 서비스 안내 메일입니다.", "고객님의 웹호스팅 서비스 이용을 중지합니다"),
    ("고객님, 웹호스팅 서비스 안내 메일입니다.", "고객님의 웹호스팅 서비스 이용이 정지됩니다."),
    ("월간 청구 금액 납부 안내", "월간 청구 금액 연체료 안내"), ("월간 청구 금액 납부 안내", nfd("월간 청구 금액 연체료 안내")),
    # 뜻이 뒤집히는 다른 말
    ("광고 소재 심사 통과 안내", "광고 소재 심사 미통과 안내"), ("서비스 이용 현황 안내", "서비스 이용 정지 안내"),
    ("서비스 이용 현황 안내", "서비스 이용이 정지되었습니다 현황 안내"), ("서버 점검 상태 보고", "서버 점검 상태 보고: 오류 발생"),
    ("광고 소재 심사 통과 안내", "광고 소재 심사 거부 안내"), ("광고 소재 심사 통과 안내", "광고 소재 심사 보류 안내"),
    ("Your app review request approved", "Your app review request denied"),
    ("Your monthly account payment statement", "Your monthly account payment overdue"),
])
def test_bad_news_always_gets_through_a_block(blocked, mail):
    assert ls.get_user_decision("U1", "a@x.com", blocked, _blocked(blocked)) == "silent"
    assert ls.get_user_decision("U1", "a@x.com", mail, _blocked(blocked)) is None


@pytest.mark.parametrize("blocked,mail", [
    ("Your invoice for November 2026", "Your invoice for December 2026"),
    ("Your Daily Report for Nov 3, 2026", "Your Daily Report for Dec 4, 2026"),
    ("Daily Report - Monday", "Daily Report - Tuesday"),
    ("월요일 매출 보고", "화요일 매출 보고"), ("11월 매출 보고", "12월 매출 보고"),
    ("[지원안내]홍길동님이 '리워드앱 서비스' 공고에 지원했습니다.", "[지원안내]정지훈님이 '리워드앱 서비스' 공고에 지원했습니다."),
    ("[지원안내]홍길동님이 '리워드앱 서비스' 공고에 지원했습니다.", "[지원안내]김하늘님이 '경영/행정지원' 공고에 지원했습니다."),
    ("농장 프로그램 신청 결과 안내", "농장 자연체험 프로그램 신청 결과 안내"), ("반려식물 특가 소식", "반려식물 특가 소식"),
    ("[부동산] 이번 주 분양 현장 안내", "[부동산] 이번 주 분양 예정지 현장 안내"), ("주간 여행지 추천 소식", "주간 여행지 추천 소식 - 객실패키지"),
    ("[쇼핑몰] 주문 취소 안내", "[쇼핑몰] 주문 취소 안내"), ("반려동물 용품 소식", "반려동물 용품 소식"),
])
def test_periodic_mail_stays_blocked(blocked, mail):
    assert ls.get_user_decision("U1", "a@x.com", mail, _blocked(blocked)) == "silent"


def test_keep_notifying_does_not_rescue_labeled_ads():
    p = [{**_pref("U1", "a@x.com", "하반기 할인 정산 협의드립니다", "notify"), "original_subject": "하반기 할인 정산 협의드립니다"}]
    assert ls.get_user_decision("U1", "a@x.com", "연말 할인 정산 협의", p) == "notify"
    assert ls.get_user_decision("U1", "a@x.com", "(광고) 블랙프라이데이 할인 시작", p) is None
    ad = [{**_pref("U1", "a@x.com", "(광고) 할인 소식", "notify"), "original_subject": "(광고) 할인 소식"}]
    assert ls.get_user_decision("U1", "a@x.com", "(광고) 새 할인 소식", ad) == "notify", "광고 메일 자체를 받기로 했으면 따른다"


def test_one_broken_preference_does_not_break_the_rest():
    broken = [{"user_id": "U1", "sender": 123, "subject_pattern": "x", "preference": "silent"}, _pref("U1", "a@x.com", "주간 보고")]
    assert ls.get_user_decision("U1", "a@x.com", "주간 보고", broken) == "silent"
    assert ls.muted_patterns_for_ai({"U1": broken}, "A@x.com") == {"U1": broken[:1]}


# ── 처리 전체 흐름 ────────────────────────────────────────
@pytest.fixture
def flow(monkeypatch, prefs):
    from app import main
    from app.services import settings_store as ss

    class Flow:
        users = ["U1", "U2"]
        existing = None
        fail = set()
        category = NOTIFY

    f = Flow()
    f.main, f.prefs = main, prefs
    f.sent, f.saved, f.classified, f.muted, f.forced, f.processed, f.recent = [], [], [], [], [], set(), set()
    monkeypatch.setattr(main.router, "get_targets", lambda e: [NotificationTarget(target_id=u, target_type="user") for u in f.users])
    monkeypatch.setattr(ls, "get_email_event", lambda mid: f.existing)
    monkeypatch.setattr(ls, "save_email_event_snapshot", lambda **k: f.saved.append(k) or True)
    monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self: (True, ""))
    monkeypatch.setattr(main, "_record_llm_usage", lambda u: None)

    def classify(event, muted_patterns=None):
        f.classified.append(event.subject)
        f.muted.append(muted_patterns)
        return AnalysisResult(score=0.9 if f.category == NOTIFY else 0.1, category=f.category, reason="AI", source=AnalysisSource.LLM)

    def forced(event, reason):
        f.forced.append(reason)
        return AnalysisResult(score=1.0, category=NOTIFY, reason=reason, source=AnalysisSource.RULE)

    def deliver(targets, event, analysis):
        ok = [t for t in targets if t.target_id not in f.fail]
        f.sent += [t.target_id for t in ok]
        return ok

    def mark(mid, tid, sender=None, subject=None):
        f.processed.add((mid, tid))
        f.recent.add((sender, subject, tid))

    monkeypatch.setattr(main.classifier, "classify", classify)
    monkeypatch.setattr(main.classifier, "notify_with_summary", forced)
    monkeypatch.setattr(main.slack_service, "deliver", deliver)
    monkeypatch.setattr(main.state_store, "is_processed", lambda mid, tid: (mid, tid) in f.processed)
    monkeypatch.setattr(main.state_store, "is_duplicate_by_content", lambda s, sub, t, **k: (s, sub, t) in f.recent)
    monkeypatch.setattr(main.state_store, "mark_processed", mark)
    monkeypatch.setattr(main.state_store, "claim", lambda mid, tid: (mid, tid) not in f.processed)
    monkeypatch.setattr(main.state_store, "release", lambda mid, tid: None)
    return f


def test_one_persons_block_does_not_affect_colleague(flow):
    subject = "[네이버페이] 판매현황 안내"
    flow.prefs.append(_pref("U1", "Pay@naver.com", subject))
    other = _pref("U1", "news@x.com", "주간 소식")
    flow.prefs.append(other)
    flow.prefs.append(_pref("U2", "boss@x.com", "주간 보고", "notify"))
    r = flow.main.process_single_event(_event(subject, sender="pay@naver.com"))
    assert flow.sent == ["U2"] and r.notification_sent
    assert flow.classified == [subject]
    assert flow.muted == [{"U1": [other]}], "AI에게는 같은 발신자의 차단과 '받기' 지정을 보여주지 않는다"


@pytest.mark.parametrize("order", [("a@x.com", "b@x.com"), ("b@x.com", "a@x.com")])
def test_keep_notifying_works_whichever_mailbox_is_processed_first(flow, monkeypatch, order):
    """같은 메일이 두 메일함에 오면 먼저 처리된 쪽의 '무시'가 저장된다 — 그래도 지정은 지켜져야 한다."""
    flow.category = SILENT
    owners = {"a@x.com": "U1", "b@x.com": "U2"}
    subject = "정산액을 안내해드려요."
    flow.prefs.append(_pref("U1", "no-reply@toss.com", subject, "notify"))
    monkeypatch.setattr(flow.main.router, "get_targets", lambda e: [NotificationTarget(target_id=owners[e.owner], target_type="user")])
    monkeypatch.setattr(ls, "save_email_event_snapshot", lambda **k: setattr(flow, "existing", k) or True)
    for _ in range(2):
        for owner in order:
            ev = _event(subject, sender="no-reply@toss.com")
            ev.owner = owner
            flow.main.process_single_event(ev)
    assert sorted(flow.sent) == ["U1", "U2"]
    assert len(flow.forced) == 1, "요약은 한 번만 만든다"


def test_everyone_blocked_costs_no_ai_and_is_rejudged_for_others(flow, monkeypatch):
    monkeypatch.setattr(ls, "save_email_event_snapshot", lambda **k: flow.saved.append(k) or setattr(flow, "existing", k) or True)
    flow.users = ["U1"]
    flow.prefs.append(_pref("U1", "a@x.com", "주간 매출 보고"))
    ev = _event("주간 매출 보고", sender="a@x.com")
    for _ in range(2):
        flow.main.process_single_event(ev)
    assert flow.classified == [] and flow.sent == [] and len(flow.saved) == 1
    assert flow.saved[0]["final_category"] == "silent" and flow.saved[0]["muted_only"] is True
    flow.users = ["U2"]                       # 같은 메일이 차단하지 않은 동료의 메일함에도 옴
    flow.main.process_single_event(ev)
    assert flow.sent == ["U2"] and flow.saved[1]["muted_only"] is False


def test_manual_block_is_not_overturned(flow):
    flow.existing = {"final_category": "silent", "manually_blocked": True}
    flow.prefs.append(_pref("U1", "a@x.com", "주간 보고", "notify"))
    flow.main.process_single_event(_event("주간 보고", sender="a@x.com"))
    assert flow.sent == [] and flow.forced == []


def test_unreadable_preferences_hold_the_mail_until_next_batch(flow, monkeypatch):
    monkeypatch.setattr(ls, "get_user_preferences", lambda uid: (_ for _ in ()).throw(RuntimeError("503")))
    r = flow.main.process_single_event(_event("주간 보고", sender="a@x.com"))
    assert "보류" in r.analysis.reason
    assert flow.sent == [] and flow.saved == [] and flow.classified == []


def test_failed_person_is_retried_alone(flow):
    ev = _event("회의 일정", sender="kim@x.com")
    flow.fail = {"U2"}
    flow.main.process_single_event(ev)
    assert flow.sent == ["U1"]
    flow.fail, flow.existing = set(), {"final_category": "notify", "reason": "AI", "summary": None}
    flow.main.process_single_event(ev)
    flow.main.process_single_event(ev)
    assert flow.sent == ["U1", "U2"], "이미 받은 사람에게 또 보내지 않고, 실패한 사람만 한 번 더 보낸다"


def test_second_verification_code_is_sent_at_once_but_other_repeats_wait(flow):
    flow.users = ["U1"]
    for mid in ("<a@x>", "<b@x>", "<b@x>"):
        flow.main.process_single_event(_event("[11번가] 요청하신 인증번호를 안내드립니다.", sender="admin@11st.co.kr", mid=mid))
    assert flow.sent == ["U1", "U1"], "새 번호는 바로 보내되 같은 메일은 두 번 보내지 않는다"
    for mid in ("<c@x>", "<d@x>"):
        flow.main.process_single_event(_event("서버 점검", sender="ops@x.com", mid=mid))
    assert flow.sent == ["U1"] * 3


def test_admin_keep_notifying_skips_ai_and_respects_personal_block(flow):
    flow.category = SILENT
    subject = "정산액을 안내해드려요."
    flow.prefs.append(_pref("U1", "no-reply@toss.com", subject, "notify"))
    flow.users = ["U1", "U2", "U3"]
    flow.prefs.append(_pref("U3", "no-reply@toss.com", subject))
    flow.main.process_single_event(_event(subject, sender="no-reply@toss.com"))
    assert flow.classified == [] and len(flow.forced) == 1
    assert flow.sent == ["U1", "U2"]
    assert flow.saved[0]["final_category"] == "notify"


def test_trigger_learns_and_marks_only_delivered(flow, monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "k")
    flow.existing = {"email_id": "<m@x>", "subject": "주간 보고", "from_email": "a@x.com", "to_email": "o@x.com",
                     "timestamp": datetime(2026, 12, 25), "summary": None, "reason": "r"}
    flow.fail = {"U2"}
    learned = []
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: None)
    monkeypatch.setattr(ls, "save_user_notify_preferences", lambda users, *a: learned.extend(users) or True)
    r = flow.main.app.test_client().post("/trigger-notification", json={"email_id": "x", "target_ids": ["U1", "U2"]},
                                         headers={"X-Internal-Key": "k"})
    assert r.status_code == 200 and r.get_json()["sent"] == 1 and r.get_json()["failed"] == 1
    assert learned == ["U1", "U2"]
    assert flow.processed == {("<m@x>", "U1")}


def _trigger(flow, monkeypatch, save_ok=True, db_client=None):
    from app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "k")
    flow.existing = {"email_id": "<m@x>", "subject": "주간 보고", "from_email": "a@x.com", "to_email": "o@x.com",
                     "timestamp": datetime(2026, 12, 25), "summary": None, "reason": "r"}
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: db_client)
    monkeypatch.setattr(ls, "save_user_notify_preferences", lambda *a: save_ok)
    return flow.main.app.test_client().post("/trigger-notification", json={"email_id": "x", "target_ids": ["U1"]},
                                            headers={"X-Internal-Key": "k"})


def test_trigger_does_not_send_if_it_cannot_learn(flow, monkeypatch):
    r = _trigger(flow, monkeypatch, save_ok=False)
    assert r.status_code == 500 and "아직 보내지 않았습니다" in r.get_json()["message"]
    assert flow.sent == [], "보낸 뒤 다시 누르게 하면 같은 알림이 두 번 간다"


def test_trigger_records_delivery_before_updating_the_event(flow, monkeypatch):
    class Broken:
        def collection(self, name):
            raise RuntimeError("503")
    r = _trigger(flow, monkeypatch, db_client=Broken())
    assert r.status_code == 200, "이미 보냈는데 '전송 실패'로 알리면 다시 눌러 두 번 간다"
    assert flow.processed == {("<m@x>", "U1")}, "배치가 같은 메일을 또 보내지 않는다"
    r = _trigger(flow, monkeypatch)
    assert r.status_code == 200 and r.get_json()["sent"] == 0 and r.get_json()["already"] == 1
    assert flow.sent == ["U1"], "오래된 화면에서 다시 눌러도 한 번만 간다"


def test_trigger_reports_total_slack_failure(flow, monkeypatch):
    flow.fail = {"U1"}
    assert _trigger(flow, monkeypatch).status_code == 500
    assert flow.processed == set()


def _stamped(user, sender, subject, preference, when):
    return {**_pref(user, sender, subject, preference), "created_at": when}


@pytest.mark.parametrize("muted_only", [False, True])
@pytest.mark.parametrize("pressed_at", ["2026-12-25T03:00:00.123456", "2026-12-25T03:00:00.000Z"])
def test_keep_notifying_does_not_flush_old_mail(flow, pressed_at, muted_only):
    """[알림 전송] 한 번에, 이미 '무시'로 지나간 같은 종류의 안 읽은 메일이 한꺼번에 가면 안 된다."""
    subject = "[NHN Domain] shop1.co.kr 도메인명 기간연장 안내"
    flow.prefs.append(_stamped("U1", "a@x.com", subject, "notify", pressed_at))
    for saved_at in (datetime(2026, 12, 25, 2, 59), datetime(2026, 12, 25, 2, 59, tzinfo=timezone.utc)):
        flow.users = ["U1"]
        flow.existing = {"final_category": "silent", "created_at": saved_at, "muted_only": muted_only}
        flow.main.process_single_event(_event(subject, sender="a@x.com"))
    assert flow.sent == [] and flow.forced == [] and flow.classified == []
    # 지정이 먼저 있었는데 다른 메일함이 먼저 처리해 '무시'로 저장된 것이면 살린다
    flow.existing = {"final_category": "silent", "created_at": datetime(2026, 12, 25, 3, 1, tzinfo=timezone.utc)}
    flow.main.process_single_event(_event(subject, sender="a@x.com"))
    assert flow.sent == ["U1"]


def _live(flow, db, monkeypatch):
    """지정 저장·조회와 메일 기록까지 실제 함수로 이어 돌린다. 시각은 한 걸음씩 흐른다."""
    clock = [datetime(2026, 12, 25, 1)]

    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            clock[0] += timedelta(minutes=1)
            return clock[0]
    monkeypatch.setattr(ls, "datetime", Clock)
    monkeypatch.setattr(ls, "get_user_preferences", lambda uid: [d.to_dict() for d in db.where("user_id", "==", uid).stream()])
    records = {}
    monkeypatch.setattr(ls, "get_email_event", lambda mid: records.get(mid))
    monkeypatch.setattr(ls, "save_email_event_snapshot", lambda **k: records.__setitem__(
        k["email_id"], {**k, "created_at": Clock.utcnow().replace(tzinfo=timezone.utc)}) or True)

    def batch(mails):
        flow.sent.clear()
        for mid, subject in mails:
            ev = _event(subject, sender="a@x.com")
            ev.message_id = mid
            flow.main.process_single_event(ev)
        return sorted(flow.sent)
    return batch


def test_mail_that_came_while_briefly_blocked_is_not_lost(flow, db, monkeypatch):
    batch = _live(flow, db, monkeypatch)
    flow.users, args = ["U1"], ("U1", "a@x.com", "주간 매출 보고")
    _keep(*args)
    ls.save_user_silent_preference(*args)              # 실수로 [이런 알림 차단]
    assert batch([("<m1>", args[2])]) == []
    ls.delete_user_silent_preference(*args)            # [다시 알림 받기]
    assert batch([("<m1>", args[2])]) == ["U1"]


def test_later_keep_notifying_does_not_leak_into_rejudged_mail(flow, db, monkeypatch):
    batch = _live(flow, db, monkeypatch)
    flow.category = SILENT
    mails = [(f"<m{n}>", f"[NHN Domain] shop{n}.co.kr 도메인명 기간연장 안내") for n in range(5)]
    for uid in flow.users:
        ls.save_user_silent_preference(uid, "a@x.com", mails[0][1])
    assert batch(mails) == [] and flow.classified == []
    _keep("U1", "a@x.com", mails[0][1])                # 다른 메일에서 [알림 전송]
    assert batch(mails) == []
    ls.delete_user_silent_preference("U2", "a@x.com", mails[0][1])
    assert batch(mails) == [], "U2의 해제로 AI가 다시 보되, U1의 나중 지정이 지나간 메일을 살리면 안 된다"
    assert len(flow.classified) == 5 and flow.forced == []


def test_pressing_again_keeps_the_first_designated_time(db):
    args = ("U1", "a@x.com", "주간 보고")
    _keep(*args)
    first = next(iter(db.store.values()))["notify_since"]
    _keep(*args)
    assert next(iter(db.store.values()))["notify_since"] == first


def test_keep_notifying_is_saved_for_everyone_or_no_one(db, monkeypatch):
    real = ls._preference_doc

    def second_fails(d, uid, *a, **k):
        if uid == "U2":
            raise RuntimeError("503")
        return real(d, uid, *a, **k)
    monkeypatch.setattr(ls, "_preference_doc", second_fails)
    assert ls.save_user_notify_preferences(["U1", "U2"], "a@x.com", "주간 보고") is False
    assert db.store == {}


@pytest.mark.parametrize("pref,saved_at", [
    ({}, datetime(2026, 1, 1)), ({"created_at": None}, datetime(2026, 1, 1)), ({"created_at": "언젠가"}, datetime(2026, 1, 1)),
    ({"created_at": 123}, datetime(2026, 1, 1)), ({"created_at": "2030-01-01T00:00:00"}, None),
])
def test_unreadable_time_counts_as_earlier(pref, saved_at):
    assert ls.made_before(pref, saved_at) is True


def test_admin_block_corrects_a_mistaken_keep_notifying(flow, db, monkeypatch):
    from app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "k")
    args = ("U1", "news@x.com", "주간 소식")
    _keep(*args)
    ls.save_user_silent_preference(*args)                      # 직원이 차단했던 표시(notify_since)까지 지워져야 한다
    flow.existing = {"email_id": "<m@x>", "subject": args[2], "from_email": args[1], "slack_targets": ["U1"]}
    monkeypatch.setattr(_FakeDoc, "update", lambda self, d: None, raising=False)
    r = flow.main.app.test_client().post("/block-notification", json={"email_id": "x"}, headers={"X-Internal-Key": "k"})
    assert r.status_code == 200
    assert [(d["preference"], "notify_since" in d) for d in db.store.values()] == [("silent", False)]
    ls.delete_user_silent_preference(*args)
    assert db.store == {}, "차단을 풀면 '받기'가 아니라 지정 없음으로 돌아간다"


def test_preferences_never_look_empty_when_storage_is_down(db, monkeypatch):
    monkeypatch.setattr(db, "stream", lambda **_kw: (_ for _ in ()).throw(RuntimeError("503")))
    with pytest.raises(RuntimeError):
        ls.get_user_preferences("U1")
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: None)
    with pytest.raises(RuntimeError):
        ls.get_user_preferences("U1")
    monkeypatch.setattr(ls.Config, "LEARNING_ENABLED", False)
    assert ls.get_user_preferences("U1") == []


@pytest.mark.parametrize("title", [
    "주식회사 한국자동화(으)로 부터 세금계산서가 발행 되었습니다.", "(주)비비드이벤트(으)로부터 전자세금계산서가 도착했습니다",
    "[채용 지원] 홍길동 · 이벤트 기획자", "[채용 지원] 김민수 · 마케팅 자동화 담당", "Production deployment failed for brand-guide",
    "(주)비비드이벤트로부터 전자세금계산서가 발급되었습니다", "출금 실패 안내 및 재시도 방법", "결제 실패 안내를 드립니다 - 재시도 방법",
    "세미나실 대관 견적 요청이 접수됐어요.", "쿠폰 발송 실패 안내 및 재발송 방법", "제로페이 결제에 실패했습니다", "견적 요청하신 건 답변드립니다",
])
def test_real_event_is_notified_even_with_promo_like_words(title):
    assert bm.classify_noreply(title)[0] == bm.NOTIFY


@pytest.mark.parametrize("title", ["세금계산서 수신 자동화 웨비나", "세금계산서 도착 전 꼭 확인할 절세 가이드",
                                     "결제 실패 안내 메시지 작성 가이드", "배송 실패 안내 자동화 솔루션 출시"])
def test_promotion_about_the_topic_goes_to_ai(title):
    assert bm.classify_noreply(title)[0] == bm.ASK_AI


@pytest.mark.parametrize("title", ["연봉 계산서비스 오픈", "견적 요청하고 스타벅스 쿠폰 받으세요", "배송 실패 제로! 풀필먼트 서비스 오픈", "결제 실패율을 낮춰보세요"])
def test_look_alike_words_stay_ignored(title):
    assert bm.classify_noreply(title) is None


@pytest.mark.parametrize("title", [
    "2027 is your year! Use code NEWYEAR", "Your discount code is SAVE20", "Your coupon code is WELCOME10", "Your 20% off code is: HOLIDAY20",
    "SMS 인증번호 서비스 도입 제안", "보안 코드 리뷰 세미나", "인증번호가 없이 로그인하는 방법", "인증번호는 필요 없이 로그인", "KC-인증번호 발급 안내",
    "(광고) 인증번호 안내", "인증번호 문자 서비스 도입 제안", "인증번호 발송 솔루션 소개", "SMS 인증번호 발송 단가 인하 안내",
    "인증번호 SMS API 연동 안내", "인증번호 알림톡 발송 서비스", "Your Black Friday code is BF2026", "Your exclusive code is VIP20",
    "SAVE20 is your code", "Your code is SAVE20", "Special offer: security code solution launch",
])
def test_code_like_promotions_are_not_verification_codes(title):
    assert not bm.is_verification_code(title)


@pytest.mark.parametrize("title,hit", [
    ("서비스 장애 공지", True), ("결제 장애 발생", True), ("직장 내 장애 인식개선 교육 안내", False), ("장애인 고용 안내", False),
])
def test_outage_keyword(title, hit):
    assert bm.keyword_in_subject("장애", title) is hit


# ── 7. 한 통·한 명의 오류 ─────────────────────────────────
class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class _FakeGmail:
    def __init__(self, bad):
        self.bad = bad

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **k):
        return _Exec({"messages": [{"id": str(i)} for i in range(4)]})

    def get(self, userId, id, format):
        if id in self.bad:
            return _Exec(self.bad[id])
        return _Exec({"id": id, "payload": {"headers": [{"name": "Subject", "value": f"s{id}"}, {"name": "From", "value": "a@x.com"}]}})


def test_one_broken_mail_does_not_stop_the_mailbox(monkeypatch):
    svc = GmailService.__new__(GmailService)
    bad = {"0": RuntimeError("boom"), "2": {"id": "2", "payload": {"headers": [{"name": "From"}]}}}  # 조회 오류 / 해석 불가
    monkeypatch.setattr(svc, "_get_gmail_client_for_user", lambda u: _FakeGmail(bad), raising=False)
    assert [e.subject for e in svc._fetch_unread_for_user("team@example.com")] == ["s1", "s3"]


@pytest.mark.parametrize("header,address", [
    ("홍길동 <kim@x.com>", "kim@x.com"), ('"홍길동, 팀장" <kim@x.com>', "kim@x.com"), ("홍길동, 팀장 <kim@x.com>", "kim@x.com"),
    ("[기프티쇼] 비즈 <noreply@giftishow.com>", "noreply@giftishow.com"), ("(주)핫셀러 <kim@x.com>", "kim@x.com"),
    ("kim@x.com <kim@x.com>", "kim@x.com"), ("kim@x.com", "kim@x.com"), ("", ""),
    # 이름 자리에 공식 주소를 넣은 위장 메일
    ('"홈택스 <noreply@hometax.go.kr>" <x@evil.example>', "x@evil.example"),
    ("홈택스 <noreply@hometax.go.kr> <x@evil.example>", "x@evil.example"),
    ("<x@evil.example> (<noreply@hometax.go.kr>)", "x@evil.example"),
    ("<x@evil.example> (a (b) <noreply@hometax.go.kr>)", "x@evil.example"),
    ("<x@evil.example> (\\) <noreply@hometax.go.kr>)", "x@evil.example"),
    ("회사 :) <kim@x.com>", "kim@x.com"), ("팀 (서울 (본사)) <kim@x.com>", "kim@x.com"),
])
def test_sender_is_the_real_address(header, address):
    assert GmailService._extract_sender_address(header) == address


def test_deliver_returns_only_people_who_got_it():
    class Client:
        def conversations_open(self, users):
            if users == ["U2"]:
                raise RuntimeError("no dm")
            return {"channel": {"id": "D" + users[0]}}

        def chat_postMessage(self, **k):
            return {"ok": True}

    svc = SlackService()
    svc.client = Client()
    targets = [NotificationTarget(target_id=u, target_type="user") for u in ("U1", "U2", "U3")]
    a = AnalysisResult(score=1.0, category=NOTIFY, reason="r")
    assert [t.target_id for t in svc.deliver(targets, _event("s"), a)] == ["U1", "U3"]
    assert svc.send_notification(targets, _event("s"), a) is False
    assert svc.send_notification(targets[:1], _event("s"), a) is True
