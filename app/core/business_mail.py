"""
business_mail.py - 제목으로 '꼭 와야 할 업무 메일'을 알아보는 규칙

[왜 필요한가] (2026-12-25 점검)
  - noreply@ 같은 발신 전용 주소는 내용도 보지 않고 무시했는데, 30일 924통 안에 견적서·세금계산서·
    쿠폰 발송 실패·인증번호 같은 업무 메일이 100통 넘게 섞여 있었다.
  - AI에게 맡기면 같은 종류도 날마다 판단이 달라져서, 종류가 분명한 것은 규칙으로 정한다.

[판정]
  - 인증번호 메일      : 발신자와 상관없이 알림 (유효시간이 3~5분이라 놓치면 쓸모가 없음)
  - 발신 전용 + 업무   : NOTIFY(바로 알림) 또는 ASK_AI(AI가 판단) — 종류는 아래 목록
  - 발신 전용 + 그 외  : 지금처럼 무시
  - '(광고)' 표시 메일 : 어떤 규칙으로도 살리지 않는다
  - 앱 심사(애플)      : 거절·메시지·파일 문제·출시 승인 대기는 바로 알림, 진행 소식은 아침에 모아서 알림
  - 급한 메일          : 보안 경고·결제 문제·인증번호·긴급은 새벽에도 바로 알림 (나머지 새벽 알림은 아침에 모아서)

종류를 더하거나 뺄 때는 실제 한 달 기록에 대입해 늘어나는 알림 수를 먼저 확인할 것.
"""
import re
import unicodedata
from typing import Optional, Tuple

NOTIFY = "notify"
ASK_AI = "ask_ai"


def normalize_text(text: Optional[str]) -> str:
    """비교용 정규화: 한글 자모 결합(NFC) + 소문자 + 공백 정리.

    기프티쇼처럼 한글이 풀린 형태(NFD)로 오는 제목은 화면에는 같아 보여도 글자 비교가 실패한다.
    """
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text or "")).strip().lower()


# ── 광고 표시 ────────────────────────────────────────────
# '(광고)', '[광고]', '( 광 고 )', 줄 맨 앞의 '광고)' 형태
_AD_LABEL_RE = re.compile(r"(^|[(\[<（【〔［])\s*광\s*고\s*[)\]>）】〕］]")
# '(6.1(월)~6.3(수), 마감임박, 광고)'처럼 괄호 끝에 붙인 표시. '[제휴, 광고] 견적서' 같은 업무 제목과
# 갈리도록 바로 앞에 모집·할인 같은 홍보 단어가 있을 때만 광고 표시로 본다.
_AD_TAIL_RE = re.compile(r"(마감|모집|무료|할인|선착순|특가|이벤트|혜택)[^()\[\]]{0,15},\s*광\s*고\s*[)\]）】〕］]")


def is_ad_labeled(subject: Optional[str]) -> bool:
    """법정 광고 표시가 있는 제목인지.

    '[광고제휴]', '(광고/마케팅) 협의', '네이버 광고계정 보안 조치'처럼 단어만 들어간 업무 메일은
    광고 표시가 아니다.
    """
    s = normalize_text(subject)
    return bool(_AD_LABEL_RE.search(s) or _AD_TAIL_RE.search(s))


def keyword_in_subject(keyword: str, subject: Optional[str]) -> bool:
    """관리자가 등록한 키워드가 제목에 있는지.

    '광고'는 광고 '표시'가 있을 때만, '장애'는 '장애인'·'장애 인식개선'(교육 홍보)이 아닐 때만 맞는 것으로 본다.
    """
    k = normalize_text(keyword)
    if not k:
        return False
    if k == "광고":
        return is_ad_labeled(subject)
    if k == "장애":
        return bool(re.search(r"장애(?!인|\s*인식)", normalize_text(subject)))
    return k in normalize_text(subject)


# ── 인증번호 ─────────────────────────────────────────────
# '인증번호가 없이 로그인', '인증번호 서비스 도입 제안', '보안 코드 리뷰 세미나'는 번호를 담은 메일이 아니다
_NOT_A_CODE = (r"(?!\s*[은는이가를]?\s*(?:(?:필요\s*)?(?:없이|없는)|(?:(?:문자|sms|알림톡|발송|전송)\s*){0,3}"
               r"(?:서비스|솔루션|플랫폼|대행|도입|연동|단가|비용|요금|리뷰|세미나|api)))")
# 'Your discount code is SAVE20' 같은 할인 코드 제외
_NO_PROMO = r"(?:(?!\b(?:discount|promo|promotion|coupon|voucher|gift|off|referral)\b).){0,30}"
# 번호 모양: 482913 / G-482913 / A1B2C3 (SAVE20·BF2026처럼 단어 뒤에 숫자만 붙은 것은 할인 코드)
_CODE_VALUE = r"(?:(?:[a-z]{1,3}-)?\d[a-z0-9-]{3,}|[a-z]+\d+[a-z]+\d[a-z0-9-]*)"
_VERIFICATION_RE = re.compile(
    r"(?<!kc)(?<!kc[ -])인증\s*(?:번호|코드)" + _NOT_A_CODE + r"|(?:확인|보안)\s*코드" + _NOT_A_CODE +
    r"|(verification|confirmation|security|authentication|two-factor|2fa|sign[- ]?in|log[- ]?in) code"
    r"(?! ?(scan|review|quality|analysis|sample|example|solution|service|platform|training|webinar|api))"
    r"|one-?time (code|password|passcode|pin)\b"
    r"|\botp\s*([:：]|is\s*\d)"
    # '123456 is your Instagram code' / 'Your Google code is G-123456' — 숫자로 된 번호가 있어야 인정
    # ('Is your code secure?', '2027 is your year! Use code …', 'Your code is SAVE20' 같은 홍보 제목과 구분)
    r"|\b(?!20\d\d is)" + _CODE_VALUE + r" is your\b" + _NO_PROMO + r"\bcode\b"
    r"|\byour\b" + _NO_PROMO + r"\bcode is:? " + _CODE_VALUE +
    r"|^verify your identity$"
    r"|認証(コード|番号)|確認コード"
)


def is_verification_code(subject: Optional[str]) -> bool:
    """로그인·가입 인증번호를 담은 메일인지."""
    return not is_ad_labeled(subject) and bool(_VERIFICATION_RE.search(normalize_text(subject)))


# ── 발신 전용 주소로 오는 업무 메일 ──────────────────────
_NOREPLY_BUSINESS_KINDS = [
    # 종류가 분명해 바로 알리는 것
    (NOTIFY, "계산서", re.compile(r"계산서(?!비스)")),
    (NOTIFY, "견적", re.compile(r"견적서|견적\s*요청(?!하(고|면|세요))")),
    (NOTIFY, "실패 안내", re.compile(
        r"(발송|전송|결제|승인|입금|출금|이체|송금|지급|환불|충전|정산|배송)\s*(에|이|가|을|를)?\s*실패(?!율|\s*제로)"
        r"|payment (has |was )?failed|failed payment|(couldn['’]t|could not|unable to) process your payment"
        r"|delivery status notification \(failure\)|undelivered mail|mail delivery failed"
        r"|production deployment failed|run failed: deploy to production")),
    (NOTIFY, "채용 지원", re.compile(r"\[채용 지원\]")),
    (NOTIFY, "보안 취약점", re.compile(r"보안\s*취약점|security vulnerabilit|중요 보안 알림|critical security alert")),
    # 제목만으로는 업무인지 홍보인지 갈려서 AI가 보는 것
    (ASK_AI, "청구·결제 내역", re.compile(
        r"청구서|인보이스|\binvoice\b|영수증|\breceipt\b|領収書|請求書|결제\s*내역|결제\s*완료")),
    (ASK_AI, "정지·삭제 예고", re.compile(r"일시\s*(정지|중지)|이용\s*정지|계정\s*정지|완전\s*삭제|一時停止|suspend")),
    (ASK_AI, "반려·거절", re.compile(r"반려(?!견|묘|동물|생활|식물)|거절|rejected|declined")),
    (ASK_AI, "조치 요청", re.compile(r"조치(가)?\s*필요|action (may be )?required|ご対応")),
    (ASK_AI, "문의 답변", re.compile(r"문의.{0,10}답변|답변.{0,10}(등록|도착|확인)")),
]


# 아래 종류는 단어가 있어도 '배송 실패를 줄이는 방법', '세금계산서 자동화 서비스 소개' 같은 홍보일 수 있다 → AI가 본다
_PROMO_CHECKED_KINDS = {"계산서", "견적", "실패 안내"}
_PROMO_CONTEXT_RE = re.compile(
    r"방법|비결|가이드|노하우|소개|자동화|줄이는|웨비나|세미나|이벤트|출시|무료|혜택|\btips?\b|how to|webinar|\bguide\b")
# 실제로 일어난 일을 알리는 문구면 홍보 단어가 있어도 바로 알린다 ('한국자동화로부터 세금계산서가 발행되었습니다')
_REAL_EVENT_RE = re.compile(
    r"계산서.{0,12}((발행|발급)\s*(되|됐|완료|하였|했)|(도착|수신)\s*(되|됐|완료|하였|했|안내)|승인\s*요청)|견적\s*요청(이|가)"
    r"|(발송|전송|결제|승인|입금|출금|이체|송금|지급|환불|충전|정산|배송)\s*실패\s*안내\s*($|를\s*드|입니다|드립니다|및|[^\w\s])"
    r"|production deployment failed|run failed: deploy to production")


def classify_noreply(subject: Optional[str]) -> Optional[Tuple[str, str]]:
    """발신 전용 주소로 온 메일의 업무 종류. (NOTIFY|ASK_AI, 종류 이름) 또는 None(업무 아님)."""
    if is_ad_labeled(subject):
        return None
    s = normalize_text(subject)
    for action, label, pattern in _NOREPLY_BUSINESS_KINDS:
        if pattern.search(s):
            promo = label in _PROMO_CHECKED_KINDS and _PROMO_CONTEXT_RE.search(s) and not _REAL_EVENT_RE.search(s)
            return (ASK_AI if promo else action), label
    return None


# ── 앱 심사 메일 (애플 App Store Connect) ─────────────────
# 2026-11-25~12-25 한 달 554통. '심사 대기 → 심사 중 → 완료 → 출시'처럼 읽기만 하면 되는 진행 소식이 대부분이라
# 문제·할 일만 바로 알리고 나머지는 아침에 모아서 알린다(app/services/bundle_service.py).
# 아래에 없는 새 문구는 모으지 않고 원래대로 AI가 판단한다 — 처음 보는 문제를 다음 날까지 묵히지 않기 위해.
BUNDLE = "bundle"
_APP_REVIEW_SENDER = "no_reply@email.apple.com"
_PLATFORM = r"\((?:ios|ipados|macos|tvos|visionos|watchos)\)"
_APP_REVIEW_RULES = [
    (NOTIFY, "심사에서 문제 발견", re.compile(rf"^there['’]s an issue with your (?P<app>.+?) {_PLATFORM} submission\.?$", re.I)),
    (NOTIFY, "심사팀 메시지", re.compile(rf"^you have a message from app review about (?P<app>.+?)(?: {_PLATFORM})?\.?$", re.I)),
    (NOTIFY, "올린 앱 파일 문제", re.compile(r"^the uploaded build for (?P<app>.+) has one or more issues\.?$", re.I)),
    (BUNDLE, "심사 완료", re.compile(rf"^review of your (?P<app>.+?) {_PLATFORM} submission is complete\.?$", re.I)),
    (BUNDLE, "새 버전 올리기 완료", re.compile(
        r"^app store connect: version (?P<version>[\d.]+)(?: \([^)]*\))? for (?P<app>.+) has completed processing\.?$", re.I)),
]
_APP_STATUS_RE = re.compile(
    rf"^(?:the status of your {_PLATFORM} app, (?P<app>.+), is now|your app, (?P<app2>.+), is) [\"“](?P<status>[^\"”]+)[\"”]\.?$", re.I)
_APP_STATUSES = {
    # 승인은 났지만 사람이 [출시]를 눌러야 스토어에 올라간다
    "pending developer release": (NOTIFY, "승인됨 — 출시 버튼을 눌러야 함"),
    "rejected": (NOTIFY, "심사 거절"),
    "metadata rejected": (NOTIFY, "심사 거절"),
    "invalid binary": (NOTIFY, "올린 앱 파일 문제"),
    "removed from sale": (NOTIFY, "스토어에서 내려감"),
    "developer removed from sale": (NOTIFY, "스토어에서 내려감"),
    "prepare for submission": (BUNDLE, "제출 준비 중"),
    "ready for review": (BUNDLE, "제출 준비됨"),
    "waiting for review": (BUNDLE, "심사 대기"),
    "in review": (BUNDLE, "심사 중"),
    "processing for distribution": (BUNDLE, "출시 처리 중"),
    "ready for distribution": (BUNDLE, "스토어 출시 완료"),
    "ready for sale": (BUNDLE, "스토어 출시 완료"),
    "developer rejected": (BUNDLE, "우리가 심사를 취소함"),  # 애플의 거절이 아니라 개발자가 스스로 취소한 상태
}


def classify_app_review(sender: Optional[str], subject: Optional[str]) -> Optional[Tuple[str, str, str]]:
    """앱 심사 메일의 종류. (NOTIFY|BUNDLE, 종류 이름, 앱 이름) 또는 None(앱 심사 메일이 아니거나 처음 보는 문구)."""
    if (sender or "").strip().lower() != _APP_REVIEW_SENDER:
        return None
    # 앱 이름은 보여 줄 때 쓰므로 원래 대소문자를 지킨다
    s = re.sub(r"\s+", " ", unicodedata.normalize("NFC", subject or "")).strip()
    for action, label, pattern in _APP_REVIEW_RULES:
        m = pattern.match(s)
        if m:
            version = m.groupdict().get("version")
            return action, f"{label} ({version})" if version else label, m.group("app")
    m = _APP_STATUS_RE.match(s)
    if m:
        known = _APP_STATUSES.get(m.group("status").strip().lower())
        if known:
            return known[0], known[1], m.group("app") or m.group("app2")
    return None


UNKNOWN_REVIEW = (NOTIFY, "처음 보는 문구")


def app_review_kind(sender: Optional[str], subject: Optional[str]) -> Optional[Tuple[str, str]]:
    """직원별 지정을 비교할 때 쓰는 종류. 처음 보는 문구도 하나의 종류로 본다. 앱 심사 메일이 아니면 None."""
    if (sender or "").strip().lower() != _APP_REVIEW_SENDER:
        return None
    return (classify_app_review(sender, subject) or UNKNOWN_REVIEW)[:2]


def is_bundled(sender: Optional[str], subject: Optional[str]) -> bool:
    """낮에 와도 바로 보내지 않고 다음 아침에 모아 보내는 메일인지."""
    kind = classify_app_review(sender, subject)
    return bool(kind) and kind[0] == BUNDLE


# ── 새벽에도 바로 알릴 급한 메일 ───────────────────────────
# 자정~오전 9시 30분에 온 알림은 아침에 모아 보낸다(app/services/bundle_service.py). 아래 종류만 기다리지 않고 바로 보낸다.
# 이미 '알림'으로 정해진 메일에만 쓰므로, 여기 걸린다고 무시되던 메일이 살아나지는 않는다.
# 놓치면 최대 9시간 반을 기다리게 되고, 잘못 걸리면 새벽에 한 번 울린다. 그래서 넓게 잡되 자주 오는 안내·제안만 뺀다.
_URGENT_KINDS = [
    # is_verification_code보다 넓다 — 그쪽을 넓히면 무시되던 메일까지 알림이 되므로, 새벽에 바로 보낼지만 여기서 본다
    ("인증번호", re.compile(
        r"\b(your|log-?in|sign-?in|access|one-?time|security)\b.{0,20}\b(code|passcode)( is)?\W{0,3}\d{4,8}\b|\b(log-?in|sign-?in|magic) link\b|\byour (log-?in|sign-?in|access) code\b"
        r"|(로그인|인증|접속)\s*(코드|링크)|일회용\s*(비밀번호|코드|암호)|이메일\s*인증을|\b(verify|confirm) your e-?mail\b|ワンタイム|認証(コード|番号)")),
    ("보안 경고", re.compile(
        r"\b(suspicious|unusual|irregular|unauthori[sz]ed|unrecogni[sz]ed)\b.{0,20}\b(log-?ins?|sign-?ins?|signed in|activit(y|ies)|access|transactions?|charges?)\b"
        r"|\bnew (log-?in|sign-?in)\b|\b(new|unknown|unrecognized) (trusted )?device\b.{0,20}\b(added|signed|logged|detected|log-?in|sign-?in)\b"
        r"|\b(accessed|signed in|logged in|log-?in|sign-?in) (from|on) (a |an )?(new|unknown|different|unrecogni[sz]ed)\b|\b(tried|attempt(ed|s)?) to (log|sign) ?in\b|\b(log-?in|sign-?in) attempts?\b"
        r"|security (alert|incident|breach|notice|warning)|data breach|\b(compromised|hacked)\b|\baccount\b.{0,20}\blocked\b"
        r"|\b(leaked|exposed)\b.{0,20}\b(keys?|secrets?|credentials?|tokens?|passwords?)\b|\b(keys?|secrets?|credentials?|tokens?|passwords?)\b.{0,30}\b(leaked|exposed)\b"
        r"|password (has been |was )?(changed|reset)\b|\breset your password\b"
        r"|(의심스러운|의심되는|수상한|비정상\s*적?인?|무단).{0,12}(로그인|접속|접근|활동|사용|결제|거래)|(새로운|새|낯선|다른|알\s*수\s*없는)\s*(환경|기기|장소|위치|지역|브라우저|pc).{0,12}(로그인|접속)"
        r"|(로그인|접속)\s*시도|(해외|타\s*지역)\S{0,2}\s*(ip\s*)?(에서\s*)?(로그인|접속)|(계정|아이디)\S{0,2}\s*(잠겼|잠김|잠금)"
        r"|(비밀번호|패스워드|암호)\S{0,2}\s*(재설정|초기화|변경\S{0,2}\s*(됨|되었|됐|완료|알림))|보안\s*(경고|알림|사고)"
        r"|(해킹|침해\s*사고|(정보|계정|비밀번호|키)\S{0,3}\s*유출)(?!\S{0,2}\s*(방지|예방|대비|교육|차단\s*솔루션))|(不正|不審)(な)?(アクセス|ログイン|利用)"
        r"|(새로|새|이상|처음\s*보는\s*기기(에서|로))\s*(로그인|접속)(?!\s*(화면|페이지|기능|방식|분석))|로그인\s*제한|보호\s*조치"
        r"|\bused to sign ?in\b|\bsuspicious sign in\b|\b(apple id|account|id)\b.{0,10}\bhas been locked\b|\bnew (public |ssh |api )?key was added\b"
        r"|(2단계|이중|2차)\s*인증\S{0,2}\s*(해제|비활성)|\b(two-factor|2-step|2fa)\b.{0,25}\b(disabled|turned off|removed)\b"
        r"|(악성\s*코드|랜섬웨어|바이러스|보안\s*위협)\S{0,2}\s*(감염|감지|발견|탐지)|\bmalware (detected|found)\b|(키|비밀번호|토큰)\S{0,2}\s*노출"
        r"|(新しい|別の)(デバイス|端末|環境).{0,6}ログイン|パスワード.{0,4}(変更され|再設定)|セキュリティ(警告|通知)")),
    ("결제 문제", re.compile(
        r"\b(payment|billing|charge|transaction|auto-?pay)( method)? (has |was |is |attempt )?(fail(ed|ure)|declined|unsuccessful|rejected|issue|problem|error|past due|overdue|expired)\b"
        r"|\bpayments?\b.{0,40}\b(was|were|is) (unsuccessful|declined|rejected)\b|\b(failed|declined|unsuccessful|overdue|past due) (payment|charge|invoice)\b|\b(invoice|account|balance|payment) is (now )?(past due|overdue)\b"
        r"|\b(problem|issue|trouble) with your (payment|billing|card)\b|\bcard (has been |has |was |is )?(declined|expired)\b|\b(update|verify) your (payment|billing|card)\b|\bpayment method\b.{0,20}\b(attention|update|invalid)\b"
        r"|(couldn['’]t|could not|unable to|failed to) (process|charge|collect|complete)\b.{0,20}\b(payment|card)\b|\bpayment (couldn['’]t|could not) be\b|\bsubscription\b.{0,20}\b(couldn['’]t|could not|failed to) (be )?renew"
        r"|(결제|출금|이체|송금|자동\s*납부|카드|청구|충전|지급)\s*(수단|정보|금액)?(에|이|가|을|를)?\s*(실패(?!율)|거절|거부|오류(?!율)|불가|보류|((승인|처리)(이|가|을|를)?\s*)?(되|하)지\s*(않|못))"
        r"|카드.{0,6}승인.{0,4}(거절|실패|되지)|해외\s*승인\s*(거절|실패)|미납|연체|(잔액|비즈머니|캐시|예치금)\S{0,2}\s*(부족|소진)"
        r"|(決済|お?支払い?).{0,8}(失敗|エラー|できません|できない|問題)|未払い"
        r"|\bpayments? (didn['’]t|did not) go through\b|\b(invoice|payment|account) (past due|overdue)\b|\b(credit )?balance is too low\b"
        r"|결제\S{0,2}\s*(정상적으로\s*)?(완료|처리)(되|하)지\s*(않|못)|카드\s*(유효\s*기간|유효기한)\S{0,2}\s*만료|(비즈머니|크레딧|잔액|캐시)\S{0,2}\s*(모두\s*)?소진")),
    ("긴급", re.compile(
        r"긴급(?!\s*(구좌|모집|특가|할인|세일)|하지\s*않)|(?<!non-)(?<!not )\burgent\b|\bemergency\b|\boutage\b|\bservice (disruption|interruption)\b|\bis (currently )?down\b|至急|緊急|障害(?!者)"
        r"|(?<!발달)(?<!지적)(?<!시각)(?<!청각)(?<!신체)(?<!지체)(?<!정신)(?<!중증)(?<!경증)(?<!수면)(?<!학습)(?<!공황)(?<!섭식)장애(?!인|물|아동|학생|등급|우\b|\s*인식)"
        r"|(서버|서비스|사이트|홈페이지)\s*(가|이|는|은)?\s*(다운(?!로드)|먹통)|접속\s*(불가|장애)"
        r"|(계정|서비스|액세스|이용|앱|사이트|광고|캠페인|판매|상품|스토어|상점|도메인|호스팅|페이지|정산|출금|지급)\S{0,3}\s*(이|가|은|는)?\s*(일시\s*)?(정지|중지|중단|차단|제한|비활성화|보류)(?!\s*(해제|하는|방법|사항))"
        r"|(도메인|인증서|ssl|호스팅|서버|라이선스)\S{0,3}\s*(이|가)?\s*만료\s*(됨|되었|됐)|\b(domain|certificate|hosting)\b.{0,30}\b(has |is )?expired\b"
        r"|\b(accounts?|access|services?|projects?|campaigns?|ads?|pages?|listings?|store|payouts?|subscription)\b.{0,25}\b(has|have|was|were|is|are|will) (been |be |now )?(suspended|disabled|deactivated|blocked|restricted|paused|terminated|removed|on hold)\b"
        r"|\b(account|service|ad) (suspended|suspension|disabled|restricted|deactivated)\b"
        r"|급합니다|급히|[\[(]\s*(급|시급)\s*[\])]|(광고|캠페인)\s*(게재|노출)\S{0,2}\s*(일시\s*)?(중지|중단)|\bads? (have|has) stopped\b|\bservices? (is )?down\b"
        r"|(사이트|홈페이지|서버|쇼핑몰)\S{0,2}\s*(접속\S{0,2}\s*|응답\S{0,2}\s*|안\s*)(안\s*(됩|돼|되)|되지\s*않|하지\s*않|열)|アカウント.{0,3}停止|サーバー?\s*ダウン")),
]


def urgent_kind(sender: Optional[str], subject: Optional[str]) -> Optional[str]:
    """아침까지 기다리지 않고 바로 알려야 하는 종류의 이름. 급하지 않으면 None."""
    if app_review_kind(sender, subject):
        return None  # 앱 심사 결과는 아침에 봐도 된다 (제목에 들어간 앱 이름이 아래 낱말과 겹칠 수도 있다)
    if is_verification_code(subject):
        return "인증번호"
    if is_ad_labeled(subject):
        return None
    s = normalize_text(subject)
    return next((name for name, pattern in _URGENT_KINDS if pattern.search(s)), None)
