"""
차단 규칙 판정(get_user_decision) 테스트

배경(2026-10-20): 슬랙 "차단" 버튼으로 만든 규칙이 같은 발신자의 다른 종류 메일까지
막는 과차단이 있었다. 예) NHN "도메인명 기간연장 안내"를 차단하면 같은 발신자의
"메일 인증번호 안내"·"도메인 등록 완료"까지 차단됨 — 접두어([NHN Domain])·'*'·
'안내'·영어 전치사 같은 일반 단어가 키워드 겹침 수에 들어갔기 때문.

기대 동작:
  - 발신자 정확 일치 + (유형 패턴 완전 일치 또는 의미 키워드 기준 같은 유형) → 차단
  - 뜻을 뒤집는 단어(취소/완료/실패/승인/거절/not …)가 한쪽에만 있으면 다른 유형 → 통과
  - 규칙 키워드가 1개면 완전히 같아야, 2개면 둘 다 메일에 있어야, 3개 이상이면 3개 겹침
    (은행명·달·도메인명처럼 변수만 다른 긴 제목은 같은 유형으로 본다)
  - 기존에 저장된 두 형태의 규칙(접두어 있는 패턴 / 없는 패턴) 모두 그대로 동작
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.services.learning_store as ls  # noqa: E402

USER = "U_TEST_KWON"
NHN = "no-reply-hosting@nhn.com"
NHN_DELETE = "domain.nhn.com@nhn.com"
JOBKOREA = "jobkoinfo@jobkorea.co.kr"

# 실제 NHN 메일 제목 유형 (2026-10 운영 메일함에서 확인)
SUBJ_RENEW_COKR = "[NHN Domain] marketingten.co.kr 도메인명 기간연장 안내 입니다."
SUBJ_RENEW_COM = "[NHN Domain] snsrocket.com 도메인명 기간연장 안내 입니다."
SUBJ_AUTH_MAIL = "[NHN Domain] marketingo.co.kr 메일 인증번호 안내"
SUBJ_AUTH_ISSUE = "[NHN Domain] marketingo.co.kr 인증번호 발급 안내입니다."
SUBJ_REGISTERED = "[NHN Domain] marketingo.co.kr 고객님 도메인 등록 완료되었습니다."
SUBJ_RENEWED = "[NHN Domain] marketingo.co.kr 고객님 도메인 기간연장 완료되었습니다."
SUBJ_DELETE = "[NHN Domain] marketingo.co.kr 도메인명 삭제 안내 입니다."
SUBJ_EXPIRE = "[NHN Domain] marketingo.co.kr 도메인 만료 안내"


def _rule_from(subject):
    """차단 버튼이 실제 제목으로 만드는 규칙 패턴 그대로."""
    return ls.extract_email_type_pattern(subject)


def _blocked(user_id, sender, subject):
    return ls.get_user_decision(user_id, sender, subject) == "silent"


def _pref(sender, pattern, user_id=USER):
    return {"user_id": user_id, "sender": sender, "subject_pattern": pattern, "preference": "silent"}


@pytest.fixture
def prefs(monkeypatch):
    """Firestore 대신 메모리 규칙 목록을 쓰게 한다."""
    store = {"rules": []}
    monkeypatch.setattr(ls, "get_user_preferences",
                        lambda uid: [r for r in store["rules"] if r["user_id"] == uid])
    return store


@pytest.fixture(params=["접두어있음", "접두어없음"])
def nhn_rule(request):
    """규칙 A: 버튼이 만드는 형태(접두어 포함) / 규칙 B: 접두어 없는 짧은 형태(운영에 직접 저장한 형태)."""
    if request.param == "접두어있음":
        return _rule_from(SUBJ_RENEW_COKR)
    return _rule_from("도메인명 기간연장 안내")


def test_rule_patterns_are_what_we_expect():
    # 패턴 추출 함수의 출력 형태를 고정 (저장 데이터 호환). 바뀌면 아래 테스트 전제가 깨진다.
    assert _rule_from(SUBJ_RENEW_COKR) == "[NHN Domain] 도메인 기간연장 안내"
    assert _rule_from("도메인명 기간연장 안내") == "도메인 기간연장 안내"


def test_renewal_notice_is_blocked(prefs, nhn_rule):
    prefs["rules"] = [_pref(NHN, nhn_rule)]
    assert _blocked(USER, NHN, SUBJ_RENEW_COKR) is True
    assert _blocked(USER, NHN, SUBJ_RENEW_COM) is True


@pytest.mark.parametrize("subject", [SUBJ_AUTH_MAIL, SUBJ_AUTH_ISSUE, SUBJ_REGISTERED, SUBJ_EXPIRE],
                         ids=["메일인증번호", "인증번호발급", "등록완료", "만료안내"])
def test_other_mail_from_same_sender_passes(prefs, nhn_rule, subject):
    """과차단 회귀: 같은 발신자라도 다른 종류 메일은 통과해야 한다."""
    prefs["rules"] = [_pref(NHN, nhn_rule)]
    assert _blocked(USER, NHN, subject) is False


def test_renewal_done_notice_is_also_blocked_known_limitation(prefs, nhn_rule):
    """알려진 한계: '도메인 기간연장 완료' 확인 메일은 제목 분석기(extract_email_type_pattern)가
    '도메인 기간연장 안내' 유형으로 통일하므로 같은 규칙에 걸린다 (2026-10-20 사용자에게 고지)."""
    prefs["rules"] = [_pref(NHN, nhn_rule)]
    assert _blocked(USER, NHN, SUBJ_RENEWED) is True


def test_delete_notice_passes_even_if_same_sender(prefs):
    prefs["rules"] = [_pref(NHN, _rule_from(SUBJ_RENEW_COKR))]
    assert _blocked(USER, NHN, SUBJ_DELETE) is False
    assert _blocked(USER, NHN_DELETE, SUBJ_DELETE) is False


def test_different_sender_is_never_blocked(prefs):
    prefs["rules"] = [_pref(NHN, _rule_from(SUBJ_RENEW_COKR))]
    assert _blocked(USER, "other@nhn.com", SUBJ_RENEW_COKR) is False


def test_sender_match_is_case_and_space_insensitive(prefs):
    prefs["rules"] = [_pref(" No-Reply-Hosting@NHN.com ", _rule_from(SUBJ_RENEW_COKR))]
    assert _blocked(USER, NHN, SUBJ_RENEW_COKR) is True


def test_second_rule_of_same_sender_still_matches(prefs):
    """같은 발신자 규칙 2건 중 두 번째만 맞는 경우."""
    prefs["rules"] = [_pref(NHN, _rule_from(SUBJ_AUTH_MAIL)), _pref(NHN, _rule_from(SUBJ_RENEW_COKR))]
    assert _blocked(USER, NHN, SUBJ_RENEW_COM) is True


def test_jobkorea_rule_still_blocks(prefs):
    """기존 규칙 회귀: 잡코리아 지원 알림 차단(2026-04)."""
    prefs["rules"] = [_pref(JOBKOREA, "[지원안내] 채용 지원 알림")]
    assert _blocked(USER, JOBKOREA, "[지원안내]홍길동님이 '리워드앱 서비스' 공고에 지원했습니다.") is True
    # 접두어가 매번 달라져 추출기가 접두어를 떼는 경우(한쪽에만 대괄호) 도 같은 유형
    assert _blocked(USER, JOBKOREA, "[임원비서_지원안내]김철수님이 '경영지원' 공고에 지원했습니다.") is True


def test_legacy_null_pattern_is_skipped(prefs):
    prefs["rules"] = [_pref(NHN, None)]
    assert _blocked(USER, NHN, SUBJ_RENEW_COKR) is False


def test_malformed_pattern_is_skipped_not_crashing(prefs):
    """규칙 하나가 깨진 데이터(문자열 아님)여도 그 규칙만 건너뛰고 나머지는 본다."""
    prefs["rules"] = [_pref(NHN, 12345), _pref(NHN, _rule_from(SUBJ_RENEW_COKR))]
    assert _blocked(USER, NHN, SUBJ_RENEW_COM) is True
    assert _blocked(USER, NHN, SUBJ_AUTH_MAIL) is False


def test_exact_pattern_match_blocks_even_with_only_generic_words(prefs):
    """의미 키워드가 없어도 패턴이 완전히 같으면 차단(완전 일치 경로 유지)."""
    prefs["rules"] = [_pref("x@y.com", "안내")]
    assert _blocked(USER, "x@y.com", "안내") is True
    assert _blocked(USER, "x@y.com", "결제 안내") is False


def test_no_rules_means_no_block(prefs):
    prefs["rules"] = []
    assert _blocked(USER, NHN, SUBJ_RENEW_COKR) is False


def test_rules_of_other_user_do_not_apply(prefs):
    prefs["rules"] = [_pref(NHN, _rule_from(SUBJ_RENEW_COKR), user_id="U_SOMEONE_ELSE")]
    assert _blocked(USER, NHN, SUBJ_RENEW_COKR) is False


def test_untitled_mail_does_not_match_a_real_rule(prefs):
    """제목 없는 메일의 대체 패턴 '일반 메일'이 '일반 배송 안내' 규칙에 걸리면 안 된다."""
    prefs["rules"] = [_pref("x@y.com", _rule_from("일반 배송 안내"))]
    assert _blocked(USER, "x@y.com", "") is False


def test_very_long_subject_is_handled_quickly(prefs):
    """긴 제목 1통으로 배치가 느려지지 않아야 한다 (제목 1,000자 상한)."""
    import time
    prefs["rules"] = [_pref("x@y.com", _rule_from("도메인 기간연장 안내"))]
    t0 = time.perf_counter()
    _blocked(USER, "x@y.com", "도메인기간" * 2000)
    assert time.perf_counter() - t0 < 0.5


# ── 실제 운영 데이터에서 나온 회귀 사례 (2026-10-20, 최근 14일 메일 대조) ──────
# 같은 종류인데 달·도메인명·은행명 같은 변수만 다른 경우는 계속 차단되어야 하고,
# 같은 발신자라도 종류가 다르면(주문 취소 ↔ 비즈머니 충전) 통과해야 한다.
@pytest.mark.parametrize("sender,rule_subject,mail_subject,expected", [
    ("ktbill@kt-bill.kt.com",
     "2026년 2월 KT email 명세서입니다.(z!62141821***)",
     "2026년 10월 KT email 명세서입니다.(z!69233397***)", True),
    ("no-reply@whois.co.kr",
     "[중요] growthbiz.jp 만료 임박, 지금 연장하세요.",
     "[중요] weflue.io 만료 임박, 지금 연장하세요.", True),
    ("no-reply@whois.co.kr",
     "[중요] growthbiz.jp 만료 임박, 지금 연장하세요.",
     "[중요] weflue.com 만료 임박, 지금 연장하세요.", True),   # 치환 목록 안(.com) 도메인과 섞여도 같은 유형
    ("danal_admin@danal.co.kr",
     "[계좌이체/가상계좌 작업 공지] 수협은행 작업 공지(04/25) -다날-",
     "[다날페이카드 작업공지] 하나카드 작업 공지 (10/11 ~ 10/15) -다날-", True),
    ("danal_admin@danal.co.kr",
     "[LGU+ 작업공지] LGU+ 휴대폰결제 유관부서 패치 작업 공지 (10/2 ~ 10/3)",
     "[LGU+ 작업공지] LGU+ 휴대폰결제 서비스 작업 공지 (10/16 23:00 ~ 익일 14:00) -다날-", True),
    ("noreply@giftishow.com",
     "[기프티쇼 비즈] 주문 취소 안내",
     "[기프티쇼 비즈] 비즈머니 충전 안내", False),
    ("noreply@giftishow.com",
     "[기프티쇼 비즈] 주문 취소 안내",
     "[기프티쇼 비즈] 주문 취소 안내", True),
    ("no-reply@mail.slack-status.com",
     "Users unable to access Slack using SSO",
     "Some users unable to sign in", False),   # 'to' 같은 영어 전치사가 겹침으로 세어지면 안 됨
], ids=["KT명세서_달만다름", "whois_도메인명만다름", "whois_com섞임", "다날_은행명날짜다름", "다날_LGU",
        "기프티쇼_취소vs충전", "기프티쇼_같은제목", "슬랙상태_영어전치사"])
def test_real_world_regressions(prefs, sender, rule_subject, mail_subject, expected):
    prefs["rules"] = [_pref(sender, _rule_from(rule_subject))]
    assert _blocked(USER, sender, mail_subject) is expected


# ── 리뷰에서 나온 가상 사례: 뜻을 뒤집는 단어·대괄호 안 유형·구분어 ──────────
@pytest.mark.parametrize("rule_subject,mail_subject,expected", [
    ("[Toss] 결제 안내", "[Toss] 결제 실패 안내", False),                 # '실패'가 한쪽에만
    ("정기 결제 승인 완료", "정기 결제 승인 취소", False),                  # 3개 겹쳐도 완료↔취소
    ("Payment received", "Payment not received", False),                 # not
    ("[결제 승인] 주문 처리 안내", "[결제 거절] 주문 처리 안내", False),    # 대괄호 안 승인↔거절
    ("[정기] 서비스 점검 공지 -다날-", "[긴급] 서비스 장애 공지 -다날-", False),  # 긴급/장애
    ("[기프티쇼 비즈] 주문 취소 요청 거절 안내", "[기프티쇼 비즈] 주문 취소 안내", False),  # 구체 규칙이 일반 메일을 막지 않음
    ("[AWS] S3 장애 안내", "[AWS] EC2 장애 안내", False),                # 글자+숫자 토큰은 구분어
    ("[AWS] S3 장애 안내", "[AWS] S3 장애 안내 (재공지)", True),
    ("Order_Cancel 안내", "Order Cancel 안내", True),                    # 밑줄은 단어 경계
    ("KT명세서 도착", "KT 명세서 도착", True),                           # 한영 붙임은 단어 경계
    ("[NHN Domain] 도메인 기간연장 안내", "[NHN Domain] 도메인 기간연장 안내 (재안내)", True),
    ("청구서", "[Anthropic] 청구서 발행 안내", True),                     # 분석기가 둘 다 '청구서' 유형으로 통일
    ("[Toss] 결제", "[Toss] 결제 금액 변경", False),                       # 한 단어 규칙은 키워드가 완전히 같을 때만
], ids=["결제vs결제실패", "승인완료vs승인취소", "not", "대괄호승인vs거절", "점검vs장애", "구체규칙vs일반메일",
        "S3vsEC2", "S3재공지", "밑줄경계", "한영경계", "재안내", "청구서유형통일", "한단어규칙"])
def test_review_cases(prefs, rule_subject, mail_subject, expected):
    prefs["rules"] = [_pref("x@y.com", _rule_from(rule_subject))]
    assert _blocked(USER, "x@y.com", mail_subject) is expected


# ── 의미 키워드 추출 단위 테스트 ───────────────────────────────────────
@pytest.mark.parametrize("pattern,expected", [
    ("[NHN Domain] 도메인 기간연장 안내", {"도메인", "기간연장"}),
    ("도메인 기간연장 안내", {"도메인", "기간연장"}),
    ("[NHN Domain] * 메일 인증번호 안내", {"인증번호"}),
    ("[NHN Domain] * 인증번호 발급 안내입니다.", {"인증번호", "발급"}),
    ("[NHN Domain] * 고객님 도메인 등록 완료되었습니다.", {"도메인", "등록", "완료"}),
    ("[지원안내] 채용 지원 알림", {"채용", "지원"}),
    ("Re: Invoice #*", {"invoice"}),
    ("Users unable to access Slack u...", {"users", "unable", "access", "slack"}),
    ("*년 2월 KT email 명세서입니다.(z!****)", {"kt", "email", "명세서"}),   # '2월'은 숫자+한 글자로 쪼개져 변수로 빠짐
    ("[중요] growthbiz.jp 만료 임박, 지금 연장하세요.", {"만료", "임박", "지금", "연장하세요"}),
    ("[계좌이체/가상계좌 작업 공지] 수협은행 작업 공지(04/25) -다날-", {"수협은행", "작업", "공지", "다날"}),
    ("일반 메일", set()),
    ("안내", set()),
    ("", set()),
    (None, set()),
    (12345, set()),
], ids=["접두어제거", "접두어없음", "와일드카드제거", "꼬리형식어제거", "등록완료", "잡코리아", "영문소문자",
        "영어전치사제거", "숫자만토큰제거", "도메인제거", "다날", "일반메일", "형식어만", "빈문자열", "None", "비문자열"])
def test_silence_keywords(pattern, expected):
    assert ls._silence_keywords(pattern) == expected


def test_silence_split_keeps_bracket_words_separately():
    assert ls._silence_split("[결제 승인] 주문 처리 안내") == ({"결제", "승인"}, {"주문", "처리"})


@pytest.mark.parametrize("rule,mail,same", [
    ("도메인 기간연장 안내", "[NHN Domain] 도메인 기간연장 안내", True),
    ("[NHN Domain] 도메인 기간연장 안내", "도메인 기간연장 안내", True),
    ("[NHN Domain] 도메인 기간연장 안내", "[NHN Domain] * 메일 인증번호 안내", False),
    ("[NHN Domain] 도메인 기간연장 안내", "[NHN Domain] 도메인 만료 안내", False),
    ("[NHN Domain] 도메인 기간연장 안내", "[NHN Domain] * 고객님 도메인 등록 완료되었습니다.", False),
    ("주문 취소 안내 (주문번호 *)", "주문 확정 안내 (주문번호 *)", False),   # 키워드 3개 중 2개만 겹침
    ("안내", "안내", False),  # 의미 키워드 없음 → 완전 일치는 호출부에서 따로 처리
])
def test_silence_patterns_match(rule, mail, same):
    assert ls._silence_patterns_match(rule, mail) is same
