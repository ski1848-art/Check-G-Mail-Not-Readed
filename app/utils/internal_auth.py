"""
internal_auth.py - 내부 기능(/run-batch, /trigger-notification, /block-notification) 호출 인증

[배경 — 2026-11-29 점검]
Cloud Run 서비스는 Slack 버튼(/slack/interactive) 때문에 전체가 공개(allUsers)되어 있다.
그런데 내부 기능은 INTERNAL_API_KEY가 비어 있으면 검사를 건너뛰어, 주소만 알면 누구나
배치 실행·임의 대상 수동 전송·알림 차단을 할 수 있었다.

[허용하는 호출자]
  1. X-Internal-Key 헤더 = INTERNAL_API_KEY   (관리자 화면이 사용)
  2. Authorization: Bearer <INTERNAL_API_KEY> (기존 방식 호환)
  3. Authorization: Bearer <구글 ID 토큰>      (Cloud Scheduler의 OIDC 토큰)
     → 구글 서명·만료·발급자 검증 + 이메일 확인됨 + 서비스 계정(*.gserviceaccount.com)
       + INTERNAL_INVOKER_EMAILS 목록 + 받는 대상(aud) 확인
       (aud: INTERNAL_OIDC_AUDIENCE가 있으면 정확히 일치, 없으면 aud 주소의 호스트가
        지금 요청받은 이 서비스의 호스트와 같아야 함 — 다른 서비스용 토큰 재사용 차단)

[설정이 없을 때]
- Cloud Run(환경변수 K_SERVICE 존재)에서는 **기본 차단**한다. 정말 열어야 할 때만
  INTERNAL_AUTH_ALLOW_OPEN=true 로 명시한다(교차 보안 검토 반영).
- 로컬 개발(K_SERVICE 없음)에서는 지금처럼 열어 둔다.
→ 운영 반영 시 새 이미지 배포와 **같은 단계에서** 키/계정 환경변수를 넣어야 한다
  (--update-env-vars 사용, --set-env-vars 금지).
"""
import hmac
import threading
import time
from typing import Callable, Iterable, Mapping, Optional, Tuple
from urllib.parse import urlparse

from app.utils.logger import get_logger

logger = get_logger("internal_auth")

_MAX_TOKEN_LEN = 4096


def _same(a: str, b: str) -> bool:
    """시간차 공격에 안전한 문자열 비교."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


_CERT_CACHE_TTL_SEC = 3600
_cert_cache: dict = {}  # url -> (저장 시각, 응답)
_cert_lock = threading.Lock()
_google_request = None


def _cached_google_request():
    """구글 공개 인증서 응답을 1시간 보관하는 요청 객체.
    기본 라이브러리는 검증할 때마다 인증서를 새로 내려받는다(성능 교차 검토).
    인증서 응답은 max-age가 수 시간이라 1시간 보관은 안전하고, 조회가 일시 실패해도 마지막 값을 쓴다."""
    global _google_request
    if _google_request is not None:
        return _google_request
    from google.auth.transport import requests as google_requests

    class _CachingRequest(google_requests.Request):
        def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
            if method != "GET":
                return super().__call__(url, method=method, body=body, headers=headers, timeout=timeout, **kwargs)
            now = time.time()
            with _cert_lock:
                hit = _cert_cache.get(url)
            if hit and now - hit[0] < _CERT_CACHE_TTL_SEC:
                return hit[1]
            try:
                resp = super().__call__(url, method=method, body=body, headers=headers, timeout=timeout or 10, **kwargs)
            except Exception:
                if hit:  # 조회 실패 시 지난 인증서로 계속 검증(예약 배치가 401로 건너뛰어지지 않게)
                    return hit[1]
                raise
            if getattr(resp, "status", 0) == 200:
                with _cert_lock:
                    _cert_cache[url] = (now, resp)
            elif hit:
                return hit[1]
            return resp

    _google_request = _CachingRequest()
    return _google_request


def _default_google_verifier(token: str, audience: Optional[str]) -> dict:
    """구글 ID 토큰 서명·만료·발급자 검증 후 내용(claims) 반환. 실패 시 예외."""
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(
        token, _cached_google_request(), audience=audience or None, clock_skew_in_seconds=10
    )


def _get_header(headers: Mapping[str, str], name: str) -> str:
    # Flask의 request.headers는 대소문자 무시, 일반 dict는 아니므로 둘 다 처리
    value = headers.get(name)
    if value is None:
        lowered = name.lower()
        for k, v in headers.items():
            if k.lower() == lowered:
                value = v
                break
    return (value or "").strip()


def _looks_like_jwt(token: str) -> bool:
    # 외부 인증서 조회 전에 모양부터 거른다(가짜 값 대량 요청으로 외부 호출 유발 방지)
    return 0 < len(token) <= _MAX_TOKEN_LEN and token.count(".") == 2 and all(token.split("."))


def _aud_host_matches(aud, expected_host: str) -> bool:
    values = aud if isinstance(aud, (list, tuple)) else [aud]
    for v in values:
        try:
            host = (urlparse(str(v)).hostname or "").lower()
        except Exception:
            continue
        if host and host == expected_host:
            return True
    return False


def check_internal_request(
    headers: Mapping[str, str],
    api_key: str,
    invoker_emails: Iterable[str],
    audience: Optional[str] = None,
    expected_host: Optional[str] = None,
    on_cloud_run: bool = False,
    allow_open: bool = False,
    verifier: Optional[Callable[[str, Optional[str]], dict]] = None,
) -> Tuple[bool, str]:
    """내부 기능 호출을 허용할지 판단한다.

    Returns: (허용 여부, 사유 코드)
    """
    api_key = (api_key or "").strip()
    allowed = {e.strip().lower() for e in (invoker_emails or []) if e and e.strip()}
    audience = (audience or "").strip()
    expected_host = (expected_host or "").split(":")[0].strip().lower()

    if not api_key and not allowed:
        if on_cloud_run and not allow_open:
            return False, "not_configured"
        return True, "not_configured_open"

    provided_key = _get_header(headers, "X-Internal-Key")
    if api_key and provided_key and _same(provided_key, api_key):
        return True, "key_header"

    auth = _get_header(headers, "Authorization")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if api_key and token and _same(token, api_key):
            return True, "bearer_key"
        if allowed and token:
            if not audience and not expected_host:
                return False, "audience_unknown"
            if not _looks_like_jwt(token):
                return False, "invalid_token"
            try:
                claims = (verifier or _default_google_verifier)(token, audience or None)
            except Exception as e:  # 서명 불일치·만료·형식 오류·aud 불일치 등
                logger.warning(f"Internal auth: invalid Google ID token ({type(e).__name__})")
                return False, "invalid_token"
            if not audience and not _aud_host_matches(claims.get("aud"), expected_host):
                return False, "audience_mismatch"
            email = str(claims.get("email", "")).strip().lower()
            if (
                claims.get("email_verified") is True
                and email.endswith(".gserviceaccount.com")
                and email in allowed
            ):
                return True, "google_invoker"
            return False, "invoker_not_allowed"

    return False, "missing_or_wrong_credentials"
