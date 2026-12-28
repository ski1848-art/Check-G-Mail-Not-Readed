"""
Learning Store Service - Firestore 기반 학습 데이터 저장소

이 모듈은 Implicit Feedback 기반 자동학습을 위해:
1. 메일 이벤트 스냅샷 저장 (email_events)
2. 사용자 행동 로그 저장 (engagement_events)
3. 조직/개인 Prior 계산 및 저장 (priors_org, priors_user)

Firestore 장애 시에도 메인 알림 파이프라인은 계속 동작해야 함.
모든 Firestore 작업은 try/except로 감싸고 warning 로그만 남김.
"""

import hashlib
from datetime import datetime, timedelta, timezone
import re
import unicodedata
from google.api_core.exceptions import AlreadyExists, FailedPrecondition
from typing import Optional, Dict, Any, Tuple, List
from app.config import Config
from app.core.business_mail import NOTIFY, UNKNOWN_REVIEW, app_review_kind, is_ad_labeled
from app.services.settings_store import QUICK
from app.utils.logger import get_logger

logger = get_logger("learning_store")

# Firestore 클라이언트 (lazy initialization)
_firestore_client = None


def _get_firestore_client():
    """
    Firestore 클라이언트를 lazy하게 초기화.
    LEARNING_ENABLED=false이거나 Firestore 사용 불가 시 None 반환.
    """
    global _firestore_client
    
    if not Config.LEARNING_ENABLED:
        return None
    
    if _firestore_client is not None:
        return _firestore_client
    
    try:
        from google.cloud import firestore
        import google.auth
        from google.oauth2 import service_account
        import os
        import json
        
        project_id = Config.FIRESTORE_PROJECT_ID or None
        
        # GOOGLE_APPLICATION_CREDENTIALS가 JSON 문자열인 경우 직접 파싱
        creds_env = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
        
        if creds_env and creds_env.startswith('{'):
            try:
                creds_info = json.loads(creds_env)
                credentials = service_account.Credentials.from_service_account_info(creds_info)
                logger.info("Initialized Firestore with JSON credentials from environment")
            except Exception as e:
                logger.warning(f"Failed to parse GOOGLE_APPLICATION_CREDENTIALS as JSON: {e}")
                credentials, project = google.auth.default()
        else:
            credentials, project = google.auth.default()
        
        _firestore_client = firestore.Client(project=project_id, credentials=credentials)
        logger.info(f"Firestore client initialized for learning_store (project: {project_id or 'default'})")
        return _firestore_client
    except Exception as e:
        logger.warning(f"Failed to initialize Firestore client for learning_store: {e}")
        return None


# =============================================
# Collection Names
# =============================================
COLLECTION_EMAIL_EVENTS = "email_events"


def email_event_doc_id(email_id: str) -> str:
    """메일 고유번호(Message-ID)를 email_events 문서 이름으로 쓸 수 있게 바꾼다.

    Firestore 문서 이름에는 '/'를 쓸 수 없고('.', '..', '__…__', 1500바이트 초과도 불가),
    빗금이 홀수 개면 예외가 나서 해당 메일이 매 배치 '처리 보류'로 영구 누락됐다(2026-11-29 점검 ④).
    - 쓸 수 있는 번호는 그대로 둔다 → 기존 기록·관리자 화면 링크와 호환.
    - 못 쓰는 번호만 'mid_' + SHA-256 앞 40자로 바꾼다. 결과 자체는 다시 넣어도 그대로다.
    """
    eid = email_id or ""
    if (
        eid
        and "/" not in eid
        and eid not in (".", "..")
        and not (eid.startswith("__") and eid.endswith("__"))
        and len(eid.encode("utf-8")) <= 1500
    ):
        return eid
    return "mid_" + hashlib.sha256(eid.encode("utf-8")).hexdigest()[:40]
COLLECTION_ENGAGEMENT_EVENTS = "engagement_events"
COLLECTION_PRIORS_ORG = "priors_org"
COLLECTION_PRIORS_USER = "priors_user"
COLLECTION_USER_FEEDBACK = "user_feedback"


# =============================================
# User Explicit Feedback (사용자 명시적 피드백)
# =============================================

# 유형 패턴 추출 시 제목 길이 상한 (정규식 지연 방어)
_SUBJECT_MAX_LEN_FOR_PATTERN = 1000


def extract_email_type_pattern(subject: Optional[str]) -> str:
    """
    메일 제목에서 "유형 패턴"을 추출.
    변동되는 부분(이름, 도메인명 등)을 제거하고 핵심 유형만 남김.
    
    예시:
    - "[그리팅] 김한지 님이 ... 지원했습니다" → "[그리팅] 채용 지원 알림"
    - "[NHN Domain] whatsell.co.kr 도메인명 기간연장 안내" → "[NHN Domain] 도메인 기간연장 안내"
    - "Re: 회의 일정 조율" → "Re: 회의 관련"
    """
    if not subject:
        return "일반 메일"

    # 알려진 유형 정규식(.*A.*B.* 꼴)은 제목 길이의 세제곱으로 느려지므로 상한을 둔다.
    # (실측: 10,000자 악성 제목 3.9초 → 1,000자 0.004초. 정상 제목은 영향 없음)
    original = subject.strip()[:_SUBJECT_MAX_LEN_FOR_PATTERN]
    
    # 1. 접두사 추출 (예: [그리팅], [NHN Domain], Re:, Fwd:)
    prefix_match = re.match(r'^(\[.+?\]|Re:|RE:|Fwd:|FW:)\s*', original)
    prefix = prefix_match.group(1) if prefix_match else ""
    rest = original[len(prefix_match.group(0)):] if prefix_match else original
    
    # 1-b. 채용 플랫폼(잡코리아, 사람인 등)의 bracket prefix 정규화
    #   [임원비서_지원안내], [경영진비서_지원안내] → 직무명이 매번 달라지므로 통합
    if re.match(r'^\[.+?_(지원안내|추천인재|면접안내|채용)\]', original):
        prefix = ""  # 변동되는 bracket prefix 제거 → 동일 유형으로 매칭
        rest = re.sub(r'^\[.+?\]\s*', '', original)

    # 2. 알려진 패턴 매칭 (우선순위 높음)
    patterns = [
        # 채용 플랫폼 관련 (잡코리아, 사람인, 그리팅 등)
        (r'.*님이.*지원.*', '채용 지원 알림'),
        (r'.*지원.*공고.*', '채용 지원 알림'),
        (r'.*공고에\s*지원.*', '채용 지원 알림'),
        (r'.*추천.*인재.*', '추천 인재 알림'),
        (r'.*면접.*일정.*', '면접 일정 안내'),
        (r'.*채용.*마감.*', '채용 마감 안내'),
        
        # 도메인/호스팅 관련
        (r'.*도메인.*기간.*연장.*', '도메인 기간연장 안내'),
        (r'.*도메인.*만료.*', '도메인 만료 안내'),
        (r'.*호스팅.*연장.*', '호스팅 연장 안내'),
        
        # 결제/정산 관련
        (r'.*결제.*실패.*', '결제 실패 안내'),
        (r'.*결제.*완료.*', '결제 완료 안내'),
        (r'.*정산.*신청.*', '정산 신청'),
        (r'.*청구서.*', '청구서'),
        (r'.*인보이스.*', '인보이스'),
        
        # 알림/리포트
        (r'.*일일.*리포트.*', '일일 리포트'),
        (r'.*주간.*리포트.*', '주간 리포트'),
        (r'.*월간.*리포트.*', '월간 리포트'),
        (r'.*알림.*설정.*', '알림 설정'),
        
        # 뉴스레터/마케팅
        (r'.*뉴스레터.*', '뉴스레터'),
        (r'.*newsletter.*', '뉴스레터'),
        (r'.*프로모션.*', '프로모션'),
        (r'.*할인.*', '프로모션'),
    ]
    
    rest_lower = rest.lower()
    for pattern, label in patterns:
        if re.match(pattern, rest_lower, re.IGNORECASE):
            return f"{prefix} {label}".strip() if prefix else label
    
    # 3. 동적 부분 제거 (이름, 도메인, 숫자 등)
    # 한글 이름 패턴 (2-4글자)
    cleaned = re.sub(r'[가-힣]{2,4}\s*님', '*님', rest)
    # 도메인 패턴
    cleaned = re.sub(r'[a-zA-Z0-9-]+\.(co\.kr|com|net|org|kr|biz)', '*', cleaned)
    # 날짜 패턴
    cleaned = re.sub(r'\d{4}[-/]\d{2}[-/]\d{2}', '*', cleaned)
    cleaned = re.sub(r'\d{1,2}월\s*\d{1,2}일', '*', cleaned)
    # 숫자 (금액, ID 등)
    cleaned = re.sub(r'\d{3,}', '*', cleaned)
    # 연속 공백 정리
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    
    # 4. 너무 길면 앞부분만
    if len(cleaned) > 30:
        cleaned = cleaned[:30] + "..."
    
    result = f"{prefix} {cleaned}".strip() if prefix else cleaned
    return result if result else "일반 메일"


def save_user_silent_preference(user_id: str, sender: str, subject: Optional[str] = None, keep_notify: bool = True) -> bool:
    """
    사용자가 특정 발신자의 특정 유형 메일을 '알림 불필요'로 지정했음을 저장.
    subject에서 유형 패턴을 추출하여 저장.
    keep_notify: 관리자의 '앞으로도 받기' 지정을 기억해 두었다가 차단을 풀 때 되돌릴지.
                 관리자가 직접 차단할 때는 False — 잘못 누른 '받기'를 바로잡는 것이라 되살아나면 안 된다.
    """
    return _save_user_preference(user_id, sender, subject, "silent", keep_notify)


def save_user_notify_preferences(user_ids: List[str], sender: str, subject: Optional[str] = None) -> bool:
    """
    관리자가 [알림 전송]으로 '앞으로도 받기'를 지정했음을 여러 직원에게 한 번에 저장.
    일부 직원만 저장되는 일이 없도록 전부 저장되거나 전부 취소된다.
    문서 이름이 차단과 같아서(사용자+발신자+유형) 같은 유형의 기존 차단은 이 저장으로 풀리고,
    나중에 직원이 [이런 알림 차단]을 누르면 반대로 차단이 이 지정을 덮어쓴다.
    """
    db = _get_firestore_client()
    if db is None:
        return False
    try:
        batch = db.batch()
        for user_id in user_ids:
            batch.set(*_preference_doc(db, user_id, sender, subject, "notify"))
        batch.commit()
        logger.info(f"Saved user preference: {user_ids} want notify for {sender}")
        return True
    except Exception as e:
        logger.warning(f"Failed to save notify preferences: {e}")
        return False


def _preference_ref(db, user_id: str, sender: str, subject: Optional[str]):
    """사용자+발신자+유형마다 하나인 지정 문서. (문서 위치, 유형)

    앱 심사 메일은 유형(제목 앞 30자)이 모두 같으므로, 바로 알리는 종류는 종류 이름을 붙여 따로 둔다.
    한 문서를 같이 쓰면 '출시 대기'를 차단하는 순간 먼저 해 둔 '진행 소식' 차단이 풀린다.
    """
    import hashlib
    type_pattern = extract_email_type_pattern(subject)

    def ref(kind: str = ""):
        doc_id = hashlib.sha256(f"{user_id}_{sender}_{type_pattern}{kind}".encode()).hexdigest()[:32]
        return db.collection(COLLECTION_USER_FEEDBACK).document(doc_id)

    review = app_review_kind(sender, subject)
    if review and review[0] == NOTIFY:
        # 예전에 저장한 같은 종류의 지정이 있으면 그 문서를 그대로 쓴다 (그래야 예전 차단도 풀 수 있다)
        original = _pref_data(ref()).get("original_subject")
        if not original or app_review_kind(sender, original) != review:
            return ref(f"_{review[1]}"), type_pattern
    return ref(), type_pattern


def _pref_data(doc_ref) -> Dict[str, Any]:
    data = doc_ref.get().to_dict()
    return data if isinstance(data, dict) else {}


def _preference_doc(db, user_id: str, sender: str, subject: Optional[str], preference: str, keep_notify: bool = False):
    """
    저장할 (문서 위치, 내용).

    created_at은 마지막으로 누른 때, notify_since는 '앞으로도 받기'가 처음 지정된 때다.
    차단 문서에 notify_since가 있으면 '받기'를 덮어쓴 차단이라는 표시이고, 차단을 풀 때 그 지정으로 되돌린다.
    """
    doc_ref, type_pattern = _preference_ref(db, user_id, sender, subject)
    now = datetime.utcnow().isoformat()
    doc_data = {
        "user_id": user_id,
        "sender": sender,
        "subject_pattern": type_pattern,  # 추출된 유형 패턴
        "original_subject": subject[:200] if subject else None,  # 원본 제목 (나쁜 소식·광고 표시 비교에 사용)
        "preference": preference,
        "created_at": now,
    }
    previous = _pref_data(doc_ref) if preference == "notify" or keep_notify else {}
    since = previous.get("notify_since") or previous.get("created_at") or now
    if preference == "notify":
        # 이미 '받기'였으면 처음 지정한 때를 유지한다 (다시 눌렀다고 그 전에 온 메일을 놓치지 않게)
        doc_data["notify_since"] = since if previous.get("preference") == "notify" else now
    elif previous.get("preference") == "notify" or previous.get("notify_since"):
        doc_data["notify_since"] = since
    return doc_ref, doc_data


def _save_user_preference(user_id: str, sender: str, subject: Optional[str], preference: str, keep_notify: bool = False) -> bool:
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_ref, doc_data = _preference_doc(db, user_id, sender, subject, preference, keep_notify)
        doc_ref.set(doc_data)
        logger.info(f"Saved user preference: {user_id} wants {preference} for {sender} (type: {doc_data['subject_pattern']})")
        return True
    except Exception as e:
        logger.warning(f"Failed to save user preference: {e}")
        return False


def delete_user_silent_preference(user_id: str, sender: str, subject: Optional[str] = None) -> bool:
    """
    사용자가 이전에 차단했던 선호도를 해제 (알림 다시 받기).
    subject에서 유형 패턴을 추출하여 매칭.
    관리자의 '앞으로도 받기' 지정은 지우지 않는다 — 지우면 '다시 받기'를 눌렀는데 오히려 알림이 끊긴다.
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_ref, type_pattern = _preference_ref(db, user_id, sender, subject)
        current = _pref_data(doc_ref)
        if current.get("preference") == "notify":
            return True
        if current.get("notify_since"):
            doc_ref.set({**current, "preference": "notify", "created_at": datetime.utcnow().isoformat()})
        else:
            doc_ref.delete()
        logger.info(f"Deleted user preference (Undo Silent): {user_id} now accepts {sender} (type: {type_pattern})")
        return True
    except Exception as e:
        logger.warning(f"Failed to delete user preference: {e}")
        return False


def made_before(pref: Dict[str, Any], saved_at: Any) -> bool:
    """
    지정이 그 시각(메일 기록이 저장된 때)보다 먼저 있었는지. 시각이 없거나 읽을 수 없으면 먼저로 본다.
    '받기'는 처음 지정한 때(notify_since)로 본다 — 직원이 잠깐 차단했다 풀어도 그 사이 온 메일을 놓치지 않게.
    """
    def utc(t: datetime) -> datetime:
        return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
    try:
        made_at = pref["created_at"]
        if pref.get("preference") == "notify":
            made_at = pref.get("notify_since") or made_at
        made_at = datetime.fromisoformat(made_at.replace("Z", "+00:00"))
        return utc(made_at) <= utc(saved_at)
    except (KeyError, TypeError, ValueError, AttributeError):
        return True


def get_user_preferences(user_id: str) -> List[Dict[str, Any]]:
    """
    특정 사용자가 지정한 유형 전체 조회 (차단 "silent" + 앞으로도 받기 "notify").
    조회가 실패하면 예외를 올린다 — 빈 목록으로 넘기면 끈 알림이 가거나, 받기로 한 메일이 '무시'로 굳는다.
    """
    db = _get_firestore_client()
    if db is None:
        if Config.LEARNING_ENABLED:
            raise RuntimeError("저장소에 연결하지 못해 직원별 지정을 읽을 수 없음 (저장소 없이 돌리려면 LEARNING_ENABLED=false)")
        return []
    
    docs = db.collection(COLLECTION_USER_FEEDBACK).where("user_id", "==", user_id).stream(**QUICK)
    return [doc.to_dict() for doc in docs]


# ── 차단 유형 매칭 보조 ─────────────────────────────────────────────
# 발신자는 get_user_decision에서 이미 '정확히' 비교하므로, 제목 유형끼리 비교할 때
# 브랜드 접두어([NHN Domain] 등)·와일드카드(*)·형식어(안내/알림/입니다 등)·날짜/번호·
# 영어 관사·전치사 같은 토큰은 "같은 유형"의 근거가 되지 못한다. 이런 토큰을 겹침 계산에
# 넣으면 같은 발신자의 다른 종류 메일(예: 기간연장 안내 ↔ 인증번호 안내)까지 차단된다.
_SILENCE_GENERIC_TOKENS = frozenset({
    # 한국어 형식어
    "안내", "알림", "입니다", "드립니다", "합니다", "메일", "고객님", "귀하", "관련",
    "님", "님이", "님께", "일반",
    # 영어 관사·전치사·대명사·조동사 (뜻을 가르지 못하는 단어)
    "re", "fwd", "fw", "a", "an", "the", "to", "of", "in", "on", "for", "and", "or",
    "is", "are", "was", "were", "be", "been", "your", "you", "we", "our", "us",
    "this", "that", "it", "its", "with", "from", "by", "at", "as", "has", "have", "had",
    # 달·요일 이름 ('11월'은 숫자라 이미 버려진다) — 달만 바뀐 정기 메일은 같은 유형
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep",
    "sept", "oct", "nov", "dec", "monday", "tuesday", "wednesday", "thursday", "friday",
    "saturday", "sunday", "mon", "tue", "wed", "thu", "fri", "sat", "sun",
    "월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일",
})
# 뜻을 뒤집거나 위험도를 바꾸는 단어 — 두 패턴 중 한쪽에만 있으면 겹침 수와 무관하게 다른 유형.
# (예: 결제 완료 ↔ 결제 취소, 주문 취소 ↔ 주문 취소 거절, payment received ↔ payment not received)
_SILENCE_POLARITY_TOKENS = frozenset({
    "취소", "완료", "실패", "성공", "승인", "거절", "반려", "접수", "요청", "시작", "종료", "해제", "만료", "삭제", "연장", "등록",
    "환불", "중단", "복구", "정지", "해지", "오류", "장애", "긴급", "불가", "연체", "경고",
    "not", "no", "never", "failed", "failure", "error", "success", "successful",
    "cancelled", "canceled", "declined", "rejected", "approved", "locked", "unlocked",
    "expired", "deleted", "renewed", "refund", "refunded", "urgent", "unable",
    "suspended", "warning",
})
_SILENCE_MAX_PATTERN_LEN = 500                                   # 방어용 입력 길이 상한
_SILENCE_BRACKET_RE = re.compile(r"\[([^\]]*)\]")               # [접두어] 묶음
_SILENCE_DOTTED_RE = re.compile(r"[\w-]+(?:\.[\w-]+)+")          # 도메인·주소·점 찍힌 버전/날짜 → 변수
_SILENCE_TOKEN_RE = re.compile(r"[a-z0-9]+|[^\W\da-z_]+")        # 라틴 글자·숫자 묶음 | 그 외 글자(한글 등) 묶음
# 형식어 꼬리 (발급안내 → 발급, 반려되었습니다 → 반려)
_SILENCE_SUFFIX_RE = re.compile(
    r"(되었습니다|되었어요|됐습니다|됐어요|되었음|하였습니다|했습니다|했어요|입니다|드립니다|합니다|안내)+$")
_SILENCE_PARTICLE_RE = re.compile(r"(으로|이|가|은|는|을|를|로|의)$")


def _silence_tokens(text: str) -> set:
    """문장 조각에서 의미 키워드 집합을 뽑는다 (대괄호 처리는 _silence_split 에서)."""
    text = _SILENCE_DOTTED_RE.sub(" ", text.lower())
    keywords = set()
    for tok in _SILENCE_TOKEN_RE.findall(text):
        t = _SILENCE_SUFFIX_RE.sub("", tok)
        # 한 글자(년/월/일·조사), 숫자만 있는 토큰(날짜·금액·번호), 형식어는 변수로 보고 버린다.
        # 'S3'·'2FA'·'10월'처럼 글자와 숫자가 섞인 토큰은 구분어일 수 있어 남긴다.
        if len(t) <= 1 or t.isdigit() or t in _SILENCE_GENERIC_TOKENS:
            continue
        # '반려가'·'실패로'처럼 조사가 붙어도 뜻을 뒤집는 단어로 알아본다
        base = _SILENCE_PARTICLE_RE.sub("", t)
        keywords.add(base if base in _SILENCE_POLARITY_TOKENS else t)
    return keywords


def _silence_polarity(keywords: set) -> set:
    """키워드 묶음에서 뜻을 가르는 단어만 뽑는다. '서명완료'처럼 다른 말에 붙은 것도 알아보되,
    '미승인'·'불승인'처럼 앞 글자가 뜻을 뒤집는 말은 통째로 다른 단어로 본다."""
    found = set()
    for kw in keywords:
        for p in _SILENCE_POLARITY_TOKENS:
            if kw == p:
                found.add(p)
            elif not p.isascii() and kw.endswith(p) and not kw.endswith("예정지"):  # 예정지(장소)는 정지가 아니다
                found.add(kw if kw[:-len(p)] in ("미", "불", "비") else p)
    return found


def _silence_split(pattern: Optional[str]) -> Tuple[set, set]:
    """패턴을 (대괄호 안 키워드, 대괄호 밖 키워드)로 나눈다. 문자열이 아니면 빈 집합."""
    if not isinstance(pattern, str) or not pattern:
        return set(), set()
    pattern = pattern[:_SILENCE_MAX_PATTERN_LEN]
    bracket = set()
    for inner in _SILENCE_BRACKET_RE.findall(pattern):
        bracket |= _silence_tokens(inner)
    body = _silence_tokens(_SILENCE_BRACKET_RE.sub(" ", pattern))
    return bracket, body


def _silence_keywords(pattern: Optional[str]) -> set:
    """대괄호 접두어를 뺀 의미 키워드 (단독 확인·테스트용)."""
    return _silence_split(pattern)[1]


def _silence_patterns_match(pref_pattern: Optional[str], current_pattern: Optional[str]) -> bool:
    """차단 규칙 패턴(pref)이 현재 메일 패턴(current)과 같은 유형인지 판단. (비대칭)

    1. 뜻을 뒤집는 단어(_SILENCE_POLARITY_TOKENS)가 한쪽에만 있으면 다른 유형
    2. 대괄호 접두어: 양쪽에 있으면 공통 부분(브랜드)은 버리고 다른 부분만 키워드로 친다.
       한쪽에만 있으면 비교할 수 없으므로 버린다.
    3. 규칙 키워드가 1개면 완전히 같아야, 2개면 둘 다 메일에 있어야,
       3개 이상이면 3개 이상 겹쳐야 같은 유형 (은행명·달·도메인명처럼 변수 한두 개가 다른
       긴 제목은 같은 유형으로, 한 단어가 뜻을 가르는 짧은 제목은 다른 유형으로)
    의미 키워드가 한쪽이라도 없으면 완전 일치 외에는 매칭하지 않는다.
    """
    pref_bracket, pref_kw = _silence_split(pref_pattern)
    cur_bracket, cur_kw = _silence_split(current_pattern)

    if _silence_polarity(pref_bracket | pref_kw) != _silence_polarity(cur_bracket | cur_kw):
        return False

    if pref_bracket and cur_bracket:
        shared = pref_bracket & cur_bracket
        pref_kw = pref_kw | (pref_bracket - shared)
        cur_kw = cur_kw | (cur_bracket - shared)

    if not pref_kw or not cur_kw:
        return False
    if len(pref_kw) == 1:
        return pref_kw == cur_kw
    if len(pref_kw) == 2:
        return pref_kw <= cur_kw
    return len(pref_kw & cur_kw) >= 3


# 유형 이름은 30자에서 잘리거나 '정산 신청'처럼 한 이름으로 묶여 결과가 가려진다. 그래서 '나쁜 소식'을
# 뜻하는 말은 자르기 전 제목에서 어미와 상관없이('반려됨'·'반려처리'·'않았습니다') 따로 찾는다.
# '정지·중지·오류·연체'는 '정지훈님', '행정지원', '집중지원', '자연체험'에도 들어 있어 뒤에 오는 말까지 본다.
_BAD_NEWS_RE = re.compile(
    r"반려(?!견|묘|동물|생활|식물)|거절|거부|보류|실패(?!키지)|취소|불가(?!피|리)|미납|미승인|불승인|미통과|부적격|기각|독촉|않"
    r"|(?:(?<!예)정지|중지|오류|연체)(?=[^가-힣]|$|[되된될됩됨됐돼하합했함가를로입중]|안내|예정|처리|통보|조치|상태|발생|알림|기간)"
    r"|연체(?=료|금|이자)|오류(?=보고|내역|율)"
    r"|장애(?!인|\s*인식)"
    r"|denied|declined|reject|fail|paused|overdue|unpaid|suspend|cancel|\bnot\b")


def _bad_news(subject: Any) -> set:
    # 저장된 원제목이 200자에서 잘려 있으므로 같은 길이로 맞춰 비교한다
    return set(_BAD_NEWS_RE.findall(_nfc(subject[:200]).lower())) if isinstance(subject, str) else set()


def _nfc(text: Any) -> Any:
    """화면에는 같아 보이지만 글자가 풀려(NFD) 저장된 한글을 합쳐서 비교하기 위한 변환."""
    return unicodedata.normalize("NFC", text) if isinstance(text, str) else text


def muted_patterns_for_ai(prefs_by_user: Dict[str, List[Dict[str, Any]]], sender: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    AI 판단에 참고로 보여줄 직원별 차단 목록 — 지금 온 메일과 '같은 발신자'의 차단은 뺀다.

    같은 발신자의 차단이 보이면 AI가 메일 자체를 '안 중요함'으로 판단해 차단하지 않은 동료까지 못 받았다
    (30일 기록에서 110통이 그 이유로 무시됨). 그 차단은 get_user_decision이 본인에게만 적용한다.
    반대로 목록을 통째로 빼면 다른 업무 메일의 판단이 엄격해져 알림이 줄어든다(실측 80통 중 6통) → 나머지는 유지.
    """
    current = (sender or "").lower().strip()
    result = {}
    for uid, prefs in prefs_by_user.items():
        shown = [p for p in prefs if p.get("preference") == "silent" and str(p.get("sender") or "").lower().strip() != current]
        if shown:
            result[uid] = shown
    return result


def get_user_decision(user_id: str, sender: str, subject: str, prefs: Optional[List[Dict[str, Any]]] = None) -> Optional[str]:
    """
    이 사용자가 이런 메일을 어떻게 하라고 지정했는지 규칙으로 판단 (LLM에 의존하지 않음).

    같은 발신자(대소문자 무시)의 지정만 보고, 다음 순서로 정한다:
      1. 유형이 완전히 같은 지정이 있으면 따른다 (여러 개면 가장 나중에 누른 것)
      2. 의미 키워드로 같은 유형이면 차단 → 앞으로도 받기 순 (_silence_patterns_match)
    예외:
      - 차단할 때 본 제목에는 없던 '나쁜 소식'(반려·실패·취소 등)이 지금 제목에 있으면 그 차단은 적용하지 않는다
      - '(광고)' 표시 메일에는, 광고 표시가 없던 메일로 지정한 '앞으로도 받기'를 적용하지 않는다
      - 앱 심사 메일은 앱 이름·상태가 잘려 유형이 모두 같아지므로, 지정한 메일과 지금 메일 중 하나라도
        바로 알리는 종류(출시 승인 대기·앱 파일 문제 등)이면 종류가 같을 때만 적용한다
    지정 하나가 깨진 데이터여도 그것만 건너뛰고(알림 쪽으로 실패) 나머지는 계속 본다.
    prefs를 넘기면 저장소를 다시 읽지 않는다.

    Returns:
        "silent": 이 사용자에게 보내지 않는다 (직원이 차단)
        "notify": 앞으로도 받기로 지정한 유형 (관리자가 [알림 전송])
        None: 지정 없음
    """
    if prefs is None:
        prefs = get_user_preferences(user_id)
    if not prefs:
        return None

    # 저장된 유형은 '저장 당시 글자 형태' 그대로 추출한 것이라, 원래 형태와 합친 형태를 모두 비교한다
    current_patterns = {_nfc(extract_email_type_pattern(s)) for s in (subject, _nfc(subject))}
    current_sender = (sender or "").lower().strip()

    bad_news, ad_labeled = _bad_news(subject), is_ad_labeled(subject)
    review = app_review_kind(sender, subject)

    exact, similar = [], set()
    for pref in prefs:
        try:
            if (pref.get("sender") or "").lower().strip() != current_sender:
                continue
            preference = pref.get("preference")
            pref_pattern = _nfc(pref.get("subject_pattern"))
            # 유형이 비어 있는 옛 데이터는 건너뛴다 (적용하면 그 발신자의 모든 메일이 막힘)
            if preference not in ("silent", "notify") or not pref_pattern:
                continue
            original = pref.get("original_subject")
            if preference == "silent" and original and bad_news - _bad_news(original):
                continue
            if preference == "notify" and ad_labeled and not is_ad_labeled(original):
                continue
            was = app_review_kind(sender, original or pref.get("subject_pattern")) if review else None
            if was == UNKNOWN_REVIEW and not original:
                was = None  # 예전 형식은 제목이 잘려 있어 종류를 알 수 없다
            if was and was != review and NOTIFY in (was[0], review[0]):
                continue
            if pref_pattern in current_patterns:
                exact.append((str(pref.get("created_at") or ""), preference == "silent", preference))
                continue
            # 예: "도메인 기간연장 안내" vs "[NHN Domain] 도메인 기간연장 안내" → 같은 유형
            #     "[NHN Domain] 도메인 기간연장 안내" vs "[NHN Domain] * 메일 인증번호 안내" → 다른 유형
            if any(_silence_patterns_match(pref_pattern, c) for c in current_patterns):
                similar.add(preference)
        except Exception as e:
            logger.warning(f"[PREF] User {user_id}: skipping malformed preference {pref!r}: {e}")
            continue

    if exact:
        preference = max(exact)[2]
        logger.info(f"[PREF] User {user_id}: {preference} — exact type for {sender}")
        return preference
    for preference in ("silent", "notify"):
        if preference in similar:
            logger.info(f"[PREF] User {user_id}: {preference} — similar type for {sender}")
            return preference
    return None


# 저장소에 적지 못한 판단 결과 {email_id: 내용}. 이 서버가 기억해 두지 않으면 5분마다 같은 메일을 AI가 다시 판단한다
_unsaved_events: Dict[str, Dict[str, Any]] = {}
MAX_UNSAVED_EVENTS = 1000


def _storable(value: Any) -> Any:
    """저장소가 거절하는 깨진 글자(반쪽짜리 이모지)를 뺀다. 한 글자 때문에 기록 전체가 저장되지 않으면 안 된다."""
    if isinstance(value, str):
        return value.encode("utf-8", "ignore").decode("utf-8")
    return [_storable(v) for v in value] if isinstance(value, list) else value


def _forget(email_id: str, data: Dict[str, Any]) -> None:
    """적은 판단만 기억에서 뺀다. 적는 사이에 다른 쪽이 새로 기억시킨 판단은 그대로 둔다."""
    if _unsaved_events.get(email_id) is data:
        _unsaved_events.pop(email_id, None)


def _same_or_newer(saved: Dict[str, Any], remembered: Dict[str, Any]) -> bool:
    """저장된 기록이 기억한 판단과 같거나 더 나중 것인지. 다시 판단한 메일은 예전 기록이 그대로 남아 있을 수 있다."""
    def utc(t: datetime) -> datetime:
        return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
    try:
        return utc(saved["created_at"]) >= utc(remembered["created_at"])
    except (KeyError, TypeError, AttributeError):
        return False


def save_email_event_snapshot(
    email_id: str,
    subject: str,
    from_email: str,
    from_domain: str,
    to_email: str,
    timestamp: datetime,
    rule_decision: Optional[str],  # RULE_CRITICAL, RULE_IGNORE, UNDECIDED
    llm_score_raw: Optional[float],
    llm_category_raw: Optional[str],
    llm_score_adjusted: Optional[float],
    prior_used: Optional[str],  # org, user, none
    prior_value: Optional[float],
    alpha_used: Optional[float],
    final_category: str,
    slack_targets: List[str],
    reason: Optional[str] = None,  # AI 판별 사유
    summary: Optional[str] = None,  # AI 핵심 요약
    thread_id: Optional[str] = None,
    canonical_message_id: Optional[str] = None,
    # 토큰 사용량 (비용 추적용)
    llm_input_tokens: Optional[int] = None,
    llm_output_tokens: Optional[int] = None,
    llm_cache_read_tokens: Optional[int] = None,
    llm_cache_write_tokens: Optional[int] = None,
    muted_only: bool = False,
    bundled: bool = False,
    sent_at_once: bool = False,
    todo: Optional[str] = None,
    attachments: Optional[List[str]] = None,
) -> bool:
    """
    메일 처리 결과를 Firestore에 스냅샷으로 저장.
    muted_only: 받는 사람이 모두 직접 차단한 유형이라 중요도를 판단하지 않고 '무시'로 적은 기록
    bundled: 바로 보내지 않고 아침에 모아 보내는 메일 (새벽 알림, 앱 심사 진행 소식)
    sent_at_once: 모아 보내는 메일이지만 받는 사람 모두 '앞으로도 받기'라 바로 보낸 기록 (관리자 화면 표시용)
    todo, attachments: 할 일 한 줄과 첨부파일 이름 (나중에 다시 보내는 카드에도 똑같이 나오게)
    
    Returns:
        bool: 저장 성공 여부
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_ref = db.collection(COLLECTION_EMAIL_EVENTS).document(email_event_doc_id(email_id))
        doc_data = {
            "email_id": email_id,
            "thread_id": thread_id,
            "canonical_message_id": canonical_message_id,
            "subject": subject[:200] if subject else None,  # 제목만 저장 (본문 X)
            "from_email": from_email,
            "from_domain": from_domain,
            "to_email": to_email,
            "timestamp": timestamp,
            "rule_decision": rule_decision,
            "llm_score_raw": llm_score_raw,
            "llm_category_raw": llm_category_raw,
            "llm_score_adjusted": llm_score_adjusted,
            "prior_used": prior_used,
            "prior_value": prior_value,
            "alpha_used": alpha_used,
            "final_category": final_category,
            "slack_targets": slack_targets,
            "reason": reason,  # AI 판별 사유
            "summary": summary,  # AI 핵심 요약
            "created_at": datetime.utcnow(),
            # 토큰 사용량 (비용 추적용)
            "llm_input_tokens": llm_input_tokens,
            "llm_output_tokens": llm_output_tokens,
            "llm_cache_read_tokens": llm_cache_read_tokens,
            "llm_cache_write_tokens": llm_cache_write_tokens,
        }
        if muted_only:
            doc_data["muted_only"] = True
        if bundled:
            doc_data["bundled"] = True
        if sent_at_once:
            doc_data["sent_at_once"] = True
        if todo:
            doc_data["todo"] = todo
        if attachments:
            doc_data["attachments"] = [name[:200] for name in attachments[:20]]
        doc_data = {k: _storable(v) for k, v in doc_data.items()}
        while len(_unsaved_events) >= MAX_UNSAVED_EVENTS:
            _unsaved_events.pop(next(iter(_unsaved_events)), None)
        _unsaved_events[email_id] = doc_data
        doc_ref.set(doc_data, **QUICK)
        _forget(email_id, doc_data)
        logger.debug(f"Saved email event snapshot: {email_id}")
        return True
    except Exception as e:
        logger.warning(f"Failed to save email event snapshot {email_id}: {e}")
        return False


COLLECTION_AI_FAILURE_RETRIES = "ai_failure_retries"


def increment_ai_failure_count(email_id: str) -> Optional[int]:
    """AI 판단 실패 횟수를 Firestore에 1 올리고 누적값을 돌려준다(실패 시에만 호출).
    Firestore를 못 쓰면 None (호출자는 메모리 횟수만 사용)."""
    db = _get_firestore_client()
    if db is None:
        return None
    try:
        from google.cloud import firestore
        now = datetime.utcnow()
        ref = db.collection(COLLECTION_AI_FAILURE_RETRIES).document(email_event_doc_id(email_id))
        ref.set({
            "email_id": email_id,
            "count": firestore.Increment(1),
            "updated_at": now,
            "expire_at": now + timedelta(days=2),  # TTL 정책 지정 시 자동 삭제(Timestamp 타입)
        }, merge=True)
        snap = ref.get()
        return int((snap.to_dict() or {}).get("count", 0)) or None
    except Exception as e:
        logger.warning(f"increment_ai_failure_count failed for {email_id[:30]}: {e}")
        return None


def get_email_event(email_id: str) -> Optional[Dict[str, Any]]:
    """
    저장된 메일 이벤트 스냅샷 조회.
    """
    db = _get_firestore_client()
    if db is None:
        if Config.LEARNING_ENABLED and Config.FIRESTORE_PROJECT_ID:
            raise RuntimeError("Firestore에 연결하지 못했습니다")  # '기록 없음'으로 보면 모든 메일을 AI가 다시 판단한다
        return None
    
    try:
        doc_ref = db.collection(COLLECTION_EMAIL_EVENTS).document(email_event_doc_id(email_id))
        doc = doc_ref.get(**QUICK)
        saved = doc.to_dict() if doc.exists else None
        remembered = _unsaved_events.get(email_id)
        if not remembered:
            return saved
        if saved and (_same_or_newer(saved, remembered) or saved.get("manually_triggered") or saved.get("manually_blocked")):
            _forget(email_id, remembered)  # 그 사이에 적혔거나 관리자가 직접 정했다
            return saved
        # 판단은 했는데 적지 못한 메일 → 다시 적어 보고, 안 되면 기억한 것을 쓴다
        try:
            if saved:  # 읽은 뒤 바뀌지 않았을 때만 통째로 바꾼다 (그 사이 관리자가 누른 차단을 덮지 않게)
                from google.cloud.firestore import DELETE_FIELD
                doc_ref.update({**{k: DELETE_FIELD for k in saved if k not in remembered}, **remembered},
                               option=db.write_option(last_update_time=doc.update_time), **QUICK)
            else:
                doc_ref.create(remembered, **QUICK)
            _forget(email_id, remembered)
        except (AlreadyExists, FailedPrecondition):
            return get_email_event(email_id)  # 그 사이에 바뀌었다 → 다시 읽어서 정한다
        except Exception as e:
            logger.warning(f"Email event {email_id[:30]} is still only in memory: {e}")
        return dict(remembered)
    except Exception as e:
        logger.error(f"Firestore error in get_email_event({email_id}): {e}")
        raise  # Firestore 오류는 호출자에서 처리 (None과 구분 필요)


# =============================================
# Engagement Events (사용자 행동 로그)
# =============================================
def log_engagement_event(
    user_email: str,
    email_id: str,
    event_type: str,  # slack_click_open, gmail_read
    metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    사용자 행동 이벤트를 Firestore에 기록.
    
    event_type:
        - slack_click_open: Slack에서 Gmail 열기 클릭
        - gmail_read: Gmail에서 메일 읽음
    
    Returns:
        bool: 저장 성공 여부
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_ref = db.collection(COLLECTION_ENGAGEMENT_EVENTS).document()
        doc_data = {
            "email_id": email_id,
            "user_email": user_email,
            "event_type": event_type,
            "event_ts": datetime.utcnow().isoformat(),
            "metadata": metadata or {},
        }
        doc_ref.set(doc_data)
        logger.debug(f"Logged engagement event: {event_type} for {email_id} by {user_email}")
        return True
    except Exception as e:
        logger.warning(f"Failed to log engagement event: {e}")
        return False


def get_engagement_events(
    email_id: Optional[str] = None,
    user_email: Optional[str] = None,
    from_email: Optional[str] = None,
    from_domain: Optional[str] = None,
    since_days: int = 7,
) -> List[Dict[str, Any]]:
    """
    engagement_events 조회 (Prior 계산용).
    
    Args:
        email_id: 특정 메일 ID로 필터
        user_email: 특정 사용자로 필터
        from_email: 특정 발신자로 필터 (email_events JOIN 필요)
        from_domain: 특정 도메인으로 필터 (email_events JOIN 필요)
        since_days: 최근 N일 데이터만
    
    Returns:
        List of engagement event dicts
    """
    db = _get_firestore_client()
    if db is None:
        return []
    
    try:
        # 기본 쿼리 (최근 N일)
        cutoff = datetime.utcnow() - timedelta(days=since_days)
        cutoff_str = cutoff.isoformat()
        
        query = db.collection(COLLECTION_ENGAGEMENT_EVENTS)
        query = query.where("event_ts", ">=", cutoff_str)
        
        if email_id:
            query = query.where("email_id", "==", email_id)
        if user_email:
            query = query.where("user_email", "==", user_email)
        
        docs = query.stream()
        results = [doc.to_dict() for doc in docs]
        
        # from_email/from_domain 필터는 email_events와 JOIN 필요
        # (Firestore는 JOIN 지원 안 함, 클라이언트에서 처리)
        if from_email or from_domain:
            filtered = []
            for event in results:
                email_event = get_email_event(event.get("email_id", ""))
                if email_event:
                    if from_email and email_event.get("from_email") == from_email:
                        filtered.append(event)
                    elif from_domain and email_event.get("from_domain") == from_domain:
                        filtered.append(event)
            results = filtered
        
        return results
    except Exception as e:
        logger.warning(f"Failed to get engagement events: {e}")
        return []


# =============================================
# Organization Prior (조직 단위 신뢰도)
# =============================================
def get_org_prior(from_email: str, from_domain: str) -> Tuple[Optional[float], int, str]:
    """
    조직 단위 Prior 조회.
    
    우선순위: from_email(sender) > from_domain(domain)
    
    Args:
        from_email: 발신자 이메일
        from_domain: 발신자 도메인
    
    Returns:
        Tuple of (prior, samples, source)
        - prior: 0~1 float (None if not found or insufficient samples)
        - samples: 표본수
        - source: "sender", "domain", or "none"
    """
    db = _get_firestore_client()
    if db is None:
        return None, 0, "none"
    
    try:
        # 1. from_email로 먼저 조회
        sender_doc = db.collection(COLLECTION_PRIORS_ORG).document(from_email).get()
        if sender_doc.exists:
            data = sender_doc.to_dict()
            samples = data.get("samples", 0)
            if samples >= Config.PRIOR_MIN_SAMPLES:
                return data.get("prior"), samples, "sender"
        
        # 2. from_domain으로 조회
        domain_doc = db.collection(COLLECTION_PRIORS_ORG).document(from_domain).get()
        if domain_doc.exists:
            data = domain_doc.to_dict()
            samples = data.get("samples", 0)
            if samples >= Config.PRIOR_MIN_SAMPLES:
                return data.get("prior"), samples, "domain"
        
        return None, 0, "none"
    except Exception as e:
        logger.warning(f"Failed to get org prior: {e}")
        return None, 0, "none"


def upsert_prior_org(key_type: str, key_value: str, prior: float, samples: int) -> bool:
    """
    조직 단위 Prior 저장/업데이트.
    
    Args:
        key_type: "sender" or "domain"
        key_value: 이메일 주소 또는 도메인
        prior: 0~1 float
        samples: 표본수
    
    Returns:
        bool: 저장 성공 여부
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_ref = db.collection(COLLECTION_PRIORS_ORG).document(key_value)
        doc_data = {
            "key_type": key_type,
            "key_value": key_value,
            "prior": prior,
            "samples": samples,
            "updated_at": datetime.utcnow().isoformat(),
        }
        doc_ref.set(doc_data)
        logger.debug(f"Upserted org prior: {key_value} = {prior:.3f} (n={samples})")
        return True
    except Exception as e:
        logger.warning(f"Failed to upsert org prior: {e}")
        return False


# =============================================
# User Prior (개인 단위 신뢰도)
# =============================================
def _make_user_prior_key(user_email: str, key_value: str) -> str:
    """개인 prior의 문서 ID 생성: {user_email}__{key_value}"""
    return f"{user_email}__{key_value}"


def get_user_prior(user_email: str, from_email: str, from_domain: str) -> Tuple[Optional[float], int, str]:
    """
    개인 단위 Prior 조회.
    
    우선순위: from_email(sender) > from_domain(domain)
    
    Args:
        user_email: 알림 받는 사용자 이메일
        from_email: 발신자 이메일
        from_domain: 발신자 도메인
    
    Returns:
        Tuple of (prior, samples, source)
    """
    db = _get_firestore_client()
    if db is None:
        return None, 0, "none"
    
    try:
        # 1. user + from_email로 먼저 조회
        sender_key = _make_user_prior_key(user_email, from_email)
        sender_doc = db.collection(COLLECTION_PRIORS_USER).document(sender_key).get()
        if sender_doc.exists:
            data = sender_doc.to_dict()
            samples = data.get("samples", 0)
            if samples >= Config.PRIOR_MIN_SAMPLES:
                return data.get("prior"), samples, "sender"
        
        # 2. user + from_domain으로 조회
        domain_key = _make_user_prior_key(user_email, from_domain)
        domain_doc = db.collection(COLLECTION_PRIORS_USER).document(domain_key).get()
        if domain_doc.exists:
            data = domain_doc.to_dict()
            samples = data.get("samples", 0)
            if samples >= Config.PRIOR_MIN_SAMPLES:
                return data.get("prior"), samples, "domain"
        
        return None, 0, "none"
    except Exception as e:
        logger.warning(f"Failed to get user prior: {e}")
        return None, 0, "none"


def upsert_prior_user(user_email: str, key_type: str, key_value: str, prior: float, samples: int) -> bool:
    """
    개인 단위 Prior 저장/업데이트.
    
    Args:
        user_email: 사용자 이메일
        key_type: "sender" or "domain"
        key_value: 이메일 주소 또는 도메인
        prior: 0~1 float
        samples: 표본수
    
    Returns:
        bool: 저장 성공 여부
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        doc_key = _make_user_prior_key(user_email, key_value)
        doc_ref = db.collection(COLLECTION_PRIORS_USER).document(doc_key)
        doc_data = {
            "user_email": user_email,
            "key_type": key_type,
            "key_value": key_value,
            "prior": prior,
            "samples": samples,
            "updated_at": datetime.utcnow().isoformat(),
        }
        doc_ref.set(doc_data)
        logger.debug(f"Upserted user prior: {user_email}/{key_value} = {prior:.3f} (n={samples})")
        return True
    except Exception as e:
        logger.warning(f"Failed to upsert user prior: {e}")
        return False


# =============================================
# Prior Calculation Logic (Engagement 점수화)
# =============================================
def calculate_engagement_score(events: List[Dict[str, Any]]) -> float:
    """
    여러 engagement 이벤트들의 점수를 합산.
    
    점수 기준 (Config에서 튜닝 가능):
        - gmail_read (10분 내): +1.0
        - gmail_read (2시간 내): +0.5
        - slack_click_open: +0.2
    
    Args:
        events: engagement_events 리스트
    
    Returns:
        총 점수
    """
    total_score = 0.0
    
    for event in events:
        event_type = event.get("event_type", "")
        metadata = event.get("metadata", {})
        
        if event_type == "gmail_read":
            latency_sec = metadata.get("latency_sec", float("inf"))
            if latency_sec <= Config.IMPLICIT_POS_READ_MIN * 60:
                total_score += Config.IMPLICIT_SCORE_READ_STRONG
            elif latency_sec <= Config.IMPLICIT_POS_READ_2H * 60:
                total_score += Config.IMPLICIT_SCORE_READ_WEAK
            # else: neutral (0)
        elif event_type == "slack_click_open":
            total_score += Config.IMPLICIT_SCORE_CLICK
    
    return total_score


def calculate_prior_from_scores(scores: List[float], positive_threshold: float = 0.7) -> Tuple[float, int]:
    """
    개별 이메일 점수들로부터 prior를 계산.
    
    Args:
        scores: 각 이메일별 engagement score 리스트
        positive_threshold: 이 점수 이상이면 positive로 카운트
    
    Returns:
        Tuple of (prior, samples)
        prior = positive_count / (positive_count + negative_count)
    """
    positive_count = 0
    negative_count = 0
    
    for score in scores:
        if score >= positive_threshold:
            positive_count += 1
        elif score <= 0:
            negative_count += 1
        # 0 < score < threshold: neutral, ignore
    
    samples = positive_count + negative_count
    if samples == 0:
        return Config.BASELINE_PRIOR, 0
    
    prior = positive_count / samples
    return prior, samples


# =============================================
# Prior Update Job (배치에서 호출)
# =============================================
def update_priors_for_sender(from_email: str, from_domain: str, since_days: int = 7) -> bool:
    """
    특정 발신자에 대한 조직 Prior를 업데이트.
    
    Args:
        from_email: 발신자 이메일
        from_domain: 발신자 도메인
        since_days: 최근 N일 데이터 사용
    
    Returns:
        bool: 업데이트 성공 여부
    """
    db = _get_firestore_client()
    if db is None:
        return False
    
    try:
        # 1. 해당 발신자의 모든 email_events 조회
        cutoff = datetime.utcnow() - timedelta(days=since_days)
        cutoff_str = cutoff.isoformat()
        
        email_events = db.collection(COLLECTION_EMAIL_EVENTS) \
            .where("from_email", "==", from_email) \
            .where("created_at", ">=", cutoff_str) \
            .stream()
        
        email_ids = [doc.to_dict().get("email_id") for doc in email_events]
        
        if not email_ids:
            return True  # Nothing to update
        
        # 2. 각 이메일별 engagement score 계산
        scores = []
        for email_id in email_ids:
            events = get_engagement_events(email_id=email_id, since_days=since_days)
            score = calculate_engagement_score(events)
            scores.append(score)
        
        # 3. Prior 계산
        prior, samples = calculate_prior_from_scores(scores)
        
        # 4. 저장 (samples >= min_samples 조건은 조회 시 체크)
        if samples > 0:
            upsert_prior_org("sender", from_email, prior, samples)
        
        return True
    except Exception as e:
        logger.warning(f"Failed to update priors for sender {from_email}: {e}")
        return False


def update_all_priors(since_days: int = 7, limit: int = 1000) -> Dict[str, int]:
    """
    최근 활성 발신자들의 Prior를 일괄 업데이트.
    매 배치 마지막에 호출.
    
    Args:
        since_days: 최근 N일 데이터 사용
        limit: 최대 처리할 발신자 수 (성능 제한)
    
    Returns:
        Dict with counts: {"updated": N, "failed": M}
    """
    db = _get_firestore_client()
    if db is None:
        return {"updated": 0, "failed": 0}
    
    try:
        # 최근 engagement가 있는 email_id 수집
        cutoff = datetime.utcnow() - timedelta(days=since_days)
        cutoff_str = cutoff.isoformat()
        
        engagement_docs = db.collection(COLLECTION_ENGAGEMENT_EVENTS) \
            .where("event_ts", ">=", cutoff_str) \
            .limit(limit) \
            .stream()
        
        # email_id → from_email/domain 매핑
        senders = set()
        for doc in engagement_docs:
            email_id = doc.to_dict().get("email_id")
            if email_id:
                email_event = get_email_event(email_id)
                if email_event:
                    from_email = email_event.get("from_email")
                    from_domain = email_event.get("from_domain")
                    if from_email:
                        senders.add((from_email, from_domain or ""))
        
        # 각 발신자에 대해 prior 업데이트
        updated = 0
        failed = 0
        for from_email, from_domain in senders:
            success = update_priors_for_sender(from_email, from_domain, since_days)
            if success:
                updated += 1
            else:
                failed += 1
        
        logger.info(f"Prior update complete: {updated} updated, {failed} failed")
        return {"updated": updated, "failed": failed}
    except Exception as e:
        logger.warning(f"Failed to update all priors: {e}")
        return {"updated": 0, "failed": 0}


# =============================================
# Read Status Tracking (읽음 상태 추적)
# =============================================
def update_first_read_detected(email_id: str, user_email: str, notified_at: datetime) -> bool:
    """
    Gmail에서 메일이 처음 읽힌 것이 감지되었을 때 호출.
    latency를 계산하고 engagement 이벤트를 기록.
    
    Args:
        email_id: 메일 ID
        user_email: 알림 받은 사용자
        notified_at: 최초 알림 시각
    
    Returns:
        bool: 성공 여부
    """
    now = datetime.utcnow()
    latency_sec = (now - notified_at).total_seconds()
    
    return log_engagement_event(
        user_email=user_email,
        email_id=email_id,
        event_type="gmail_read",
        metadata={"latency_sec": latency_sec, "detected_at": now.isoformat()}
    )
