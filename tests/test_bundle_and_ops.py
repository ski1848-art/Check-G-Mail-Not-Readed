"""
2026-12-26 개선 회귀 테스트
  1. 같은 알림이 두 번 가지 않게 (보내기 직전 표시)
  2. 새벽 알림(급한 종류 제외)과 앱 심사 진행 소식을 아침에 모아 보내기
  3. 멈춤·메일함 읽기 실패를 운영자에게 알리기
  4. 차단 확인창 문구
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.services.learning_store as ls
import app.utils.state_store as state_mod
from app.core import business_mail as bm
from app.core.classifier import Classifier
from app.models import AnalysisResult, AnalysisSource, GmailEvent, ImportanceCategory, NotificationTarget
from app.services import ops_monitor as ops_mod
from app.services import settings_store as ss
from app.services.bundle_service import BundleService, build_bundle_message, last_bundle_time
from app.services.slack_service import build_silence_confirm
from tests.fake_firestore import FakeFirestore

APPLE = "no_reply@email.apple.com"
UTC = timezone.utc
PROCESSED = "processed_notifications"
kst = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=timezone(timedelta(hours=9)))
user = lambda uid: NotificationTarget(target_id=uid, target_type="user")


def _event(subject="견적 문의", mid="<m1@x>", sender="kim@x.com", owner="team@example.com", at=None):
    return GmailEvent(timestamp=at or kst(25, 20), message_id=mid, subject=subject, sender=sender, owner=owner, event_type="UNREAD")


@pytest.fixture
def db(monkeypatch):
    d = FakeFirestore()
    monkeypatch.setattr(state_mod, "_get_firestore_client", lambda: d)
    monkeypatch.setattr(state_mod, "time", SimpleNamespace(sleep=lambda s: None))
    return d


@pytest.fixture
def store(db):
    return state_mod.FirestoreStateStore()


class _Slack:
    """실제 전송 자리. fail에 든 사람에게는 실패한다."""

    def __init__(self):
        self.cards, self.messages, self.ops, self.fail = [], [], [], set()
        self.lock, self.slow = threading.Lock(), 0

    def deliver(self, targets, event, analysis):
        time.sleep(self.slow)
        with self.lock:
            ok = [t for t in targets if t.target_id not in self.fail]
            self.cards += [(t.target_id, event.message_id) for t in ok]
            return ok

    def send_message(self, target, text, blocks):
        if target.target_id in self.fail:
            return False
        self.messages.append((target.target_id, text, blocks))
        return True

    def send_operator_dm(self, recipient, title, lines):
        if "ops" in self.fail:
            return False
        self.ops.append((title, "\n".join(lines)))
        return True


@pytest.fixture
def world(monkeypatch, db, store):
    """main의 처리 흐름에 가짜 저장소·Slack만 끼운 것 (중복 방지·묶음·운영자 알림은 진짜 코드)."""
    from app import main

    class World:
        users, owners = ["U1", "U2"], None
    w = World()
    w.db, w.store, w.slack, w.main = db, store, _Slack(), main
    w.prefs, w.classified = [], []
    w.bundles, w.ops = BundleService(store, w.slack), ops_mod.OpsMonitor(store, w.slack)
    w.at = kst(25, 20)  # 처리하는 시각 (새벽 규칙이 시험을 돌리는 시각에 따라 달라지지 않게)
    monkeypatch.setattr(BundleService, "_now", staticmethod(lambda: w.at.astimezone(UTC)))
    monkeypatch.setattr(main, "state_store", store)
    monkeypatch.setattr(main, "slack_service", w.slack)
    monkeypatch.setattr(main, "bundle_service", w.bundles)
    monkeypatch.setattr(main, "ops_monitor", w.ops)
    monkeypatch.setattr(ls, "_get_firestore_client", lambda: db)
    monkeypatch.setattr(ls, "_unsaved_events", {})
    monkeypatch.setattr(ls, "get_user_preferences", lambda uid: [p for p in w.prefs if p["user_id"] == uid])
    monkeypatch.setattr(main.router, "get_targets", lambda e: [user(u) for u in w.users])
    monkeypatch.setattr(main, "_record_llm_usage", lambda u: None)
    monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self, status=None: (True, ""))

    def summarize(e):
        w.classified.append(("요약", e.subject))
        return "• 요약 첫째 줄입니다", {"input_tokens": 1}

    def analyze(e, muted=None, noreply_kind=None):
        w.classified.append(("판단", e.subject))
        return AnalysisResult(score=0.9, category=ImportanceCategory.NOTIFY, reason="AI", source=AnalysisSource.LLM)
    monkeypatch.setattr(main.classifier.llm_service, "summarize_email", summarize)
    monkeypatch.setattr(main.classifier.llm_service, "analyze_email", analyze)
    monkeypatch.setattr(main.classifier, "_get_filter_config", lambda: {
        "blacklist_domains": [], "whitelist_domains": [], "spam_keywords": ["광고"], "urgent_keywords": ["긴급"],
        "noreply_patterns": ["noreply@"], "score_threshold_notify": 0.7})
    return w


# ── 1. 같은 알림이 두 번 가지 않게 ─────────────────────────
def test_only_one_side_can_claim_and_failure_gives_it_back(store):
    assert store.claim("<m@x>", "U1") is True
    assert store.claim("<m@x>", "U1") is False and store.is_processed("<m@x>", "U1")
    assert store.claim("<m@x>", "U2") is True, "사람마다 따로"
    store.release("<m@x>", "U1")
    assert not store.is_processed("<m@x>", "U1") and store.claim("<m@x>", "U1") is True
    store.mark_processed("<m@x>", "U1", sender="a", subject="s")
    assert store.claim("<m@x>", "U1") is False and store.is_duplicate_by_content("a", "s", "U1")


def test_records_from_before_this_change_still_count_as_sent(store, db):
    db.collection(PROCESSED).document(store._make_doc_id("<old@x>", "U1")).set({"message_id": "<old@x>", "target_id": "U1", "processed_at": "2026-12-20"})
    assert store.is_processed("<old@x>", "U1") and store.claim("<old@x>", "U1") is False


def _age_claims(db, minutes):
    for (col, key), (data, t) in list(db.rows.items()):
        if data.get("status") == "sending":
            data["claimed_at"] = (datetime.utcnow() - timedelta(minutes=minutes)).isoformat()


def test_claim_left_by_a_dead_server_is_taken_over_by_exactly_one(store, db):
    store.claim("<m@x>", "U1")
    _age_claims(db, 9)
    assert store.claim("<m@x>", "U1") is False
    _age_claims(db, 11)
    assert not store.is_processed("<m@x>", "U1"), "빠진 알림이 되지 않게 다시 보낼 대상으로 본다"
    got, gate = [], threading.Barrier(8)

    def go():
        gate.wait()
        got.append(store.claim("<m@x>", "U1"))
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert got.count(True) == 1 and None not in got


def test_takeover_gives_way_when_another_server_was_faster(store, monkeypatch, db):
    store.claim("<m@x>", "U1")
    _age_claims(db, 11)
    other, real = state_mod.FirestoreStateStore(), store._claim_expired

    def other_first(data):  # 내가 읽은 뒤 쓰기 전에 다른 서버가 먼저 이어받은 순간
        monkeypatch.setattr(store, "_claim_expired", real)
        assert other.claim("<m@x>", "U1") is True
        return real(data)
    monkeypatch.setattr(store, "_claim_expired", other_first)
    assert store.claim("<m@x>", "U1") is False


def test_same_mail_in_many_mailboxes_at_once_is_sent_once(world):
    world.slack.slow = 0.02
    ts = [threading.Thread(target=world.main.process_single_event, args=(_event(owner=f"box{i}@x.com"),)) for i in range(10)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert sorted(world.slack.cards) == [("U1", "<m1@x>"), ("U2", "<m1@x>")]


def test_saved_record_failure_does_not_resend_and_heals(world, db):
    db.failing = {("set", PROCESSED)}
    for _ in range(3):
        world.main.process_single_event(_event())
        _age_claims(db, 60)
    assert len(world.slack.cards) == 2, "보냄 기록을 못 남겨도 같은 서버는 다시 보내지 않는다"
    db.failing = set()
    world.main.process_single_event(_event())
    assert [d["status"] for d in db.docs(PROCESSED).values()] == ["sent", "sent"] and len(world.slack.cards) == 2


def test_nothing_is_sent_when_the_claim_cannot_be_written_then_sent_later(world, db):
    db.failing = {("create", PROCESSED)}
    world.main.process_single_event(_event())
    assert world.slack.cards == []
    db.failing = set()
    world.main.process_single_event(_event())
    assert len(world.slack.cards) == 2


def test_claim_whose_reply_was_lost_is_still_mine(store, db, monkeypatch):
    """저장은 됐는데 응답이 끊겨 라이브러리가 다시 시도하면 '이미 있음'이 온다 → 내 표시이므로 보내야 한다."""
    from tests import fake_firestore as ff
    real = ff._Ref.create

    def twice(self, data):
        real(self, data)
        real(self, data)
    monkeypatch.setattr(ff._Ref, "create", twice)
    assert store.claim("<m@x>", "U1") is True


def test_failed_or_crashed_send_is_retried_next_batch(world, monkeypatch):
    world.slack.fail = {"U1"}
    world.main.process_single_event(_event())
    assert world.slack.cards == [("U2", "<m1@x>")]
    world.slack.fail = set()
    world.main.process_single_event(_event())
    assert sorted(world.slack.cards) == [("U1", "<m1@x>"), ("U2", "<m1@x>")]

    monkeypatch.setattr(world.slack, "deliver", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        world.main.process_single_event(_event("다른 문의", mid="<m2@x>"))
    assert not world.store.is_processed("<m2@x>", "U1")


def test_file_store_used_in_development_also_claims(tmp_path):
    f = state_mod.FileStateStore(str(tmp_path / "state.json"))
    assert f.claim("<f@x>", "U1") is True and f.claim("<f@x>", "U1") is False
    f.release("<f@x>", "U1")
    assert f.claim("<f@x>", "U1") is True
    f.mark_processed("<f@x>", "U1")
    assert f.claim("<f@x>", "U1") is False


def test_late_failure_does_not_erase_another_servers_sent_record(store, db):
    """10분 넘게 멈췄던 서버가 뒤늦게 실패해도, 이어받은 서버의 '보냄'·'보내는 중' 기록은 그대로다."""
    other = state_mod.FirestoreStateStore()
    for finish in (False, True):
        mid = f"<late{finish}@x>"
        assert store.claim(mid, "U1") is True
        _age_claims(db, 11)
        assert other.claim(mid, "U1") is True
        if finish:
            other.mark_processed(mid, "U1")
        store.release(mid, "U1")
        assert other.is_processed(mid, "U1") and store.claim(mid, "U1") is False


# ── 2. 앱 심사 소식 모아 보내기 ────────────────────────────
APP = "캐시충전 - 폰충전, 리워드앱, 방치형 앱테크"
PROGRESS = [
    (f"Review of your {APP} (iOS) submission is complete.", "심사 완료"),
    (f'The status of your (iOS) app, {APP}, is now "Ready For Review"', "제출 준비됨"),
    (f'The status of your (iOS) app, {APP}, is now "Waiting for Review"', "심사 대기"),
    (f'The status of your (iOS) app, {APP}, is now "In Review"', "심사 중"),
    (f'The status of your (iOS) app, {APP}, is now "Processing for Distribution"', "출시 처리 중"),
    (f'The status of your (iOS) app, {APP}, is now "Prepare for Submission"', "제출 준비 중"),
    (f'The status of your (iOS) app, {APP}, is now "Developer Rejected"', "우리가 심사를 취소함"),
    (f'Your app, {APP}, is "Ready for Distribution".', "스토어 출시 완료"),
    (f"App Store Connect: Version 1.2.16 (207) for {APP} has completed processing.", "새 버전 올리기 완료 (1.2.16)"),
]
PROBLEMS = [
    f"There's an issue with your {APP} (iOS) submission.", f"There’s an issue with your {APP} (iOS) submission.",
    f"You have a message from App Review about {APP} (iOS).", f"The uploaded build for {APP} has one or more issues.",
    f'The status of your (iOS) app, {APP}, is now "Pending Developer Release"',
    f'The status of your (iOS) app, {APP}, is now "Rejected"', f'The status of your (iOS) app, {APP}, is now "Metadata Rejected"',
    f'The status of your (iOS) app, {APP}, is now "Invalid Binary"', f'Your app, {APP}, is "Removed from Sale".',
]


@pytest.mark.parametrize("subject,label", PROGRESS)
def test_progress_news_is_bundled_without_any_ai(world, subject, label):
    assert bm.classify_app_review(APPLE, subject) == (bm.BUNDLE, label, APP)
    r = world.main.classifier.classify(_event(subject, sender=APPLE))
    assert r.bundle and r.category == ImportanceCategory.NOTIFY and world.classified == []


@pytest.mark.parametrize("subject", PROBLEMS)
def test_problems_and_things_to_do_are_sent_at_once(world, subject):
    world.main.process_single_event(_event(subject, sender=APPLE))
    assert len(world.slack.cards) == 2 and world.db.docs("bundle_queue") == {}
    assert world.classified == [("요약", subject)]


@pytest.mark.parametrize("subject,sender", [
    (f'The status of your (iOS) app, {APP}, is now "Some New Status"', APPLE), ("Your agreement will expire soon", APPLE),
    (f"Re: Review of your {APP} (iOS) submission is complete.", APPLE), (PROGRESS[0][0], "someone@x.com"), ("", APPLE), (None, APPLE),
])
def test_unknown_wording_or_sender_is_never_held_back(world, subject, sender):
    assert bm.classify_app_review(sender, subject) is None and not bm.is_bundled(sender, subject)
    world.main.process_single_event(_event(subject, sender=sender))
    assert len(world.slack.cards) == 2


def test_admin_urgent_keyword_still_wins(world):
    r = world.main.classifier.classify(_event('The status of your (iOS) app, 긴급출동, is now "In Review"', sender=APPLE))
    assert not r.bundle and "무조건 알림 키워드" in r.reason


def _fill(world, n=3, at=None, uid="U1", start=0):
    """실제 처리 흐름으로 쌓는다 (받은 시각은 기본 전날 저녁)."""
    world.users = [uid]
    for i in range(start, start + n):
        world.main.process_single_event(_event(PROGRESS[i % len(PROGRESS)][0], mid=f"<a{i}@apple>", sender=APPLE, at=(at or kst(25, 20)) + timedelta(minutes=30 * i)))


def test_bundle_goes_out_once_at_nine_thirty(world):
    _fill(world)
    assert world.slack.cards == [] and len(world.db.docs("bundle_queue")) == 3
    assert all(d["bundled"] for d in world.db.docs("email_events").values())
    assert world.bundles.send_due(kst(26, 9, 29)) == 0 and world.slack.messages == []
    assert world.bundles.send_due(kst(26, 9, 30)) == 3
    uid, title, blocks = world.slack.messages[0]
    text = blocks[1]["text"]["text"]
    assert uid == "U1" and title == "앱 심사 소식 3통" and text.startswith(f"*[앱 심사] {APP}*")
    assert [l.split("  ")[0] for l in text.split("\n")[1:]] == ["• 어제 20:00", "• 어제 20:30", "• 어제 21:00"]
    assert "심사 완료" in text and "rfc822msgid:a0@apple|메일 보기>" in text
    assert world.db.docs("bundle_queue") == {}
    # 아직 안 읽은 메일이라 다음 배치에도 다시 보이지만 또 쌓이거나 가지 않는다
    world.main.process_single_event(_event(PROGRESS[0][0], mid="<a0@apple>", sender=APPLE))
    assert world.db.docs("bundle_queue") == {} and world.bundles.send_due(kst(27, 9, 30)) == 0 and len(world.slack.messages) == 1


def test_mail_after_the_bundle_waits_for_tomorrow(world):
    _fill(world, 1, at=kst(26, 9, 31))
    assert world.bundles.send_due(kst(26, 23, 50)) == 0
    assert world.bundles.send_due(kst(27, 9, 34)) == 1


def test_repeated_batches_queue_the_same_mail_once(world):
    for _ in range(3):
        world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE))
    assert len(world.db.docs("bundle_queue")) == 2 and world.slack.cards == [], "U1·U2 한 통씩"


def test_server_down_at_bundle_time_or_slack_failure_is_sent_later(world):
    _fill(world)
    world.slack.fail = {"U1"}
    assert world.bundles.send_due(kst(26, 11)) == 0 and len(world.db.docs("bundle_queue")) == 3
    world.slack.fail = set()
    assert world.bundles.send_due(kst(26, 11, 5)) == 3 and len(world.slack.messages) == 1


def test_overlapping_batches_send_one_bundle(world, monkeypatch):
    _fill(world, 5)
    send = world.slack.send_message
    monkeypatch.setattr(world.slack, "send_message", lambda *a: (time.sleep(0.03), send(*a))[1])
    ts = [threading.Thread(target=world.bundles.send_due, args=(kst(26, 9, 30),)) for _ in range(6)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(world.slack.messages) == 1


def test_one_persons_failure_does_not_block_others(world):
    _fill(world, 2, uid="U1")
    _fill(world, 2, uid="U2", start=2)
    world.slack.fail = {"U1"}
    assert world.bundles.send_due(kst(26, 9, 30)) == 2 and [m[0] for m in world.slack.messages] == ["U2"]


def test_queue_records_left_after_sending_are_not_sent_again(world, db):
    _fill(world)
    db.failing = {("delete", "bundle_queue")}
    world.bundles.send_due(kst(26, 9, 30))
    db.failing = set()
    _age_claims(db, 60)
    world.bundles.send_due(kst(26, 9, 35))
    ids = [part for m in world.slack.messages for part in str(m[2]).split("rfc822msgid:")[1:]]
    assert len(ids) == 3 and db.docs("bundle_queue") == {}, "한 통씩만"


def test_unreadable_record_is_not_taken_as_not_sent(world, db):
    """'이미 보냄' 기록을 못 읽었을 때 안 보낸 것으로 여기면 묶음이 다음 날 또 간다."""
    _fill(world, 1)
    assert world.bundles.send_due(kst(26, 9, 30)) == 1
    db.failing = {("get", PROCESSED)}
    with pytest.raises(Exception):
        world.main.process_single_event(_event(PROGRESS[0][0], mid="<a0@apple>", sender=APPLE))
    assert db.docs("bundle_queue") == {}


def test_bundle_whose_sent_record_could_not_be_saved_is_not_sent_by_another_server(world, db, monkeypatch):
    """'보냄' 기록만 실패하고 대기열은 지워지면, 다른 서버가 안 읽은 메일을 다시 쌓아 묶음이 또 갔다."""
    _fill(world, 1)
    db.failing = {("set", PROCESSED)}
    assert world.bundles.send_due(kst(26, 9, 30)) == 1
    db.failing = set()
    other = state_mod.FirestoreStateStore()
    bundles = BundleService(other, world.slack)
    monkeypatch.setattr(world.main, "state_store", other)
    monkeypatch.setattr(world.main, "bundle_service", bundles)
    for minute in (30, 35, 40):
        world.main.process_single_event(_event(PROGRESS[0][0], mid="<a0@apple>", sender=APPLE))
        bundles.send_due(kst(26, 9, minute))
    assert len(world.slack.messages) == 1 and db.docs("bundle_queue") == {}
    assert other.is_sent("<a0@apple>", "U1")


def test_blocked_or_already_received_while_waiting_is_left_out(world):
    _fill(world, 3)
    world.prefs.append({"user_id": "U1", "sender": APPLE, "subject_pattern": ls.extract_email_type_pattern(PROGRESS[0][0]),
                        "original_subject": PROGRESS[0][0], "preference": "silent"})
    world.store.mark_processed("<a1@apple>", "U1")
    assert world.bundles.send_due(kst(26, 9, 30)) == 1
    assert "a2@apple" in str(world.slack.messages) and "a0@apple" not in str(world.slack.messages)
    assert world.db.docs("bundle_queue") == {}


def test_person_set_to_keep_receiving_gets_it_now_others_in_bundle(world):
    s = PROGRESS[0][0]
    world.prefs.append({"user_id": "U2", "sender": APPLE, "subject_pattern": ls.extract_email_type_pattern(s), "preference": "notify"})
    for _ in range(2):
        world.main.process_single_event(_event(s, sender=APPLE))
    assert world.slack.cards == [("U2", "<m1@x>")]
    assert [d["target_id"] for d in world.db.docs("bundle_queue").values()] == ["U1"]


def _pref(subject, preference="silent", uid="U1", **extra):
    return {"user_id": uid, "sender": APPLE, "subject_pattern": ls.extract_email_type_pattern(subject), "original_subject": subject,
            "preference": preference, "created_at": datetime.utcnow().isoformat(), **extra}


STATUS = 'The status of your (iOS) app, {}, is now "{}"'
OLD_FORMAT = {"subject_pattern": STATUS.format(APP, "In Review"), "original_subject": None}


@pytest.mark.parametrize("extra", [{}, OLD_FORMAT])
@pytest.mark.parametrize("app", [APP, "다른 앱"])
def test_blocking_progress_news_does_not_block_things_to_do(world, app, extra):
    """앱 상태 메일은 제목 앞 30자가 모두 같아, 하나를 끄면 '출시 버튼을 눌러야 함'까지 꺼졌다."""
    world.users, world.prefs = ["U1"], [_pref(STATUS.format(APP, "In Review"), **extra)]
    for i, status in enumerate(["Pending Developer Release", "Invalid Binary", "Rejected"]):
        world.main.process_single_event(_event(STATUS.format(app, status), sender=APPLE, mid=f"<p{i}@x>"))
    assert len(world.slack.cards) == 3
    if not extra:
        world.main.process_single_event(_event(STATUS.format(app, "Waiting for Review"), sender=APPLE, mid="<w@x>"))
        assert world.db.docs("bundle_queue") == {}, "진행 소식은 계속 꺼져 있다"


def test_blocking_one_kind_of_problem_leaves_the_rest(world):
    world.users, world.prefs = ["U1"], [_pref(STATUS.format(APP, "Pending Developer Release"))]
    for i, status in enumerate(["Pending Developer Release", "Invalid Binary", "In Review"]):
        world.main.process_single_event(_event(STATUS.format("다른 앱", status), sender=APPLE, mid=f"<p{i}@x>"))
    assert world.slack.cards == [("U1", "<p1@x>")] and [d["message_id"] for d in world.db.docs("bundle_queue").values()] == ["<p2@x>"]


def test_blocking_two_kinds_keeps_both_and_undo_frees_only_one(world, monkeypatch):
    """앱 상태 메일의 지정을 한 문서에 저장해, '출시 대기'를 끄면 먼저 끈 '진행 소식'이 되살아났다."""
    progress, release, broken = (STATUS.format(APP, s) for s in ("In Review", "Pending Developer Release", "Invalid Binary"))
    saved = lambda: list(world.db.docs(ls.COLLECTION_USER_FEEDBACK).values())
    seen = lambda: [ls.get_user_decision("U1", APPLE, s, saved()) for s in (progress, release, broken)]
    for subject in (progress, release, broken):
        assert ls.save_user_silent_preference("U1", APPLE, subject)
    assert seen() == ["silent"] * 3
    assert ls.delete_user_silent_preference("U1", APPLE, release)
    assert seen() == ["silent", None, "silent"]
    assert ls.delete_user_silent_preference("U1", APPLE, progress)
    assert seen() == [None, None, "silent"]


def test_block_saved_before_this_change_can_still_be_undone(world):
    import hashlib
    release = STATUS.format(APP, "Pending Developer Release")
    old = _pref(release)
    key = hashlib.sha256(f"U1_{APPLE}_{old['subject_pattern']}".encode()).hexdigest()[:32]
    world.db.collection(ls.COLLECTION_USER_FEEDBACK).document(key).set(old)
    assert ls.delete_user_silent_preference("U1", APPLE, release)
    assert world.db.docs(ls.COLLECTION_USER_FEEDBACK) == {}


def test_unknown_app_status_is_not_blocked_by_progress_news_and_does_not_block_others(world):
    """처음 보는 상태는 사람이 할 일일 수 있다. 유형이 같다고 조용히 막으면 안 된다."""
    unknown, release = STATUS.format(APP, "Waiting For Something New"), STATUS.format(APP, "Pending Developer Release")
    assert ls.get_user_decision("U1", APPLE, unknown, [_pref(STATUS.format(APP, "In Review"))]) is None
    assert ls.get_user_decision("U1", APPLE, release, [_pref(unknown)]) is None
    assert ls.get_user_decision("U1", APPLE, unknown, [_pref(unknown)]) == "silent"


def test_keep_receiving_a_problem_kind_does_not_unbundle_progress(world):
    world.users, world.prefs = ["U1"], [_pref(STATUS.format(APP, "Pending Developer Release"), "notify")]
    world.main.process_single_event(_event(STATUS.format(APP, "In Review"), sender=APPLE))
    assert world.slack.cards == [] and len(world.db.docs("bundle_queue")) == 1


def test_waiting_mails_do_not_pour_out_when_keep_receiving_is_set_later(world):
    _fill(world, 5)
    world.prefs = [_pref(PROGRESS[i][0], "notify", notify_since=datetime.utcnow().isoformat()) for i in range(5)]
    for i in range(5):
        world.main.process_single_event(_event(PROGRESS[i][0], mid=f"<a{i}@apple>", sender=APPLE))
    assert world.slack.cards == [] and len(world.db.docs("bundle_queue")) == 5
    world.main.process_single_event(_event(PROGRESS[1][0], mid="<new@apple>", sender=APPLE))
    assert world.slack.cards == [("U1", "<new@apple>")], "그 뒤에 온 메일부터 바로"
    assert [d.get("sent_at_once") for d in world.db.docs("email_events").values()].count(True) == 1


def test_mail_from_just_before_the_bundle_is_not_held_until_tomorrow(world):
    _fill(world, 1, at=kst(26, 8, 58))
    assert world.bundles.send_due(kst(26, 9, 33)) == 1


def test_person_who_left_the_mailbox_while_waiting_is_left_out(world, monkeypatch):
    from app.services.routing_store import RoutingStore
    routes = {}
    monkeypatch.setattr(RoutingStore, "get_all_monitored_emails", lambda self: list(routes))
    monkeypatch.setattr(RoutingStore, "get_targets_for_gmail", lambda self, e: [user(u) for u in routes.get(e, [])])
    _fill(world, 1, uid="U1")
    assert world.bundles.send_due(kst(26, 9, 30)) == 1, "설정을 못 읽었으면(빈 목록) 빼지 않는다"
    _fill(world, 2, uid="U1", start=1)
    _fill(world, 1, uid="U2", start=3)
    routes["team@example.com"] = ["U2"]
    assert world.bundles.send_due(kst(27, 9, 30)) == 1 and world.slack.messages[-1][0] == "U2"
    assert world.db.docs("bundle_queue") == {}


def test_admin_block_reaches_everyone_waiting_for_the_same_mail(world):
    for uid, box in (("U1", "a@x.com"), ("U2", "b@x.com")):  # 같은 메일이 두 메일함에 따로 온 경우
        world.users = [uid]
        world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE, owner=box))
    r = world.main.app.test_client().post("/block-notification", json={"email_id": "<m1@x>"})
    assert r.status_code == 200 and sorted(d["user_id"] for d in world.db.docs("user_feedback").values()) == ["U1", "U2"]


def test_manual_send_is_marked_as_sent_at_once(world):
    world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE))
    r = world.main.app.test_client().post("/trigger-notification", json={"email_id": "<m1@x>", "learn": False})
    event = next(iter(world.db.docs("email_events").values()))
    assert r.status_code == 200 and event["bundled"] and event["sent_at_once"] and len(world.slack.cards) == 2
    assert world.bundles.send_due(kst(27, 9, 30)) == 0, "이미 받은 메일은 묶음에서 뺀다"


def test_queue_failure_is_retried_next_batch(world, db):
    db.failing = {("create", "bundle_queue")}
    with pytest.raises(Exception):
        world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE))
    db.failing = set()
    world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE))
    assert len(db.docs("bundle_queue")) == 2


def test_without_storage_progress_news_is_sent_right_away(world, monkeypatch, tmp_path):
    f = state_mod.FileStateStore(str(tmp_path / "s.json"))
    monkeypatch.setattr(world.main, "state_store", f)
    monkeypatch.setattr(world.main, "bundle_service", BundleService(f, world.slack))
    world.main.process_single_event(_event(PROGRESS[0][0], sender=APPLE, mid="<local@x>"))
    assert len(world.slack.cards) == 2


def test_permanently_unreachable_person_is_given_up_after_days(world):
    _fill(world, 2)
    world.slack.fail = {"U1"}
    # 오래 멈췄다 다시 켜진 뒤 첫 전송이 실패해도 버리지 않는다 — 처음 실패한 때부터 잰다
    first = kst(31, 9, 30)
    world.bundles.send_due(first)
    world.bundles.send_due(first + timedelta(days=7))
    assert len(world.db.docs("bundle_queue")) == 2
    world.bundles.send_due(first + timedelta(days=7, minutes=5))
    assert world.db.docs("bundle_queue") == {}


def test_big_bundle_fits_slack_limits_and_loses_nothing(world):
    _fill(world, 95, at=kst(23, 10))
    assert world.bundles.send_due(kst(26, 9, 30)) == 95
    assert [m[1] for m in world.slack.messages] == [f"앱 심사 소식 95통 ({i}/3)" for i in (1, 2, 3)]
    for _, _, blocks in world.slack.messages:
        assert len(blocks) <= 50 and all(len(b["text"]["text"]) <= 3000 for b in blocks if b["type"] == "section")
    assert str(world.slack.messages).count("메일 보기") == 95


def test_same_news_from_several_mailboxes_is_one_line_and_text_is_escaped():
    row = lambda i, m, s=PROGRESS[0][0]: {"message_id": f"<{i}@a>", "sender": APPLE, "subject": s, "received_at": kst(25, 20, m), "owner": f"box{i}@x.com"}
    evil = 'Review of your <https://evil|클릭> & <!channel> (iOS) submission is complete.'
    _, blocks = build_bundle_message([row(1, 0), row(2, 1), row(3, 30), row(4, 31, evil)], "제목", kst(26, 9, 30))
    text = "\n".join(b["text"]["text"] for b in blocks if b["type"] == "section")
    assert text.count("심사 완료") == 3 and "(2통)" in text
    assert "<https://evil" not in text and "<!channel>" not in text and "&lt;!channel&gt;" in text


def test_resubmission_from_the_same_mailbox_keeps_the_last_status():
    row = lambda i, m, status: {"message_id": f"<{i}@a>", "sender": APPLE, "subject": STATUS.format(APP, status), "received_at": kst(25, 15, m), "owner": "a@x.com"}
    _, blocks = build_bundle_message([row(1, 0, "Waiting for Review"), row(2, 3, "Developer Rejected"), row(3, 6, "Waiting for Review")], "제목", kst(26, 9, 30))
    lines = blocks[1]["text"]["text"].split("\n")
    assert "15:06" in lines[-1] and "심사 대기" in lines[-1]


@pytest.mark.parametrize("now,expected", [(kst(26, 9, 30), kst(26, 9, 30)), (kst(26, 9, 29), kst(25, 9, 30)), (kst(26, 0, 1), kst(25, 9, 30)), (kst(26, 23), kst(26, 9, 30))])
def test_last_bundle_time(now, expected):
    assert last_bundle_time(now.astimezone(UTC)) == expected


# ── 새벽 알림 ─────────────────────────────────────────────
URGENT = [
    ("인증번호", ["055541 is your verification code", "[알리고 문자] 로그인 이중인증 인증번호", "Your Vercel security code: 180185",
              "로그인 코드: 482913", "Your code: 482913", "로그인 링크", "Magic link to sign in", "일회용 비밀번호 안내", "Verify your email address", "ワンタイムパスワードのお知らせ"]),
    ("보안 경고", ["Alert:  Suspicious login", "[Action Required] Irregular Activity Detected for Your AWS Access Key", "새로운 환경에서 로그인 되었습니다.",
                "New sign-in to your OpenAI account", "Security alert: new trusted device added", "[다나와] 개인정보 유출(의심) 사고 관련 안내", "해외 IP에서 로그인 시도가 있었습니다",
                "[2차 공지] FitCloud 침해사고 관련 통지문", "Your password has been changed", "비밀번호가 변경되었습니다", "不正アクセスのお知らせ",
                "New device signed in to your Higgsfield AI account", "새 기기로 계정에 로그인했습니다.", "Your account was accessed from a new device", "Google API Key exposed on GitHub",
                "Your OpenAI API key has been leaked", "평소와 다른 위치에서 로그인", "Apple 계정 암호가 재설정되었습니다.", "Your account has been locked", "계정이 잠겼습니다",
                "로그인 시도가 차단되었습니다", "Reset your password", "개인정보 유출 사고 및 재발 방지 안내",
                "Windows 기기에서 새로 로그인했습니다", "로그인 제한 안내", "Your Apple ID was used to sign in to iCloud on a new device", "2단계 인증이 해제되었습니다", "Two-factor authentication disabled",
                "악성코드가 감지되었습니다", "API 키가 노출되었습니다", "新しいデバイスからのログイン"]),
    ("결제 문제", ["Payment Method Failure – Campaign Delivery at Risk", "[Supabase] Action Required: Payment Failure And Pending Shutdown", "Your payment was declined",
                "카드 결제에 실패했습니다", "[카페24] 자동결제 실패 안내", "출금 실패 안내", "카드 승인거절 알림", "Your Supabase invoice is overdue", "$20.00 payment to Supabase was unsuccessful",
                "Google Ads: 결제가 거부되었습니다", "Your payment could not be processed", "결제를 처리하지 못했습니다", "결제 승인이 되지 않았습니다", "비즈머니 자동충전 실패 안내", "정산 지급 실패 안내",
                "Action required: update your payment method", "Your subscription could not be renewed", "[카페24] 호스팅 요금 미납 안내", "비즈머니 잔액 부족으로 광고가 중단되었습니다", "お支払い方法のエラー",
                "Your payment didn't go through", "Invoice past due", "Your card has expired", "결제가 완료되지 않았습니다", "결제가 정상적으로 처리되지 않았습니다", "카드 유효기간 만료 안내", "API 크레딧이 소진되었습니다"]),
    ("긴급", ["[긴급작업공지] LGU+ 휴대폰결제 서비스 작업 시작", "[장애공지] LGU+ 휴대폰결제 간헐적 서비스 장애", "★【至急】差替え修正をお願いします★", "URGENT: Request to Reduce Seats",
             "[조치 필요] Claude API 액세스가 비활성화되었습니다", "Your ad account has been disabled", "서버 다운 알림", "광고 계정이 정지되었습니다", "광고 계정이 제한되었습니다", "Your ad account has been restricted", "Account suspended",
             "서버가 다운되었습니다", "사이트가 먹통입니다", "서비스가 중단되었습니다", "Monitor is DOWN: shop.example.com", "[스마트스토어] 판매 정지 안내", "도메인이 만료되었습니다",
             "Your Supabase Project mission-bingo has been paused.", "[긴급] 제안서 제출 요청",
             "급합니다! 확인 부탁드려요", "[급] 상세페이지 수정 요청", "Google Ads: 광고 게재가 중지되었습니다", "Your ads have stopped running", "서버가 응답하지 않습니다", "사이트 접속이 안됩니다", "アカウントが停止されました"]),
]
CAN_WAIT = [
    "정산금액 입금 완료 안내입니다.", "견적 문의", "11월 세금계산서 발행 안내", "협업 제안 드립니다", "[트렌드쇼퍼 긴급구좌] 협업 제안 드립니다.", "(광고) 긴급 안내", "장애인의 날 기념 안내",
    "결제 완료 안내", "결제 실패율 리포트", "로그인 화면 시안 전달드립니다", "Payment received", "[NHN Domain] 도메인명 기간연장 안내", "障害者雇用のご案内", "", None,
    "Non-urgent update", "긴급하지 않은 일반 안내", "결제 오류율 리포트", "발달장애 교육 안내", "장애물 없는 사무실 만들기", "휴가 신청 승인 거절", "[카카오모먼트] 광고 소재 승인 거절 안내",
    "해킹 방지 솔루션 제안드립니다", "서비스 다운로드 안내", "다른 환경에서 사용 가능한 제품 제안", "개인정보 유출 방지 교육 이수 안내", "광고 정지 해제 안내", "SSL 인증서 만료 예정 안내", "안전한 서비스 이용을 위해 비밀번호를 변경해주세요.", "상품 문의가 등록되었습니다",
    "Your payment was successful", "New device setup guide", "출금 완료 안내", "광고 소재 제한 사항 문의", "Your ad is now live",
    "쿠폰 코드: 482913 할인 안내", "새 로그인 화면 시안", "랜섬웨어 예방 가이드", "카드 유효기간 등록 안내", "급여 명세서 안내", "지급 완료 안내", "[지급] 11월 정산 내역", "인증서 발급 안내", "새로운 서비스 소개", "광고 게재 안내",
]


@pytest.mark.parametrize("kind,subject", [(k, s) for k, ss_ in URGENT for s in ss_])
def test_urgent_mail_rings_even_at_night(world, kind, subject):
    assert bm.urgent_kind("a@x.com", subject) == kind
    world.at = kst(26, 3, 5)
    world.main.process_single_event(_event(subject, at=kst(26, 3)))
    assert len(world.slack.cards) == 2 and world.db.docs("bundle_queue") == {}


@pytest.mark.parametrize("subject", CAN_WAIT)
def test_other_mail_is_not_urgent(subject):
    assert bm.urgent_kind("a@x.com", subject) is None


def test_app_name_does_not_make_app_news_urgent(world):
    assert bm.urgent_kind(APPLE, STATUS.format("긴급출동", "In Review")) is None
    world.at = kst(26, 3, 5)
    world.main.process_single_event(_event(STATUS.format("긴급출동", "In Review"), sender=APPLE, at=kst(26, 3)))
    assert world.slack.cards == [] and len(world.db.docs("bundle_queue")) == 2


@pytest.mark.parametrize("received,handled,waits", [
    (kst(26, 0), kst(26, 0, 5), True), (kst(26, 3), kst(26, 3, 5), True), (kst(26, 9, 29), kst(26, 9, 30), True),
    (kst(25, 23, 58), kst(26, 0, 1), True),    # 자정 직전에 와서 자정 넘어 처리
    (kst(25, 14), kst(26, 3), True),           # 멈췄다가 새벽에 다시 켜져 밀린 메일
    (kst(26, 3), kst(26, 11), True),           # 새벽에 멈췄다가 낮에 켜짐
    (kst(26, 9, 30), kst(26, 9, 35), False), (kst(25, 23, 50), kst(25, 23, 55), False), (kst(26, 14), kst(26, 14, 5), False),
])
def test_only_night_mail_waits(world, received, handled, waits):
    world.at = handled
    world.main.process_single_event(_event(at=received))
    assert (len(world.slack.cards), len(world.db.docs("bundle_queue"))) == ((0, 2) if waits else (2, 0))
    assert [bool(d.get("bundled")) for d in world.db.docs("email_events").values()] == [waits]


def test_night_mail_comes_in_one_morning_message(world):
    world.users = ["U1"]
    for i, (subject, sender) in enumerate([(PROBLEMS[0], APPLE), (PROGRESS[0][0], APPLE), ("견적 문의", "kim@x.com")]):
        world.at = kst(26, 3, 5 * i)
        world.main.process_single_event(_event(subject, mid=f"<n{i}@x>", sender=sender, at=world.at))
    assert world.slack.cards == []
    world.at = kst(26, 9, 25)
    assert world.bundles.send_due() == 0
    for minute in (30, 35, 40):  # 안 읽은 메일은 배치마다 다시 보인다
        world.at = kst(26, 9, minute)
        world.main.process_single_event(_event("견적 문의", mid="<n2@x>", at=kst(26, 3, 10)))
        world.bundles.send_due()
    assert world.slack.cards == [] and len(world.slack.messages) == 1 and world.db.docs("bundle_queue") == {}
    _, title, blocks = world.slack.messages[0]
    texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert title == "00시부터 09시 30분까지 온 메일 1통 · 앱 심사 소식 2통"
    assert texts[0].startswith("• 오늘 03:10  *견적 문의*  <https://") and texts[0].endswith("|메일 보기>\n> kim@x.com — 요약 첫째 줄입니다")
    assert texts[1].startswith(f"*[앱 심사] {APP}*") and "요약 첫째 줄" in texts[1] and "심사 완료" in texts[1]
    footer = blocks[-1]["elements"][0]["text"]
    assert footer.startswith("00시부터 09시 30분까지 온 알림과")
    shown = "".join([title, blocks[0]["text"]["text"], *texts, footer])
    assert not [c for c in shown if ord(c) >= 0x1F000 or 0x2600 <= ord(c) <= 0x27BF or ord(c) == 0xFE0F]  # 이모지 없이 (사용자 요청)


def test_bundle_left_over_from_yesterday_does_not_ring_at_night(world):
    """어제 아침에 못 보낸 묶음은 새벽에 서버가 다시 켜져도 9시 30분에 간다."""
    _fill(world, 1, at=kst(25, 8))
    assert world.bundles.send_due(kst(26, 3)) == 0 and world.slack.messages == []
    assert world.bundles.send_due(kst(26, 9, 30)) == 1


def test_card_that_failed_before_midnight_goes_only_in_the_bundle(world):
    world.users, world.slack.fail = ["U1"], {"U1"}
    world.at = kst(25, 23, 50)
    world.main.process_single_event(_event(at=kst(25, 23, 48)))
    world.slack.fail = set()
    world.at = kst(26, 0, 5)
    world.main.process_single_event(_event(at=kst(25, 23, 48)))
    assert len(world.db.docs("bundle_queue")) == 1
    world.at = kst(26, 9, 30)
    world.main.process_single_event(_event(at=kst(25, 23, 48)))
    assert world.slack.cards == [] and world.bundles.send_due() == 1 and len(world.slack.messages) == 1


def test_person_who_was_told_yesterday_is_not_told_again_in_the_morning(world):
    world.slack.fail = {"U2"}
    world.at = kst(25, 23, 55)
    world.main.process_single_event(_event(at=kst(25, 23, 50)))
    world.slack.fail = set()
    world.at = kst(26, 0, 5)
    world.main.process_single_event(_event(at=kst(25, 23, 50)))
    world.bundles.send_due(kst(26, 9, 30))
    assert [c[0] for c in world.slack.cards] == ["U1"] and [m[0] for m in world.slack.messages] == ["U2"]


def test_bundle_and_manual_send_at_the_same_moment_do_not_double(world, monkeypatch):
    """묶음이 '아직 안 보냄'을 확인한 뒤 보내기까지의 틈에 관리자가 [알림 전송]을 눌러도 한 번만 간다."""
    world.users, world.at = ["U1"], kst(26, 3)
    world.main.process_single_event(_event(at=kst(26, 3)))
    send, manual = world.slack.send_message, []

    def slow_send(target, text, blocks):
        manual.append(world.main.deliver_once([user("U1")], _event(), AnalysisResult(score=1, category=ImportanceCategory.NOTIFY, reason="", source=AnalysisSource.RULE)))
        return send(target, text, blocks)
    monkeypatch.setattr(world.slack, "send_message", slow_send)
    assert world.bundles.send_due(kst(26, 9, 30)) == 1
    assert manual == [([], 1)] and world.slack.cards == [] and len(world.slack.messages) == 1


def test_mail_being_sent_by_hand_stays_queued_until_it_is_really_sent(world):
    world.users, world.at = ["U1"], kst(26, 3)
    world.main.process_single_event(_event(at=kst(26, 3)))
    assert world.store.claim("<m1@x>", "U1")
    assert world.bundles.send_due(kst(26, 9, 30)) == 0 and len(world.db.docs("bundle_queue")) == 1
    world.store.release("<m1@x>", "U1")  # 손으로 보내기가 실패했다
    assert world.bundles.send_due(kst(26, 9, 35)) == 1


def test_only_one_batch_sends_a_persons_bundle_at_a_time(world):
    """겹친 배치가 메일을 나눠 잡으면 아침 메시지가 두 통으로 쪼개진다."""
    _fill(world, 2)
    assert world.store.claim("bundle", "U1")
    assert world.bundles.send_due(kst(26, 9, 30)) == 0 and len(world.db.docs("bundle_queue")) == 2
    world.store.release("bundle", "U1")
    assert world.bundles.send_due(kst(26, 9, 30)) == 2 and len(world.slack.messages) == 1


def test_failed_bundle_gives_every_mail_back(world):
    world.users, world.at, world.slack.fail = ["U1"], kst(26, 3), {"U1"}
    for i in range(3):
        world.main.process_single_event(_event(mid=f"<{i}@x>", at=kst(26, 3)))
    assert world.bundles.send_due(kst(26, 9, 30)) == 0
    assert not any(world.store.is_processed(f"<{i}@x>", "U1") for i in range(3))
    world.slack.fail = set()
    assert world.bundles.send_due(kst(26, 9, 35)) == 3 and len(world.slack.messages) == 1


def test_admin_keep_notifying_also_waits_at_night(world):
    world.users, world.prefs = ["U1"], [{"user_id": "U1", "sender": "kim@x.com", "subject_pattern": ls.extract_email_type_pattern("견적 문의"), "preference": "notify"}]
    world.at = kst(26, 3)
    world.main.process_single_event(_event(at=kst(26, 2, 58)))
    assert world.classified == [("요약", "견적 문의")], "지정이 먹어 AI 판단은 건너뛴다"
    assert world.slack.cards == [] and len(world.db.docs("bundle_queue")) == 1
    assert not any(d.get("sent_at_once") for d in world.db.docs("email_events").values())


def test_night_mail_waiting_in_the_queue_goes_out_even_over_the_limit(batch, monkeypatch):
    """새벽 2시에 한도를 넘기면 그 전에 쌓인 알림이 한도가 풀릴 때까지(월 한도면 다음 달까지) 갇히면 안 된다."""
    batch.users, batch.at = ["U1"], kst(26, 1)
    batch.events = [_event(at=kst(26, 1))]
    batch.run()
    batch.at = kst(26, 9, 30)
    state = {"enabled": False}
    monkeypatch.setattr(ss.SettingsStore, "get_system_status", lambda self: dict(state))
    monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self, status=None: (False, "일일 비용 한도 초과"))
    assert batch.run().json["status"] == "skipped" and batch.slack.messages == [], "관리자가 꺼 두었으면 보내지 않는다"
    state["enabled"] = True
    assert batch.run().json["status"] == "skipped" and len(batch.slack.messages) == 1


def test_stuck_storage_is_tried_once_not_once_per_person(world):
    """저장이 막힌 아침에 사람마다 1분씩 기다리면 배치가 제한 시간을 넘긴다. 다시 되면 모두 한 통씩 받는다."""
    world.users, world.at = [f"U{i}" for i in range(12)], kst(26, 3)
    world.main.process_single_event(_event(at=kst(26, 2, 58)))
    real, tried = world.store.claim, []
    world.store.claim = lambda mid, uid: tried.append(uid)  # None = 저장하지 못함
    assert world.bundles.send_due(kst(26, 9, 30)) == 0 and len(tried) == 1 and world.slack.messages == []
    world.store.claim = real
    assert world.bundles.send_due(kst(26, 9, 35)) == 12 and len(world.slack.messages) == 12


def test_morning_bundle_goes_out_even_if_usage_is_unreadable(batch, monkeypatch):
    batch.users, batch.at = ["U1"], kst(26, 1)
    batch.events = [_event(at=kst(26, 1))]
    batch.run()
    batch.at = kst(26, 9, 30)
    monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self, status=None: (False, ss.USAGE_UNKNOWN))
    order = []
    monkeypatch.setattr(batch.ops, "on_failure", lambda *a: order.append(len(batch.slack.messages)))
    assert batch.run().status_code == 500 and len(batch.slack.messages) == 1
    assert order == [0], "묶음이 오래 걸려도 운영자 안내가 먼저 간다"


def test_night_mail_waiting_in_the_queue_goes_out_even_when_no_mailbox_can_be_read(batch, monkeypatch):
    """9시 30분에 구글 연결이 끊겨 있어도, 새벽에 이미 읽어 둔 알림은 보낸다. 꺼 두었거나 상태를 모르면 보내지 않는다."""
    batch.users, batch.at = ["U1"], kst(26, 3)
    batch.events = [_event(at=kst(26, 3))]
    batch.run()
    batch.at = kst(26, 9, 30)

    def down():
        raise RuntimeError("구글 인증 실패")
    monkeypatch.setattr(batch.main, "get_gmail_service", down)
    with monkeypatch.context() as m:
        m.setattr(ss.SettingsStore, "get_system_status", lambda self: {"unknown": True, "enabled": True})
        assert batch.run().status_code == 500 and batch.slack.messages == []
    from app.services.routing_store import RoutingStore
    with monkeypatch.context() as m:
        m.setattr(RoutingStore, "get_all_monitored_emails", lambda self: [])
        assert batch.run().status_code == 500 and batch.slack.messages == [], "전원을 꺼 두었거나 목록을 못 읽었다"
    for _ in range(2):
        assert batch.run().status_code == 500 and len(batch.slack.messages) == 1


def test_block_that_could_not_be_saved_is_not_reported_as_success(world, db):
    """저장 안 된 차단을 성공이라고 하면, 방금 차단한 메일이 아침 묶음으로 온다."""
    world.users, world.at = ["U1"], kst(26, 3)
    world.main.process_single_event(_event(at=kst(26, 3)))
    client = world.main.app.test_client()
    db.failing = {("set", "user_feedback")}
    r = client.post("/block-notification", json={"email_id": "<m1@x>"})
    assert r.status_code == 500 and "저장하지 못했습니다" in r.json["message"]
    assert not any(d.get("manually_blocked") for d in db.docs("email_events").values())
    db.failing = set()
    assert client.post("/block-notification", json={"email_id": "<m1@x>"}).status_code == 200
    world.prefs = list(db.docs("user_feedback").values())
    assert world.bundles.send_due(kst(26, 9, 30)) == 0 and world.slack.messages == []


def test_recovery_notice_at_night_says_the_rest_comes_in_the_morning(ops):
    m, slack, settings = ops
    for at, words in ((kst(26, 0, 5), "나머지는 아침에 모아서 알립니다"), (kst(26, 14), "지금부터 알립니다")):
        m.at = at
        m.on_success(settings, {"last_batch_at": (at - timedelta(hours=2)).astimezone(UTC).isoformat()})
        assert words in slack.ops[-1][1]


def test_ignored_mail_and_dry_run_are_not_queued_at_night(world, monkeypatch):
    world.at = kst(26, 3)
    monkeypatch.setattr(world.main, "DRY_RUN", True)
    world.main.process_single_event(_event(mid="<d@x>", at=kst(26, 3)))
    monkeypatch.setattr(world.main, "DRY_RUN", False)
    monkeypatch.setattr(world.main.classifier.llm_service, "analyze_email", lambda e, muted=None, noreply_kind=None: AnalysisResult(
        score=0.1, category=ImportanceCategory.SILENT, reason="AI", source=AnalysisSource.LLM))
    world.main.process_single_event(_event(mid="<s@x>", at=kst(26, 3)))
    assert world.db.docs("bundle_queue") == {} and len(world.db.docs("email_events")) == 2
    assert not any(d.get("bundled") for d in world.db.docs("email_events").values())


def test_bundle_line_shapes():
    row = lambda i, m, s="정산 안내", owner="a@x.com", summary="정산금 1만원": {
        "message_id": f"<{i}@a>", "sender": "naver@x.com", "subject": s, "received_at": kst(26, 9, m), "owner": owner, "summary": summary}
    text = lambda items: "\n".join(b["text"]["text"] for b in build_bundle_message(items, "제목", kst(26, 9, 30))[1] if b["type"] == "section")
    several = text([row(1, 0, summary="1호점 1만원"), row(2, 1, summary="2호점 2만원"), row(3, 2, owner="b@x.com", summary="3호점 3만원")])
    assert several.count("|메일 보기>") == 3 and all(f"{i}호점 {i}만원" in several for i in (1, 2, 3)), "제목이 같아도 내용이 다를 수 있다"
    assert text([row(1, 0, summary=None)]).endswith("> naver@x.com"), "배포 전에 쌓인 것에는 요약이 없다"
    evil = text([row(1, 0, "<!channel> <https://evil|클릭>\n둘째 줄", summary="<!here> & 요약")])
    assert "<!" not in evil and "<https://evil" not in evil and "클릭&gt; 둘째 줄" in evil
    assert "(제목 없음)" in text([row(1, 0, None)])
    assert "*∗특가∗ 안내*" in text([row(1, 0, "*특가* 안내")]), "제목 속 별표에서 굵은 글씨가 끊기지 않는다"
    huge = text([row("/" * 1500, 0), row(2, 1)])
    assert "(메일함에서 확인)" in huge and huge.count("|메일 보기>") == 1 and len(huge) < 1000


@pytest.mark.parametrize("summary,line", [
    ("• *첫째* 줄\n• 둘째 줄", "첫째 줄"), ("\n\n- 첫째 줄", "첫째 줄"), ("첫째 줄", "첫째 줄"), ("", ""), (None, ""), ("•\n", ""), ("가" * 300, "가" * 149 + "…"),
])
def test_first_line_of_summary(summary, line):
    from app.services.bundle_service import _first_line
    assert _first_line(summary) == line


def test_long_night_is_split_by_length_and_loses_nothing(world):
    world.users, world.at = ["U1"], kst(26, 3)
    for i in range(60):
        world.main.process_single_event(_event(f"{i}번째 " + "긴제목&" * 40, mid=f"<{i}-{'x' * 80}@mail>", sender="someone.long.name@company.example.com", at=kst(26, 1) + timedelta(minutes=i)))
    assert world.bundles.send_due(kst(26, 9, 30)) == 60
    assert str(world.slack.messages).count("|메일 보기>") == 60 and len(world.slack.messages) >= 3
    for _, _, blocks in world.slack.messages:
        texts = [b["text"]["text"] for b in blocks if b["type"] == "section"]
        assert len(blocks) <= 50 and max(map(len, texts)) <= 3000 and sum(map(len, texts)) < 12000


# ── 3. 운영자에게 알리기 ───────────────────────────────────
class _Settings:
    def __init__(self, db):
        self.db = db

    def get_cost_alert_settings(self):
        return {"slack_channel": "UOPS", "threshold_percent": 0.8}


@pytest.fixture
def ops(db, store, monkeypatch):
    slack = _Slack()
    m = ops_mod.OpsMonitor(store, slack)
    m.at = kst(26, 14)
    monkeypatch.setattr(ops_mod.OpsMonitor, "_now", lambda self: m.at.astimezone(UTC))
    return m, slack, _Settings(db)


def test_limit_stop_is_told_once_a_day_even_from_another_server(ops):
    m, slack, st = ops
    for _ in range(3):
        m.on_skip(st, {"enabled": True}, "일일 비용 한도 초과 ($5.02/$5.00)")
    other = ops_mod.OpsMonitor(state_mod.FirestoreStateStore(), slack)
    other.on_skip(st, {"enabled": True}, "일일 비용 한도 초과 ($5.02/$5.00)")
    assert len(slack.ops) == 1 and "밤 12시" in slack.ops[0][1]
    saved = st.db.docs("system_control")["ops_alerts"]
    assert saved["skipped_at"].startswith("2026-12-26T05:00") and saved["skip_reason"].startswith("일일 비용"), "관리자 화면이 읽는 값"
    m.at = kst(27, 8, 55)
    m.on_skip(st, {"enabled": True}, "월 비용 한도 초과 ($30.00/$30.00)")
    assert len(slack.ops) == 1, "아침 9시 전에는 같은 일을 다시 울리지 않는다"
    m.at = kst(27, 9)
    m.on_skip(st, {"enabled": True}, "월 비용 한도 초과 ($30.00/$30.00)")
    assert len(slack.ops) == 2 and "다음 달 1일" in slack.ops[1][1]


def test_pause_is_reminded_after_an_hour(ops):
    m, slack, st = ops
    status = {"enabled": False, "paused_at": kst(26, 13, 30).astimezone(UTC).isoformat().replace("+00:00", "Z")}
    m.on_skip(st, status, "점검")
    assert slack.ops == []
    m.at = kst(26, 14, 40)
    m.on_skip(st, status, "점검")
    assert "꺼져 있습니다" in slack.ops[0][0] and "1시간 10분" in slack.ops[0][1]


def test_failure_is_told_only_when_it_lasts_and_hides_technical_text(ops):
    m, slack, st = ops
    status = {"last_batch_at": kst(26, 13, 50).astimezone(UTC).isoformat()}
    m.on_failure(st, status, ValueError("secret=abc"))
    assert slack.ops == []
    m.at = kst(26, 14, 5)
    for _ in range(3):
        m.on_failure(st, status, ValueError("secret=abc"))
    assert len(slack.ops) == 1 and "15분 전" in slack.ops[0][1] and "secret" not in slack.ops[0][1]


def test_storage_outage_is_told_after_three_failures_and_does_not_repeat(ops, db):
    m, slack, st = ops
    db.failing = {("*", "*")}
    for _ in range(6):
        m.on_failure(st, {}, ops_mod.BatchStoppedError("처리 기록을 저장하지 못하고 있습니다"))
    assert len(slack.ops) == 1 and "저장하지 못하고" in slack.ops[0][1]


def test_one_failure_while_over_the_limit_is_not_told_as_an_outage(ops):
    """한도 초과로 건너뛰는 동안에는 마지막 정상 시각이 오래된 것이 당연하다. 한 번 못 읽었다고 '저장소 문제'라고 알리면 틀린 안내다."""
    m, slack, st = ops
    status = {"enabled": True, "last_batch_at": kst(26, 13, 55).astimezone(UTC).isoformat()}
    for m.at in (kst(26, 14), kst(26, 17, 55)):
        m.on_skip(st, status, "일일 호출 한도 초과 (100/100)")
    fresh = ops_mod.OpsMonitor(state_mod.FirestoreStateStore(), slack)  # 그 사이 새로 켜진 서버
    m.at = kst(26, 18)
    for server in (m, fresh):
        server.on_failure(st, status, ops_mod.BatchStoppedError("AI 사용량을 읽지 못하고 있습니다"))
    assert len(slack.ops) == 1 and "한도 초과" in slack.ops[0][1]
    for m.at in (kst(26, 18, 5), kst(26, 18, 10)):
        fresh.on_failure(st, status, ops_mod.BatchStoppedError("AI 사용량을 읽지 못하고 있습니다"))
    assert len(slack.ops) == 2, "이어지면 알린다"


def test_server_that_once_skipped_does_not_cry_wolf_while_another_works(ops):
    """한도 정지를 겪은 서버가 그 뒤 가끔 실패해도, 다른 서버가 5분 전에 정상 처리했으면 알리지 않는다. 정말 멈추면 15분에 알린다."""
    m, slack, st = ops
    m.on_skip(st, {"enabled": True, **_status(kst(26, 13, 55))}, "일일 호출 한도 초과 (100/100)")
    assert len(slack.ops) == 1
    for hour in (15, 16, 17, 18):
        m.at = kst(26, hour)
        m.on_failure(st, _status(kst(26, hour - 1, 55)), ValueError("x"))
    assert len(slack.ops) == 1
    m.at = kst(26, 18, 10)
    m.on_failure(st, _status(kst(26, 17, 55)), ValueError("x"))
    assert len(slack.ops) == 2 and "15분 전" in slack.ops[1][1]


def test_failed_notice_is_tried_again(ops):
    m, slack, st = ops
    slack.fail = {"ops"}
    m.on_skip(st, {"enabled": True}, "일일 비용 한도 초과")
    slack.fail = set()
    m.on_skip(st, {"enabled": True}, "일일 비용 한도 초과")
    assert len(slack.ops) == 1


def _status(at):
    return {"last_batch_at": at.astimezone(UTC).isoformat()}


def test_every_new_stop_is_told_and_short_recovery_too(ops):
    """같은 날 두 번째로 멈춰도 알리고, '다시 되면 알려 드립니다'라고 했으면 15~30분 만의 복구도 알린다."""
    m, slack, st = ops
    m.on_failure(st, _status(kst(26, 13, 44)), ValueError("x"))
    m.at = kst(26, 14, 10)
    m.on_success(st, _status(kst(26, 13, 44)))
    assert ["안 되고" in slack.ops[0][0], "다시 시작" in slack.ops[1][0], "26분" in slack.ops[1][1]] == [True] * 3
    m.at = kst(26, 14, 15)
    m.on_success(st, _status(kst(26, 14, 10)))
    assert len(slack.ops) == 2, "정상일 때는 조용하다"
    m.at = kst(26, 17)
    for _ in range(2):
        m.on_failure(st, _status(kst(26, 16, 40)), ValueError("x"))
    assert len(slack.ops) == 3 and "안 되고" in slack.ops[2][0]


def test_limit_and_pause_again_on_the_same_day_are_told_again(ops):
    m, slack, st = ops
    for last in (kst(26, 13), kst(26, 13, 30)):
        m.on_skip(st, {"enabled": True, **_status(last)}, "일일 호출 한도 초과 (1000/1000)")
    for paused in (kst(26, 10), kst(26, 12)):
        m.on_skip(st, {"enabled": False, "paused_at": paused.astimezone(UTC).isoformat()}, "점검")
    assert len(slack.ops) == 4 and "관리자 화면에서" not in slack.ops[0][1], "한도를 바꾸는 화면은 없다"


def test_recovery_notice_is_sent_later_when_slack_fails_and_only_once(ops):
    m, slack, st = ops
    other = ops_mod.OpsMonitor(state_mod.FirestoreStateStore(), slack)
    slack.fail = {"ops"}
    m.on_success(st, _status(kst(26, 13)))
    slack.fail, m.at = set(), kst(26, 14, 5)
    for server in (m, other, m):
        server.on_success(st, _status(kst(26, 14)))
    assert len(slack.ops) == 1 and "13:00부터" in slack.ops[0][1]


def test_storage_outage_uses_the_remembered_time_and_tells_recovery(ops, db):
    m, slack, st = ops
    m.on_success(st, _status(kst(26, 13, 55)))
    db.failing = {("*", "*")}
    for minute in (5, 10, 15, 20):
        m.at = kst(26, 14, minute)
        m.on_failure(st, {}, ops_mod.BatchStoppedError("저장소에 연결하지 못했습니다"))
    assert len(slack.ops) == 1 and "15분 전" in slack.ops[0][1]
    db.failing, m.at = set(), kst(26, 14, 25)
    for _ in range(2):
        m.on_success(st, _status(kst(26, 14)))
    assert len(slack.ops) == 2 and "25분" in slack.ops[1][1]


def test_one_unreadable_moment_while_paused_is_not_told_as_a_stop(ops):
    """일시 중지해 둔 동안 저장소를 한 번 못 읽었다고 '메일 확인이 안 되고 있습니다'가 가면 안 된다."""
    m, slack, st = ops
    m.on_success(st, _status(kst(26, 13, 55)))
    paused = {"enabled": False, "paused_at": kst(26, 14).astimezone(UTC).isoformat()}
    for minute in (20, 30, 40):
        m.at = kst(26, 14, minute)
        m.on_failure(st, {}, ops_mod.BatchStoppedError("저장소에 연결하지 못했습니다"))
        m.on_skip(st, paused, "점검")
    assert slack.ops == []


@pytest.mark.parametrize("kind", ["메일함", "복구"])
def test_notice_another_server_failed_to_send_is_sent_later(ops, db, kind):
    """다른 서버가 '보내는 중' 표시만 남기고 실패했는데 보낸 것으로 여기면 그 알림은 영영 가지 않는다."""
    m, slack, st = ops
    dead = state_mod.FirestoreStateStore()
    if kind == "메일함":
        act = lambda: m.check_mailboxes(st, {"gone@x.com": "없는 계정"}, {})
        act()
        m.at += timedelta(minutes=30)
        since = db.docs("system_control")["mailbox_health"]["failing"]["gone@x.com"]["since"]
        assert dead.claim(f"ops:mailbox:gone@x.com:{since}", "operator")
    else:
        act = lambda: m.on_success(st, _status(kst(26, 13)))
        assert dead.claim("ops:recovered:202612260400", "operator")
    act()
    assert slack.ops == []
    _age_claims(db, 11)
    m.at += timedelta(minutes=10)
    act(), act()
    assert len(slack.ops) == 1


def test_two_servers_at_once_tell_the_operator_once(ops, monkeypatch):
    m, slack, st = ops
    send = slack.send_operator_dm
    monkeypatch.setattr(slack, "send_operator_dm", lambda *a: (time.sleep(0.03), send(*a))[1])
    servers = [ops_mod.OpsMonitor(state_mod.FirestoreStateStore(), slack) for _ in range(5)]
    ts = [threading.Thread(target=x.on_failure, args=(st, _status(kst(26, 13)), ValueError("x"))) for x in servers]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(slack.ops) == 1


def test_mailbox_notice_does_not_repeat_when_it_cannot_be_saved(ops, db):
    m, slack, st = ops
    gone, both = {"gone@x.com": "없는 계정"}, {"gone@x.com": "없는 계정", "help@x.com": "그룹"}
    m.check_mailboxes(st, gone, {})
    m.at += timedelta(minutes=10)
    m.check_mailboxes(st, both, {})
    db.failing = {("set", "system_control")}
    for _ in range(6):
        m.at += timedelta(minutes=5)
        m.check_mailboxes(st, both, {})
    assert ["gone" in o[1] for o in slack.ops] == [True, False], "메일함마다 한 번씩만"


def test_mailbox_notice_that_could_not_be_saved_is_not_sent_again_by_another_server(ops, db, monkeypatch):
    m, slack, st = ops
    other, gone = ops_mod.OpsMonitor(state_mod.FirestoreStateStore(), slack), {"gone@x.com": "없는 계정"}
    m.check_mailboxes(st, gone, {})
    m.at += timedelta(minutes=30)
    db.failing = {("set", "system_control"), ("set", PROCESSED)}  # 보낸 직후 저장만 잠깐 실패
    m.check_mailboxes(st, gone, {})
    db.failing = set()
    for n, server in enumerate((other, m, other, other), 1):
        m.at += timedelta(minutes=5)
        _age_claims(db, 5 * n)
        server.check_mailboxes(st, gone, {})
    assert len(slack.ops) == 1


def test_mailbox_notice_in_a_channel_does_not_call_people(ops, monkeypatch):
    m, slack, st = ops
    monkeypatch.setattr(st, "get_cost_alert_settings", lambda: {"slack_channel": "C0123"}, raising=False)
    m.check_mailboxes(st, {"gone@x.com": "없는 계정"}, {"gone@x.com": ["U7"]})
    m.at += timedelta(minutes=30)
    m.check_mailboxes(st, {"gone@x.com": "없는 계정"}, {"gone@x.com": ["U7"]})
    assert "<@" not in slack.ops[0][1] and "관리자 첫 화면" in slack.ops[0][1]


@pytest.mark.parametrize("last,told,word", [
    (kst(26, 13, 55), False, ""), (kst(26, 13, 31), False, ""), (kst(26, 11), True, "지금부터 알립니다"), (kst(24, 9), True, "직접 확인"),
])
def test_recovery_is_told_after_a_long_gap(ops, last, told, word):
    m, slack, st = ops
    m.on_success(st, {"last_batch_at": last.astimezone(UTC).isoformat()})
    assert bool(slack.ops) is told and (not told or word in slack.ops[0][1])
    m.on_success(st, {})
    m.on_success(st, {"last_batch_at": "이상한 값"})
    assert len(slack.ops) == int(told)


def test_unreadable_mailboxes_are_told_once_each(ops, db):
    m, slack, st = ops
    gone, group = "gone@x.com", "help@x.com"
    m.check_mailboxes(st, {gone: "없는 계정"}, {gone: ["U7"]})
    m.at += timedelta(minutes=25)
    m.check_mailboxes(st, {gone: "없는 계정"}, {gone: ["U7"]})
    assert slack.ops == [], "잠깐의 오류로는 알리지 않는다"
    m.at += timedelta(minutes=5)
    for _ in range(3):
        m.check_mailboxes(st, {gone: "없는 계정", group: "그룹"}, {gone: ["U7"]})
    assert len(slack.ops) == 1 and "1개" in slack.ops[0][0] and "<@U7>" in slack.ops[0][1]
    m.at += timedelta(minutes=30)
    m.check_mailboxes(st, {gone: "없는 계정", group: "그룹"}, {})
    assert len(slack.ops) == 2 and group in slack.ops[1][1] and gone not in slack.ops[1][1]
    writes = len(db.writes)
    m.check_mailboxes(st, {gone: "없는 계정", group: "그룹"}, {})
    assert len(db.writes) == writes, "바뀐 것이 없으면 저장하지 않는다"
    m.check_mailboxes(st, {}, {})
    assert db.docs("system_control")["mailbox_health"]["failing"] == {}


def test_mailbox_problem_in_plain_words():
    assert "없는 계정" in ops_mod.mailbox_problem("('invalid_grant: Invalid email or User ID', {...})")
    assert "그룹" in ops_mod.mailbox_problem("unauthorized_client: Client is unauthorized to retrieve access tokens")
    assert ops_mod.mailbox_problem(TimeoutError("timed out")) == "구글 쪽 오류"


# ── 배치 전체 ─────────────────────────────────────────────
@pytest.fixture
def batch(world, monkeypatch, db):
    from app.services.routing_store import RoutingStore
    st = ss.SettingsStore()
    monkeypatch.setattr(st, "db", db)
    monkeypatch.setattr(st, "settings", {})
    monkeypatch.setattr(st, "last_updated", time.time())
    boxes = ["team@example.com", "gone@x.com"]
    monkeypatch.setattr(RoutingStore, "get_all_monitored_emails", lambda self: list(world.boxes))
    monkeypatch.setattr(RoutingStore, "get_targets_for_gmail", lambda self, e: [user("U1")])
    world.boxes, world.events, world.bad = boxes, [], {}

    class Gmail:
        def fetch_unread_emails(self, emails, failures=None):
            failures.update({e: x for e, x in world.bad.items() if e in emails})
            return world.events
    monkeypatch.setattr(world.main, "get_gmail_service", lambda: Gmail())

    def run():
        return world.main.app.test_client().post("/run-batch")
    world.run = run
    world.status = lambda: db.docs("system_control").get("status", {})
    return world


def test_batch_runs_and_records_unreadable_mailbox(batch):
    batch.events, batch.bad = [_event()], {"gone@x.com": Exception("Invalid email or User ID")}
    r = batch.run()
    assert r.status_code == 200 and r.json["sent"] == 1 and batch.status()["last_batch_at"]
    assert "없는 계정" in batch.db.docs("system_control")["mailbox_health"]["failing"]["gone@x.com"]["reason"]


def test_batch_that_reads_no_mailbox_is_a_failure(batch):
    batch.bad = {b: Exception("backend error") for b in batch.boxes}
    old = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    batch.db.collection("system_control").document("status").set({"last_batch_at": old})
    for _ in range(2):
        assert batch.run().status_code == 500
    assert batch.status()["last_batch_at"] == old, "못 읽었는데 정상으로 기록하면 화면이 '정상'으로 보인다"
    assert len(batch.slack.ops) == 1 and "하나도 읽지 못했습니다" in batch.slack.ops[0][1]
    batch.bad = {}
    batch.db.collection("system_control").document("status").set({"last_batch_at": (datetime.now(UTC) - timedelta(minutes=40)).isoformat()})
    assert batch.run().status_code == 200 and "다시 시작" in batch.slack.ops[1][0]


def test_batch_without_mailbox_list_is_a_failure_not_a_crash(batch):
    batch.boxes = []
    r = batch.run()
    assert r.status_code == 500 and "메일함 목록" in r.json["message"]


def test_batch_skipped_by_limit_tells_the_operator(batch, monkeypatch):
    monkeypatch.setattr(ss.SettingsStore, "is_system_enabled", lambda self, status=None: (False, "일일 호출 한도 초과 (1000/1000)"))
    assert batch.run().json["status"] == "skipped" and "멈췄습니다" in batch.slack.ops[0][0]


def test_broken_monitor_or_bundle_never_stops_mail(batch, monkeypatch):
    batch.events, batch.bad = [_event()], {"gone@x.com": Exception("x")}
    batch.db.failing = {("query", "bundle_queue")}
    monkeypatch.setattr(ops_mod.OpsMonitor, "_doc", lambda *a: 1 / 0)
    r = batch.run()
    assert r.status_code == 200 and r.json["sent"] == 1


def test_unreadable_settings_stop_the_batch_without_a_false_limit_notice(batch):
    """실제 한도(3000회)를 못 읽고 기본값(1000회)으로 '한도 초과'를 알리면 안 된다."""
    batch.events = [_event()]
    batch.db.failing = {("get", "system_control")}
    r = batch.run()
    assert r.status_code == 500 and "저장소" in r.json["message"] and batch.slack.ops == [] and batch.slack.cards == []


@pytest.mark.parametrize("count,normal", [(1, True), (3, False)])
def test_batch_where_every_mail_fails_is_not_recorded_as_normal(batch, monkeypatch, count, normal):
    batch.events = [_event(mid=f"<e{i}@x>") for i in range(count)]
    monkeypatch.setattr(batch.main, "process_single_event", lambda e: 1 / 0)
    assert batch.run().status_code == 200
    assert bool(batch.status().get("last_batch_at")) is normal


@pytest.mark.parametrize("trouble", ["예외", "보류"])
def test_only_new_mails_failing_is_noticed_among_already_handled_ones(batch, monkeypatch, trouble):
    """안 읽은 메일은 하루 동안 다시 읽히므로 이미 처리한 메일이 늘 섞인다. 그것만 되는 것은 정상이 아니다."""
    old, new = [_event(mid=f"<old{i}@x>") for i in range(3)], [_event(mid=f"<new{i}@x>") for i in range(3)]
    batch.events = old
    batch.run()
    before, real = batch.status()["last_batch_at"], ls.get_email_event

    def broken(mid):
        if "new" in mid:
            raise RuntimeError("down")
        return real(mid)
    if trouble == "보류":
        monkeypatch.setattr(ls, "get_email_event", broken)
    else:
        monkeypatch.setattr(batch.main.classifier, "classify", lambda e, m=None: 1 / 0)
    batch.events = old + new[:2]
    batch.run()
    assert batch.status()["last_batch_at"] > before, "한두 통은 그 메일만의 문제일 수 있다"
    before = batch.status()["last_batch_at"]
    batch.events = old + new
    batch.run()
    assert batch.status()["last_batch_at"] == before


def test_cost_warning_uses_the_real_limit_even_if_storage_fails_later(batch, monkeypatch):
    sent = []
    monkeypatch.setattr(batch.slack, "send_cost_alert_dm", lambda **k: sent.append(k) or True, raising=False)
    batch.db.collection("system_control").document("status").set({"enabled": True, "daily_limit_cost_usd": 20.0})
    monkeypatch.setattr(ss.SettingsStore, "get_daily_usage", lambda self: {"cost_usd": 4.5, "date": "2026-12-26"})
    monkeypatch.setattr(ss.SettingsStore, "check_usage_spike", lambda self, today_usage=None: (False, {}))
    monkeypatch.setattr(batch.bundles, "send_due", lambda: setattr(batch.db, "failing", {("get", "system_control")}))
    assert batch.run().status_code == 200 and sent == []


def test_all_operator_notices_reach_a_channel(monkeypatch):
    """설정 화면이 '채널 ID도 된다'고 안내하는데, 비용 경고는 채널에 가지 않았다."""
    from app.services.slack_service import SlackService
    s, posted = SlackService.__new__(SlackService), []

    def open_dm(users):
        assert users[0].startswith("U"), "사람 ID만 받는다"
        return {"channel": {"id": "D1"}}
    s.client = SimpleNamespace(conversations_open=open_dm, chat_postMessage=lambda channel, **k: posted.append(channel))
    for to in ("C0123", "U0123"):
        assert s.send_cost_alert_dm(to, 4.5, 5, 0.8, "2026-12-26") and s.send_usage_spike_alert_dm(to, {}) and s.send_operator_dm(to, "제목", ["줄"])
    assert posted == ["C0123"] * 3 + ["D1"] * 3


def test_mailbox_whose_every_mail_fails_to_open_counts_as_unreadable(monkeypatch):
    from app.services.gmail_service import GmailService

    class Api:  # users().messages().list(...).execute() 모양만 흉내
        def __init__(self, bad):
            self.bad, self.asked = bad, None
        users = messages = lambda self: self

        def list(self, **_):
            self.asked = None
            return self

        def get(self, id, **_):
            self.asked = id
            return self

        def execute(self):
            if self.asked is None:
                return {"messages": [{"id": "1"}, {"id": "2"}]}
            if self.asked in self.bad:
                raise TimeoutError("quota")
            return {"id": self.asked, "payload": {"headers": [{"name": "Subject", "value": "s"}, {"name": "From", "value": "a@x.com"}]}}
    g = GmailService.__new__(GmailService)
    for bad, unreadable, read in (("12", True, 0), ("1", False, 1)):
        monkeypatch.setattr(g, "_get_gmail_client_for_user", lambda u, bad=bad: Api(bad), raising=False)
        failures = {}
        assert len(g._fetch_unread_for_user("a@x.com", failures=failures)) == read
        assert ("a@x.com" in failures) is unreadable


def test_batch_sends_due_bundle(batch):
    batch.users = ["U1"]
    batch.events = [_event(PROGRESS[0][0], sender=APPLE)]
    batch.run()
    assert batch.slack.messages == []
    batch.at = kst(26, 9, 30)
    batch.run()
    assert len(batch.slack.messages) == 1 and batch.slack.cards == []


# ── 4. 차단 확인창 ────────────────────────────────────────
@pytest.mark.parametrize("sender,subject", [
    ("ad@x.com", "주간 매출 보고"), ("a" * 300 + "@x.com", "가" * 500), (None, None), ("x@y.com", "[NHN Domain] whatsell.co.kr 도메인명 기간연장 안내"),
])
def test_block_confirm_says_what_and_who_within_slack_limits(sender, subject):
    c = build_silence_confirm(sender, subject)
    assert len(c["title"]["text"]) <= 100 and len(c["text"]["text"]) <= 300
    assert "나에게만" in c["title"]["text"] and "나에게만" in c["text"]["text"] and "다시 알림 받기" in c["text"]["text"]
    assert ls.extract_email_type_pattern(subject)[:20] in c["text"]["text"]


def test_card_shape_is_unchanged_except_the_confirm_text():
    from app.services.slack_service import SlackService
    a = AnalysisResult(score=1, category=ImportanceCategory.NOTIFY, reason="r", summary="• 요약")
    blocks = SlackService()._build_blocks(_event("주간 보고", sender="a@x.com"), a)
    assert [b["type"] for b in blocks] == ["header", "section", "section", "actions"]
    buttons = blocks[-1]["elements"]
    assert [b["text"]["text"] for b in buttons] == ["Gmail 열기", "읽음 처리", "이런 알림 차단"]
    assert buttons[2]["confirm"] == build_silence_confirm("a@x.com", "주간 보고")


def test_app_review_confirm_names_the_kind_not_the_cut_title():
    text = lambda status: build_silence_confirm(APPLE, STATUS.format(APP, status))["text"]["text"]
    assert "종류: 앱 심사 — 승인됨" in text("Pending Developer Release")
    assert "종류: 앱 심사 진행 소식 (심사 중 등)" in text("In Review")


def test_kind_label_in_slack_cannot_become_a_link():
    from app import main
    label = main._kind_label("a@x.com", "[<https://evil.example|확인>] `안내`")
    assert "<" not in label and "`" not in label and "&lt;https" in label
