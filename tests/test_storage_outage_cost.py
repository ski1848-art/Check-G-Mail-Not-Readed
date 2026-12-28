"""저장소가 고장 나도 AI 비용이 새지 않는다 (2026-12-28)

읽기는 되고 쓰기만 안 되면 쓴 비용이 적히지 않아 한도가 걸리지 않고, 판단 결과도 남지 않아 5분마다 같은 메일을
AI에 다시 보냈다. 판단 직후 '보냄 기록'을 읽다가 실패해도 같은 일이 생겼다. 실제 배치 코드에 고장을 내서 확인한다.
"""
import random
import threading

import pytest

from app.models import AnalysisResult, AnalysisSource, ImportanceCategory
from app.services import learning_store as ls
from app.services import settings_store as ss
from app.utils import state_store as state_mod
from tests.fake_firestore import FakeFirestore
from tests.test_bundle_and_ops import _event, batch, db, store, world  # noqa: F401

ONE_MAIL = {"input_tokens": 1800, "output_tokens": 240}  # $0.0033 — 실제 메일 한 통 평균
WRITES = ("set", "create", "update", "delete")
IS_ENABLED = ss.SettingsStore.is_system_enabled
SENT = state_mod.FirestoreStateStore.PROCESSED_COLLECTION


@pytest.fixture
def outage(batch, monkeypatch):  # noqa: F811
    """실제 한도 확인과 비용 기록을 쓰는 배치. AI를 부른 횟수를 센다."""
    from app import main
    import app.services.settings_store as settings_store
    monkeypatch.setattr(settings_store.SettingsStore, "is_system_enabled", IS_ENABLED)
    monkeypatch.setattr(main, "_record_llm_usage", RECORD)
    monkeypatch.setattr(ls, "_unsaved_events", {})
    st = ss.SettingsStore()
    for name, empty in (("_unsaved", ss.Counter()), ("_saving", ss.Counter()), ("_alerted", set())):
        monkeypatch.setattr(st, name, empty)
    batch.st, batch.judged, lock = st, [], threading.Lock()

    def analyze(e, muted=None, noreply_kind=None):
        with lock:
            batch.judged.append(e.message_id)
        return AnalysisResult(score=0.9, category=ImportanceCategory.NOTIFY, reason=batch.reason, source=AnalysisSource.LLM, llm_usage=dict(ONE_MAIL))
    batch.reason = "AI"
    monkeypatch.setattr(main.classifier.llm_service, "analyze_email", analyze)
    monkeypatch.setattr(main.classifier.llm_service, "summarize_email", lambda e: ("• 요약", None))
    batch.mails = lambda n, tag="a": [_event(subject=f"문의 {tag}{i}", mid=f"<{tag}{i}@x>") for i in range(n)]
    batch.limit = lambda **k: batch.db.collection("system_control").document("status").set(k)
    batch.spent = lambda col="daily_usage": sum(d.get("cost_usd", 0) for d in batch.db.docs(col).values())
    return batch


def _record():
    from app import main
    return main._record_llm_usage


RECORD = _record()


def break_writes(d):
    d.failing = {(op, col) for op in WRITES for col in ("*", *EVERY)}


EVERY = [ls.COLLECTION_EMAIL_EVENTS, "daily_usage", "monthly_usage", "system_control", SENT, "bundle_queue", ls.COLLECTION_AI_FAILURE_RETRIES]


def test_healthy_storage_counts_each_mail_once(outage):
    outage.events = outage.mails(20)
    for _ in range(4):
        assert outage.run().json["status"] == "success"
    assert len(outage.judged) == 20 and outage.spent() == pytest.approx(20 * 0.0033) == pytest.approx(outage.spent("monthly_usage"))
    assert not outage.st._unsaved and not outage.st._saving and not ls._unsaved_events


def test_nothing_can_be_written(outage):
    """메일마다 한 번만 판단한다. 두 번 가지 않게 알림은 미뤄지고, 고장이 풀리면 한 번씩 가고 비용도 빠짐없이 적힌다."""
    outage.events = outage.mails(20)
    break_writes(outage.db)
    for _ in range(12):
        outage.run()
    assert len(outage.judged) == 20 and outage.spent() == 0
    assert outage.st.get_daily_usage()["calls"] == 20 and outage.st.get_monthly_usage()["cost_usd"] == pytest.approx(20 * 0.0033)
    assert not outage.slack.cards
    outage.db.failing = set()
    outage.events = outage.events + outage.mails(1, "b")
    for _ in range(3):
        outage.run()
    assert sorted(outage.slack.cards) == sorted((u, e.message_id) for u in ("U1", "U2") for e in outage.events)
    assert len(outage.judged) == 21 and outage.spent() == pytest.approx(21 * 0.0033) == pytest.approx(outage.spent("monthly_usage"))
    assert len(outage.db.docs(ls.COLLECTION_EMAIL_EVENTS)) == 21 and not ls._unsaved_events and not outage.st._unsaved


@pytest.mark.parametrize("limit", [{"daily_limit_calls": 10}, {"daily_limit_cost_usd": 0.033}, {"monthly_limit_cost_usd": 0.033}])
def test_limits_still_hold_when_nothing_can_be_written(outage, limit):
    outage.limit(**limit)
    break_writes(outage.db)
    for round_ in range(6):
        outage.events = outage.events + outage.mails(20, f"r{round_}-")
        last = outage.run()
    assert 10 <= len(outage.judged) <= 25, "동시에 처리하던 것까지만"
    assert last.json["status"] == "skipped" and "한도 초과" in last.json["reason"]


@pytest.mark.parametrize("broken", [("get", SENT), ("set", ls.COLLECTION_EMAIL_EVENTS), ("set", "daily_usage")])
def test_one_kind_of_record_fails(outage, broken):
    outage.events = outage.mails(15)
    outage.db.failing = {broken, ("create", broken[1])} if broken[0] == "set" else {broken}
    for _ in range(8):
        outage.run()
    assert len(outage.judged) == 15 and outage.st.get_daily_usage()["calls"] == 15


@pytest.mark.parametrize("col", ["daily_usage", "monthly_usage"])
def test_unreadable_usage_is_not_zero(outage, col):
    """한도를 이미 넘었는지 모르는 채로 AI를 부르지 않는다. 한도 초과라고 잘못 알리지도 않는다."""
    outage.events = outage.mails(5)
    outage.db.failing = {("get", col)}
    r = outage.run()
    assert r.status_code == 500 and not outage.judged and not any("한도" in str(m) for m in outage.slack.ops)
    outage.db.failing = set()
    assert outage.run().json["status"] == "success" and len(outage.judged) == 5


def test_usage_becoming_unreadable_in_the_middle_holds_the_mail(outage, monkeypatch):
    outage.events = outage.mails(5)
    real, calls = outage.st.get_daily_usage, []
    monkeypatch.setattr(outage.st, "get_daily_usage", lambda: (calls.append(1), real() if len(calls) == 1 else {"unknown": True})[1])
    outage.run()
    assert not outage.judged and not outage.db.docs(ls.COLLECTION_EMAIL_EVENTS), "보류한 메일을 '무시'로 저장하면 알림이 빠진다"


def test_broken_letter_does_not_make_a_mail_unsavable(outage):
    outage.reason = "깨진 글자 \ud83d 포함"
    outage.events = outage.mails(1)
    outage.run()
    saved = list(outage.db.docs(ls.COLLECTION_EMAIL_EVENTS).values())[0]
    assert saved["reason"].encode("utf-8") and "깨진 글자" in saved["reason"]


def test_no_connection_is_not_an_empty_record(outage, monkeypatch):
    monkeypatch.setattr(ls.Config, "FIRESTORE_PROJECT_ID", "p")
    monkeypatch.setattr(ls.Config, "LEARNING_ENABLED", True)
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: None)
    outage.events = outage.mails(3)
    outage.run()
    assert not outage.judged
    monkeypatch.setattr(outage.st, "db", None)
    monkeypatch.setattr(outage.st, "_connect", lambda: None)
    assert outage.st.get_system_status()["unknown"]


def test_alert_is_not_repeated_when_it_cannot_be_recorded(outage):
    break_writes(outage.db)
    outage.st.mark_cost_alert_sent_today()
    outage.st.mark_spike_alert_sent_today()
    usage = outage.st.get_daily_usage()
    assert usage["cost_alert_sent"] and usage["spike_alert_sent"]


def test_half_read_history_is_not_remembered(outage):
    outage.db.failing = {("get", "daily_usage")}
    outage.st._recent_usage_cache = None
    assert outage.st.get_recent_daily_usages() == [] and not outage.st._recent_usage_cache
    outage.db.failing = set()
    outage.st.get_recent_daily_usages()
    assert outage.st._recent_usage_cache


def test_total_is_exact_with_many_threads_and_random_failures(monkeypatch):
    d, st, rnd = FakeFirestore(), ss.SettingsStore(), random.Random(7)
    monkeypatch.setattr(st, "db", d)
    for name in ("_unsaved", "_saving"):
        monkeypatch.setattr(st, name, ss.Counter())
    real = d.maybe_fail

    def sometimes(op, col):
        if op == "set" and rnd.random() < 0.3:
            raise RuntimeError("잠깐 실패")
        real(op, col)
    d.maybe_fail = sometimes
    ts = [threading.Thread(target=lambda: [st.increment_daily_usage(1, 0.0033, 1800, 240) for _ in range(25)]) for _ in range(12)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert st.get_daily_usage()["calls"] == 300 and st.get_monthly_usage()["calls"] == 300
    d.maybe_fail = real
    assert st.increment_daily_usage(1, 0.0033, 1800, 240)
    for col in ("daily_usage", "monthly_usage"):
        assert [(x["calls"], round(x["cost_usd"], 6), x["input_tokens"]) for x in d.docs(col).values()] == [(301, round(301 * 0.0033, 6), 301 * 1800)]
    assert not st._unsaved
