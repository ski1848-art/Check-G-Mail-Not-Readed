"""저장소가 고장 나도 AI 비용이 새지 않는다 (2026-12-28)

읽기는 되고 쓰기만 안 되면 쓴 비용이 적히지 않아 한도가 걸리지 않고, 판단 결과도 남지 않아 5분마다 같은 메일을
AI에 다시 보냈다. 판단 직후 '보냄 기록'을 읽다가 실패해도 같은 일이 생겼다. 실제 배치 코드에 고장을 내서 확인한다.
쓰기가 안 되는 동안에는 동시에 처리하던 것(최대 15통)까지만 AI를 부르고 멈춘다.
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
AT_ONCE = 15  # 배치 하나가 동시에 처리하는 메일 수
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
    st = ss.SettingsStore()
    batch.restart = lambda: [monkeypatch.setattr(*x) for x in (
        (st, "_unsaved", {}), (st, "_late", set()), (st, "_alerted", set()), (ls, "_unsaved_events", {}))]
    batch.restart()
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


EVERY = [ls.COLLECTION_EMAIL_EVENTS, "daily_usage", "monthly_usage", "usage_writes", "system_control", SENT, "bundle_queue", ls.COLLECTION_AI_FAILURE_RETRIES]


def test_healthy_storage_counts_each_mail_once(outage):
    outage.events = outage.mails(20)
    for _ in range(4):
        assert outage.run().json["status"] == "success"
    assert len(outage.judged) == 20 and outage.spent() == pytest.approx(20 * 0.0033) == pytest.approx(outage.spent("monthly_usage"))
    assert not outage.st._unsaved and not outage.st._late and not ls._unsaved_events


def test_nothing_can_be_written(outage):
    """메일마다 한 번만 판단한다. 두 번 가지 않게 알림은 미뤄지고, 고장이 풀리면 한 번씩 가고 비용도 빠짐없이 적힌다."""
    outage.events = outage.mails(20)
    break_writes(outage.db)
    replies = [outage.run() for _ in range(12)]
    paid = len(outage.judged)
    assert paid <= AT_ONCE and outage.spent() == 0 and not outage.slack.cards
    assert replies[-1].status_code == 500 and "저장소 문제" in replies[-1].json["message"] and not any("한도" in str(m) for m in outage.slack.ops)
    assert outage.st.get_daily_usage()["calls"] == paid and outage.st.get_monthly_usage()["cost_usd"] == pytest.approx(paid * 0.0033)
    outage.db.failing = set()
    outage.events = outage.events + outage.mails(1, "b")
    for _ in range(3):
        outage.run()
    assert sorted(outage.slack.cards) == sorted((u, e.message_id) for u in ("U1", "U2") for e in outage.events)
    assert len(outage.judged) == 21 and outage.spent() == pytest.approx(21 * 0.0033) == pytest.approx(outage.spent("monthly_usage"))
    assert len(outage.db.docs(ls.COLLECTION_EMAIL_EVENTS)) == 21 and not ls._unsaved_events and not outage.st._unsaved


def test_restarts_during_the_outage_cost_little(outage):
    """서버가 다시 켜지면 기억은 사라지지만, 켜질 때마다 메일 전부를 다시 판단하지는 않는다."""
    outage.events = outage.mails(100)
    break_writes(outage.db)
    for _ in range(4):
        outage.restart()
        for _ in range(3):
            outage.run()
    assert len(outage.judged) <= 4 * AT_ONCE


def test_writes_that_stop_in_the_middle_of_a_batch(outage, monkeypatch):
    outage.events, real = outage.mails(100), outage.st.increment_daily_usage

    def stops(*a, **k):
        if len(outage.judged) >= 30:
            break_writes(outage.db)
        return real(*a, **k)
    monkeypatch.setattr(outage.st, "increment_daily_usage", stops)
    for _ in range(5):
        outage.run()
    assert len(outage.judged) <= 30 + AT_ONCE and len(set(outage.judged)) == len(outage.judged)


@pytest.mark.parametrize("limit", [{"daily_limit_calls": 10}, {"daily_limit_cost_usd": 0.033}, {"monthly_limit_cost_usd": 0.033}])
def test_unsaved_usage_counts_toward_the_limits(outage, limit):
    status = {"enabled": True, "daily_limit_calls": 1000, "daily_limit_cost_usd": 5.0, "monthly_limit_cost_usd": 30.0, **limit}
    break_writes(outage.db)
    assert not outage.st.increment_daily_usage(10, 0.034, 18000, 2400)
    assert outage.st.is_system_enabled(status) == (False, ss.USAGE_UNKNOWN), "적지 못하는 동안에는 새 비용을 쓰지 않는다"
    assert True in (outage.st.check_daily_limit_exceeded(status)[0], outage.st.check_monthly_limit_exceeded(status)[0])
    outage.db.failing = set()
    enabled, reason = outage.st.is_system_enabled(status)
    assert not enabled and "한도 초과" in reason and outage.spent() == pytest.approx(0.034), "풀리면 먼저 적고 한도를 본다"


def test_usage_saved_while_reading_is_not_missed(outage, monkeypatch):
    """저장소를 읽는 사이에 다른 쪽이 막 적어도 합계가 실제보다 적게 보이면 안 된다."""
    st, d = outage.st, outage.db
    st._unsaved["1"] = (st._get_today_key(), {"calls": 5, "cost_usd": 0, "input_tokens": 0, "output_tokens": 0})
    real = d.maybe_fail

    def other_side_finishes(op, col):
        if (op, col) == ("get", "daily_usage"):
            st._unsaved.clear()  # 저장은 이 읽기 바로 뒤에 끝났다
        real(op, col)
    monkeypatch.setattr(d, "maybe_fail", other_side_finishes)
    assert st.get_daily_usage()["calls"] == 5


@pytest.mark.parametrize("broken", [("get", SENT), ("set", ls.COLLECTION_EMAIL_EVENTS)])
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
    monkeypatch.setattr(st, "_unsaved", {})
    monkeypatch.setattr(st, "_late", set())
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
    assert st.increment_daily_usage(1, 0.0033, 1800, 240) and st._save_late_usage()
    for col in ("daily_usage", "monthly_usage"):
        assert [(x["calls"], round(x["cost_usd"], 6), x["input_tokens"]) for x in d.docs(col).values()] == [(301, round(301 * 0.0033, 6), 301 * 1800)]
    assert not st._unsaved


def test_late_answers_are_not_added_twice(outage):
    """저장은 됐는데 응답만 늦으면 실패로 보여 다시 보낸다. 그때마다 더해지면 한도에 한참 못 미쳐도 알림이 멈춘다."""
    outage.db.failing = {("late", "daily_usage")}
    for i in range(6):
        outage.events = outage.events + outage.mails(3, f"r{i}-")
        assert outage.run().json["status"] == "success"
    assert len(outage.judged) == 18 and outage.st.get_daily_usage()["calls"] in (18, 18 + len(outage.st._late))
    outage.db.failing = set()
    outage.run()
    for col in ("daily_usage", "monthly_usage"):
        assert [d["calls"] for d in outage.db.docs(col).values()] == [18]


def test_usage_is_written_after_recovery_without_new_mail(outage):
    """한도에 걸렸거나 새 메일이 없어도, 저장소가 살아나면 기억해 둔 사용량을 적는다 (서버가 바뀌면 사라지므로)."""
    outage.limit(daily_limit_calls=1)
    outage.events = outage.mails(15)
    outage.db.failing = {("set", "daily_usage")}
    outage.run()
    paid = len(outage.judged)
    assert paid >= 1 and outage.spent() == 0
    outage.db.failing = set()
    assert outage.run().json["status"] == "skipped" and outage.spent() == pytest.approx(paid * 0.0033)
    outage.restart()
    outage.run()
    assert len(outage.judged) == paid


def test_mail_judged_again_is_not_judged_every_batch(outage, monkeypatch):
    """'무시'로 저장된 메일을 다시 판단했는데 적지 못하면, 옛 기록이 아니라 새 판단을 쓴다."""
    outage.events = outage.mails(3)
    decide = {"now": "silent"}
    monkeypatch.setattr(ls, "get_user_decision", lambda *a, **k: decide["now"])
    outage.run()
    assert not outage.judged and all(d["muted_only"] for d in outage.db.docs(ls.COLLECTION_EMAIL_EVENTS).values())
    decide["now"] = None  # 직원이 차단을 풀었다
    outage.db.failing = {("set", ls.COLLECTION_EMAIL_EVENTS), ("create", ls.COLLECTION_EMAIL_EVENTS)}
    for _ in range(6):
        outage.run()
    assert len(outage.judged) == 3
    outage.db.failing = set()
    outage.run()
    assert len(outage.judged) == 3 and not ls._unsaved_events
    assert all(d["final_category"] == "notify" for d in outage.db.docs(ls.COLLECTION_EMAIL_EVENTS).values())


@pytest.mark.parametrize("flag", ["manually_triggered", "manually_blocked"])
def test_what_the_admin_did_wins_over_the_remembered_judgment(outage, flag):
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    ref = outage.db.collection(ls.COLLECTION_EMAIL_EVENTS).document(ls.email_event_doc_id("<m@x>"))
    ref.set({"final_category": "silent", "created_at": now - timedelta(hours=1), flag: True})
    ls._unsaved_events["<m@x>"] = {"final_category": "notify", "created_at": now.replace(tzinfo=None)}
    assert ls.get_email_event("<m@x>")[flag] and not ls._unsaved_events


def test_admin_block_during_the_late_save_is_kept(outage, monkeypatch):
    """옛 기록을 읽은 뒤 새 판단으로 바꿔 적기 직전에 관리자가 차단했다면, 차단이 남아야 한다."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    ref = outage.db.collection(ls.COLLECTION_EMAIL_EVENTS).document(ls.email_event_doc_id("<m@x>"))
    ref.set({"final_category": "silent", "muted_only": True, "created_at": now - timedelta(hours=1)})
    ls._unsaved_events["<m@x>"] = {"final_category": "notify", "created_at": now.replace(tzinfo=None)}
    real, pressed = outage.db.write_option, []

    def admin_presses_first(last_update_time):
        if not pressed:
            pressed.append(ref.update({"manually_blocked": True}))
        return real(last_update_time)
    monkeypatch.setattr(outage.db, "write_option", admin_presses_first)
    assert ls.get_email_event("<m@x>")["manually_blocked"] and ref.get().to_dict()["final_category"] == "silent"
    assert not ls._unsaved_events
    ref.set({"final_category": "silent", "muted_only": True, "created_at": now - timedelta(hours=1)})
    ls._unsaved_events["<m@x>"] = {"final_category": "notify", "created_at": now.replace(tzinfo=None)}
    assert ls.get_email_event("<m@x>")["final_category"] == "notify"
    assert "muted_only" not in ref.get().to_dict() and not ls._unsaved_events, "옛 기록의 표시가 섞여 남지 않는다"


def test_newer_judgment_remembered_meanwhile_is_kept(outage):
    older, newer = {"final_category": "silent"}, {"final_category": "notify"}
    ls._unsaved_events["<m@x>"] = newer
    ls._forget("<m@x>", older)
    assert ls._unsaved_events["<m@x>"] is newer
    ls._forget("<m@x>", newer)
    assert not ls._unsaved_events


def test_mails_wait_for_a_short_catch_up_instead_of_being_held(outage, monkeypatch):
    """한 메일의 비용 저장이 잠깐 실패했다고 다른 메일들이 5분 뒤로 밀리면 안 된다. 계속 안 되면 줄 서서 기다리지도 않는다."""
    import time
    st, real, tries = outage.st, outage.st._save_usage, []
    outage.db.failing = {("create", "usage_writes")}
    assert not st.increment_daily_usage(1, 0.0033, 1800, 240)

    def slow(key, *a):
        tries.append(key)
        time.sleep(0.2)
        return real(key, *a)
    monkeypatch.setattr(st, "_save_usage", slow)

    def together(n=12):
        out = []
        ts = [threading.Thread(target=lambda: out.append(st._save_late_usage())) for _ in range(n)]
        t0 = time.time()
        [t.start() for t in ts], [t.join() for t in ts]
        return out, time.time() - t0
    results, took = together()
    assert results == [False] * 12 and took < 1 and len(tries) <= 3
    outage.db.failing = set()
    results, took = together()
    assert results == [True] * 12 and took < 1 and outage.st.get_daily_usage()["calls"] == 1


@pytest.mark.parametrize("bad", [None, "", "높음"])
def test_broken_threshold_falls_back_instead_of_stopping_every_mail(monkeypatch, bad):
    from app.config import Config
    from app.core.classifier import Classifier
    c = Classifier()
    monkeypatch.setattr(c.settings_store, "get_all_settings", lambda: {"score_threshold_notify": bad})
    assert c._get_filter_config()["score_threshold_notify"] == Config.SCORE_THRESHOLD_NOTIFY
    monkeypatch.setattr(c.settings_store, "get_all_settings", lambda: {"score_threshold_notify": "0.7"})
    assert c._get_filter_config()["score_threshold_notify"] == 0.7


def test_unreadable_limits_in_the_middle_hold_the_mail(outage, monkeypatch):
    """배치 도중 상태를 못 읽으면, 관리자가 낮춰 둔 한도나 일시 중지를 모른 채 기본 한도로 계속하지 않는다."""
    outage.limit(daily_limit_calls=1)
    outage.events, real, reads = outage.mails(20), outage.db.maybe_fail, []

    def fails_after_first(op, col):
        if (op, col) == ("get", "system_control"):
            reads.append(1)
            if len(reads) > 1:
                raise RuntimeError("down")
        real(op, col)
    monkeypatch.setattr(outage.db, "maybe_fail", fails_after_first)
    outage.run()
    assert not outage.judged


def test_broken_summary_still_counts_and_is_not_repeated(outage, monkeypatch):
    """요약을 받은 뒤 정리하다 오류가 나도 비용은 세고 판단은 저장한다 (알림은 요약 없이 간다)."""
    from app.core import classifier
    monkeypatch.setattr(classifier, "split_todo", lambda *a: 1 / 0)
    outage.events = outage.mails(4)
    for _ in range(4):
        outage.run()
    assert len(outage.judged) == 4 and outage.st.get_daily_usage()["calls"] == 4 and len(outage.slack.cards) == 8


def test_key_for_gmail_survives_a_failed_connection(monkeypatch):
    """저장소 연결에 실패해도 메일함용 열쇠(환경변수)는 되돌아와 있어야 다시 연결됐을 때 메일을 읽는다."""
    import os
    import google.auth
    from app.services.routing_store import RoutingStore
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", '{"test": 1}')
    monkeypatch.setattr(ss.Config, "FIRESTORE_PROJECT_ID", "p")
    monkeypatch.setattr(google.auth, "default", lambda *a, **k: 1 / 0)
    st, before = ss.SettingsStore(), ss.SettingsStore().db
    st._connect()
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == '{"test": 1}' and st.db is before
    monkeypatch.setattr(RoutingStore, "_instance", None, raising=False)
    RoutingStore()
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == '{"test": 1}'
