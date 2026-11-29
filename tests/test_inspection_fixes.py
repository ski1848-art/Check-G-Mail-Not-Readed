"""
2026-11-29 전체 점검에서 찾은 결함 ①~⑤ 회귀 테스트

  ① 내부 기능(배치 실행·수동 전송·차단) 무인증 호출 → 열쇠/구글 신원증 검사
  ② AI 고장 시 '안전하게 알림'이 임계값 때문에 무시로 뒤집혀 영구 확정
     → 실패 표시(ai_failed)를 달고 임계값을 건너뛰며, 저장하지 않아 다음 배치에 재판단.
       3회 연속 실패하면 원래 의도대로 '안전을 위해 알림'.
  ④ 메일 고유번호에 '/'가 있으면 Firestore 문서 이름으로 못 써서 영구 누락
     → 안전한 문서 이름으로 변환(빗금 없는 기존 번호는 그대로 유지해 옛 기록 호환)
  ⑤ 비용 단가가 옛 모델(0.8/4) 값 → 공식 Haiku 4.5 단가(1/5, 캐시 쓰기 1.25, 읽기 0.1)
  (③ 관리자 화면 차단 해제는 TypeScript라 tsc + 코드 검토로 확인)
"""
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.models import GmailEvent, AnalysisResult, ImportanceCategory, AnalysisSource


# ---------------------------------------------------------------------------
# ① 내부 기능 인증
# ---------------------------------------------------------------------------
from app.utils.internal_auth import check_internal_request

HOST = "gmail-notifier-xyz-du.a.run.app"
SA = "scheduler@proj.iam.gserviceaccount.com"
JWT = "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl"  # 모양만 맞춘 가짜 토큰(검증은 verifier가 대신)


def _claims(email=SA, verified=True, aud=f"https://{HOST}/run-batch"):
    return {"email": email, "email_verified": verified, "iss": "https://accounts.google.com", "aud": aud}


def _oidc(verifier, **kw):
    args = dict(api_key="", invoker_emails=[SA], expected_host=HOST, verifier=verifier)
    args.update(kw)
    return check_internal_request({"Authorization": f"Bearer {JWT}"}, **args)


class TestInternalAuth:
    def test_local_dev_open_when_nothing_configured(self):
        ok, why = check_internal_request({}, api_key="", invoker_emails=[], on_cloud_run=False)
        assert ok is True and why == "not_configured_open"

    def test_cloud_run_closed_when_nothing_configured(self):
        # 교차 보안 검토 반영: 운영(Cloud Run)에서는 설정이 빠지면 닫힌다
        ok, why = check_internal_request({}, api_key="", invoker_emails=[], on_cloud_run=True)
        assert ok is False and why == "not_configured"

    def test_cloud_run_explicit_open_switch(self):
        ok, _ = check_internal_request({}, api_key="", invoker_emails=[], on_cloud_run=True, allow_open=True)
        assert ok is True

    def test_key_header_accepted(self):
        ok, _ = check_internal_request({"X-Internal-Key": "s3cret"}, api_key="s3cret", invoker_emails=[])
        assert ok is True

    def test_key_header_case_insensitive_name(self):
        ok, _ = check_internal_request({"x-internal-key": "s3cret"}, api_key="s3cret", invoker_emails=[])
        assert ok is True

    def test_wrong_key_rejected(self):
        ok, _ = check_internal_request({"X-Internal-Key": "nope"}, api_key="s3cret", invoker_emails=[])
        assert ok is False

    def test_missing_credentials_rejected_when_configured(self):
        ok, _ = check_internal_request({}, api_key="s3cret", invoker_emails=[])
        assert ok is False

    def test_legacy_bearer_key_accepted(self):
        ok, _ = check_internal_request({"Authorization": "Bearer s3cret"}, api_key="s3cret", invoker_emails=[])
        assert ok is True

    def test_google_id_token_from_allowed_invoker(self):
        verifier = MagicMock(return_value=_claims())
        ok, why = _oidc(verifier)
        assert ok is True and why == "google_invoker"
        verifier.assert_called_once()

    def test_google_id_token_from_other_account_rejected(self):
        ok, _ = _oidc(MagicMock(return_value=_claims(email="attacker@evil.iam.gserviceaccount.com")))
        assert ok is False

    def test_human_account_rejected_even_if_listed(self):
        # 사람 계정 신원증은 다른 사이트 로그인에서 새어 나갈 수 있어 서비스 계정만 허용
        ok, _ = _oidc(MagicMock(return_value=_claims(email="boss@hotseller.co.kr")), invoker_emails=["boss@hotseller.co.kr"])
        assert ok is False

    def test_unverified_email_rejected(self):
        ok, _ = _oidc(MagicMock(return_value=_claims(verified=False)))
        assert ok is False

    def test_invalid_token_rejected(self):
        ok, _ = _oidc(MagicMock(side_effect=ValueError("bad signature")))
        assert ok is False

    def test_email_compare_is_case_insensitive(self):
        ok, _ = _oidc(MagicMock(return_value=_claims(email="Scheduler@Proj.iam.gserviceaccount.com")))
        assert ok is True

    def test_token_for_other_service_rejected(self):
        # 같은 계정이라도 다른 서비스 주소로 발급된 신원증은 재사용 불가
        ok, why = _oidc(MagicMock(return_value=_claims(aud="https://other-service-du.a.run.app")))
        assert ok is False and why == "audience_mismatch"

    def test_explicit_audience_passed_to_verifier(self):
        verifier = MagicMock(return_value=_claims())
        ok, _ = _oidc(verifier, audience=f"https://{HOST}", expected_host="")
        assert ok is True
        assert verifier.call_args.args[1] == f"https://{HOST}"

    def test_no_audience_info_rejects_token(self):
        verifier = MagicMock(return_value=_claims())
        ok, why = _oidc(verifier, expected_host="", audience="")
        assert ok is False and why == "audience_unknown"
        verifier.assert_not_called()

    def test_garbage_bearer_does_not_call_google(self):
        verifier = MagicMock(return_value=_claims())
        ok, _ = check_internal_request({"Authorization": "Bearer x"}, api_key="", invoker_emails=[SA], expected_host=HOST, verifier=verifier)
        assert ok is False
        verifier.assert_not_called()


# ---------------------------------------------------------------------------
# ② AI 고장 처리
# ---------------------------------------------------------------------------
from app.services.llm_service import LLMService
from app.core.classifier import Classifier
from app.utils.ai_retry import AiFailureTracker


def _event(mid="test_fix_001"):
    return GmailEvent(
        timestamp=datetime.now(), message_id=mid, subject="제목", sender="a@example.com",
        recipients=["r@example.com"], owner="o@example.com", event_type="RECEIVE",
        raw_data={"snippet": "s", "body_text": "본문", "gmail_id": "g1"},
    )


class TestAiFailureMarked:
    def test_bedrock_client_missing_is_marked_failed(self):
        svc = LLMService()
        svc.client = None
        r = svc._call_bedrock("sp", "up")
        assert r.ai_failed is True

    def test_bedrock_exception_is_marked_failed(self):
        svc = LLMService()
        svc.client = MagicMock()
        svc.client.messages.create.side_effect = RuntimeError("boom")
        r = svc._call_bedrock("sp", "up")
        assert r.ai_failed is True

    def test_normal_result_not_marked(self):
        r = AnalysisResult(score=0.9, category=ImportanceCategory.NOTIFY, reason="ok", source=AnalysisSource.LLM)
        assert r.ai_failed is False


class TestClassifierSkipsThresholdOnFailure:
    def test_failed_result_not_flipped_and_no_summary(self, monkeypatch):
        clf = Classifier()
        monkeypatch.setattr(clf, "_get_filter_config", lambda: {
            "blacklist_domains": [], "whitelist_domains": [], "spam_keywords": [],
            "urgent_keywords": [], "noreply_patterns": [], "score_threshold_notify": 0.7,
        })
        failed = AnalysisResult(score=0.5, category=ImportanceCategory.NOTIFY,
                                reason="AI 분석 실패 - 안전을 위해 알림 전송", source=AnalysisSource.LLM, ai_failed=True)
        monkeypatch.setattr(clf.llm_service, "analyze_email", lambda e, upm=None: failed)
        called = []
        monkeypatch.setattr(clf.llm_service, "summarize_email", lambda e: called.append(e) or (None, None))
        r = clf.classify(_event())
        assert r.ai_failed is True
        assert r.category == ImportanceCategory.NOTIFY and r.score == 0.5, "임계값(0.7)으로 무시로 뒤집히면 안 된다"
        assert called == [], "AI 실패 결과에는 요약을 부르지 않는다"


class TestAiFailureTracker:
    def test_retry_then_force_after_max(self):
        t = AiFailureTracker(max_failures=3)
        assert t.record_failure("m1") is False
        assert t.record_failure("m1") is False
        assert t.record_failure("m1") is True  # 3회째 → 안전을 위해 알림

    def test_success_resets(self):
        t = AiFailureTracker(max_failures=3)
        t.record_failure("m1"); t.record_failure("m1")
        t.clear("m1")
        assert t.record_failure("m1") is False

    def test_independent_per_message(self):
        t = AiFailureTracker(max_failures=2)
        t.record_failure("a")
        assert t.record_failure("b") is False

    def test_bounded_memory(self):
        t = AiFailureTracker(max_failures=3, max_entries=10)
        for i in range(50):
            t.record_failure(f"m{i}")
        assert len(t) <= 10


# ---------------------------------------------------------------------------
# ④ 메일 기록 문서 이름
# ---------------------------------------------------------------------------
from app.services import learning_store
from app.services.learning_store import email_event_doc_id


class TestEmailEventDocId:
    def test_plain_id_unchanged(self):
        mid = "<CAF+abc123@mail.gmail.com>"
        assert email_event_doc_id(mid) == mid  # 옛 기록과 호환

    def test_slash_id_converted(self):
        mid = "<owner/repo/pull/12@github.com>"
        doc = email_event_doc_id(mid)
        assert "/" not in doc and doc.startswith("mid_")
        assert email_event_doc_id(mid) == doc  # 항상 같은 이름

    def test_even_slash_also_converted(self):
        assert "/" not in email_event_doc_id("<a/b/c@x>")

    def test_reserved_names_converted(self):
        for bad in (".", "..", "__x__", ""):
            assert email_event_doc_id(bad).startswith("mid_")

    def test_too_long_converted(self):
        assert email_event_doc_id("a" * 1600).startswith("mid_")

    def test_converted_id_is_stable_input(self):
        # 관리자 화면은 문서 이름(mid_...)을 그대로 넘겨준다 → 다시 바뀌면 안 된다
        doc = email_event_doc_id("<x/y@z>")
        assert email_event_doc_id(doc) == doc

    def test_save_and_get_use_same_doc(self, monkeypatch):
        db = MagicMock()
        monkeypatch.setattr(learning_store, "_get_firestore_client", lambda: db)
        mid = "<owner/repo/pull/12@github.com>"
        learning_store.save_email_event_snapshot(
            email_id=mid, subject="s", from_email="f@x", from_domain="x", to_email="t@x",
            timestamp=datetime.now(), rule_decision="llm", llm_score_raw=0.9, llm_category_raw="notify",
            llm_score_adjusted=0.9, prior_used="none", prior_value=None, alpha_used=None,
            final_category="notify", slack_targets=["U1"], reason="r",
        )
        learning_store.get_email_event(mid)
        docs = [c.args[0] for c in db.collection.return_value.document.call_args_list]
        assert docs == [email_event_doc_id(mid)] * 2
        saved = db.collection.return_value.document.return_value.set.call_args.args[0]
        assert saved["email_id"] == mid  # 원래 번호는 내용에 보관


# ---------------------------------------------------------------------------
# ⑤ 비용 단가
# ---------------------------------------------------------------------------
from app.utils.cost import compute_llm_cost_usd


class TestCostPricing:
    def test_haiku_45_us_region_rates(self):
        # 운영 모델 ID가 us. 교차 리전 프로필 → 전역 단가($1/$5)의 1.1배
        M = 1_000_000
        assert compute_llm_cost_usd(M, 0) == pytest.approx(1.10)
        assert compute_llm_cost_usd(0, M) == pytest.approx(5.50)
        assert compute_llm_cost_usd(0, 0, cache_write_tokens=M) == pytest.approx(1.375)
        assert compute_llm_cost_usd(0, 0, cache_read_tokens=M) == pytest.approx(0.11)

    def test_none_safe(self):
        assert compute_llm_cost_usd(None, None, None, None) == 0.0

    def test_typical_call(self):
        # 실제 운영 기록 예: 입력 1,225 / 출력 314 토큰
        assert compute_llm_cost_usd(1225, 314) == pytest.approx((1225 * 1.10 + 314 * 5.50) / 1e6)


# ---------------------------------------------------------------------------
# 교차 검토 반영분 (2026-11-29 2차)
# ---------------------------------------------------------------------------

class TestStrictParseAndUsage:
    @pytest.mark.parametrize("bad", [
        '{"category": "notifiy", "score": 0.1}',      # 오타
        '{"category": "notify", "score": 1.5}',       # 범위 밖
        '{"category": "silent", "score": "nan"}',     # 숫자 아님
        '{"category": "notify", "score": 0.9, "user_overrides": []}',
    ])
    def test_invalid_values_are_failure(self, bad):
        with pytest.raises(ValueError):
            LLMService()._parse(bad)

    def test_valid_values_accepted(self):
        r = LLMService()._parse('{"category": "silent", "score": 0.2, "reason": "광고"}')
        assert r.category == ImportanceCategory.SILENT and r.score == 0.2

    def test_incomplete_json_is_failure(self):
        svc = LLMService()
        with pytest.raises(ValueError):
            svc._parse("{}")
        with pytest.raises(ValueError):
            svc._parse('{"reason": "x"}')

    def test_bedrock_unparseable_keeps_usage(self):
        svc = LLMService()
        svc.client = MagicMock()
        resp = MagicMock()
        block = MagicMock(); block.type = "text"; block.text = "죄송하지만 평문으로 답합니다"
        resp.content = [block]
        resp.usage = MagicMock(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        svc.client.messages.create.return_value = resp
        r = svc._call_bedrock("sp", "up")
        assert r.ai_failed is True
        assert r.llm_usage and r.llm_usage["input_tokens"] == 1000  # 과금분이 비용 집계에서 빠지지 않음

    def test_token_watcher_unparseable_no_double_charge(self, monkeypatch):
        svc = LLMService()
        monkeypatch.setattr(svc, "_should_use_tw", lambda: True)
        monkeypatch.setattr(svc, "_call_token_watcher", lambda *a, **k: ("not json", {"input_tokens": 500, "output_tokens": 50}))
        bedrock_calls = []
        monkeypatch.setattr(svc, "_call_bedrock", lambda *a, **k: bedrock_calls.append(1))
        r = svc._call_llm("sp", "up")
        assert r.ai_failed is True
        assert bedrock_calls == [], "같은 질문을 Bedrock에 또 보내 이중 과금하지 않는다"
        assert r.llm_usage == {"input_tokens": 500, "output_tokens": 50}

    def test_bedrock_client_has_timeout(self, monkeypatch):
        from app.config import Config
        monkeypatch.setattr(Config, "AWS_ACCESS_KEY_ID", "AKIA_TEST")
        monkeypatch.setattr(Config, "AWS_SECRET_ACCESS_KEY", "secret_test")
        client = LLMService()._init_client()
        assert client is not None and client.max_retries == 1
        assert getattr(client.timeout, "read", client.timeout) == 30.0


class TestPersistedFailureCount:
    def test_persisted_count_reaches_limit_after_restart(self):
        t = AiFailureTracker(max_failures=3)  # 막 재시작해 메모리가 빈 상태
        assert t.record_failure("m1", persisted_count=3) is True

    def test_persisted_none_uses_memory(self):
        t = AiFailureTracker(max_failures=3)
        assert t.record_failure("m1", persisted_count=None) is False


# ---------------------------------------------------------------------------
# 실제 요청 경로 (Flask 앱)
# ---------------------------------------------------------------------------

@pytest.fixture
def flask_client(monkeypatch):
    from app import main
    from app.config import Config
    monkeypatch.setattr(Config, "INTERNAL_API_KEY", "route-key")
    monkeypatch.setattr(Config, "INTERNAL_INVOKER_EMAILS", [])
    return main, main.app.test_client()


class TestRoutes:
    @pytest.mark.parametrize("path", ["/run-batch", "/trigger-notification", "/block-notification"])
    def test_internal_routes_reject_without_key(self, flask_client, path):
        _, c = flask_client
        assert c.post(path, json={"email_id": "x"}).status_code == 401
        assert c.post(path, json={"email_id": "x"}, headers={"X-Internal-Key": "bad"}).status_code == 401

    def test_trigger_with_key_records_original_message_id(self, flask_client, monkeypatch):
        main, c = flask_client
        raw = "<owner/repo/pull/12@github.com>"
        from app.services import learning_store as ls
        monkeypatch.setattr(ls, "get_email_event", lambda eid: {
            "email_id": raw, "subject": "s", "from_email": "f@x.com", "to_email": "o@x.com",
            "timestamp": datetime.now(), "summary": None, "reason": "r",
        })
        monkeypatch.setattr(ls, "_get_firestore_client", lambda: None)
        monkeypatch.setattr(ls, "delete_user_silent_preference", lambda **k: True)
        monkeypatch.setattr(main.slack_service, "send_notification", lambda *a, **k: True)
        marked = []
        monkeypatch.setattr(main.state_store, "mark_processed", lambda mid, tid, **k: marked.append(mid))
        r = c.post("/trigger-notification", json={"email_id": email_event_doc_id(raw), "target_ids": ["U1"]},
                   headers={"X-Internal-Key": "route-key"})
        assert r.status_code == 200
        assert marked == [raw], "중복 방지 기록은 문서 이름(mid_…)이 아니라 원래 메일 번호로"


class TestProcessSingleEventAiFailure:
    def _setup(self, monkeypatch, main, persisted):
        from app.services import learning_store as ls
        from app.models import NotificationTarget
        monkeypatch.setattr(main.router, "get_targets", lambda e: [NotificationTarget(target_id="U1", target_type="user")])
        monkeypatch.setattr(ls, "get_email_event", lambda mid: None)
        monkeypatch.setattr(ls, "get_user_silent_preferences", lambda uid: [])
        monkeypatch.setattr(ls, "should_silence_for_user", lambda *a: False)
        monkeypatch.setattr(ls, "increment_ai_failure_count", lambda mid: persisted)
        saved = []
        monkeypatch.setattr(ls, "save_email_event_snapshot", lambda **k: saved.append(k) or True)
        from app.services import settings_store as ss
        monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self: (True, ""))
        usage_calls = []
        monkeypatch.setattr(main, "_record_llm_usage", lambda u: usage_calls.append(u))
        failed = AnalysisResult(score=0.5, category=ImportanceCategory.NOTIFY, reason="AI 분석 실패 - 안전을 위해 알림 전송",
                                source=AnalysisSource.LLM, ai_failed=True, llm_usage={"input_tokens": 10, "output_tokens": 2})
        monkeypatch.setattr(main.classifier, "classify", lambda e, upm=None: failed)
        sent = []
        monkeypatch.setattr(main.slack_service, "send_notification", lambda t, e, a: sent.append(a) or True)
        monkeypatch.setattr(main.state_store, "is_processed", lambda *a: False)
        monkeypatch.setattr(main.state_store, "is_duplicate_by_content", lambda *a, **k: False)
        monkeypatch.setattr(main.state_store, "mark_processed", lambda *a, **k: None)
        monkeypatch.setattr(main, "ai_failure_tracker", AiFailureTracker(max_failures=3))
        return saved, sent, usage_calls

    def test_first_failure_is_retried_not_saved(self, monkeypatch):
        from app import main
        saved, sent, usage_calls = self._setup(monkeypatch, main, persisted=1)
        r = main.process_single_event(_event("<retry@x>"))
        assert r.notification_sent is False and saved == [] and sent == []
        assert usage_calls and usage_calls[0]["input_tokens"] == 10  # 실패해도 과금분 집계

    def test_third_failure_notifies_for_safety(self, monkeypatch):
        from app import main
        saved, sent, usage_calls = self._setup(monkeypatch, main, persisted=3)
        r = main.process_single_event(_event("<retry3@x>"))
        assert r.notification_sent is True and len(sent) == 1
        assert saved and saved[0]["final_category"] == "notify"
        real = [u for u in usage_calls if u]
        assert len(real) == 1, "세 번째 실패의 비용은 한 번만 집계(이중 집계 금지)"
