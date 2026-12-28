"""
ops_monitor.py - 메일 확인이 멈추거나 메일함을 못 읽을 때 운영자에게 알리기

[왜 필요한가] (2026-12-26)
  한도 초과·오류로 배치가 멈춰도 서버 기록에만 남아 아무도 몰랐고, 읽지 못하는 메일함 6개도
  화면 어디에도 나오지 않았다. 알림이 '안 오는 것'은 직원이 알아채기 어려우므로 운영자에게 먼저 알린다.

[알리는 경우] — 받는 사람: 관리자 화면 [설정 > 비용 알림]의 담당자
  1. 한도 초과로 멈춤        : 바로
  2. 일시 중지를 켜 둔 채로  : 1시간이 지나면
  3. 오류로 확인이 안 됨     : 마지막 정상 확인에서 15분이 지나면
     → 1~3은 멈출 때마다 한 번, 계속 멈춰 있으면 매일 오전 9시에 다시 한 번
  4. 다시 시작됨             : 1~3을 알렸거나 30분 넘게 멈췄다가 정상으로 돌아온 첫 배치 때 (서버 자체가 꺼져 있던 경우 포함)
  5. 메일함을 못 읽음        : 30분 넘게 계속되면 메일함마다 한 번

  같은 알림이 두 번 가지 않도록 메일 알림과 같은 '보내는 중' 표시(state_store.claim)를 쓴다.
  저장소가 고장 나 표시를 못 남기면 이 서버의 기억만으로 반복을 막고 보낸다(고장이야말로 알려야 하므로).

  서버가 통째로 꺼지면 스스로 알릴 수 없다 → 4번으로 복구 때 알리고, 관리자 첫 화면이 '멈춤'으로 표시한다.

[Firestore] system_control/ops_alerts   : open(멈춤을 알린 뒤 아직 '다시 시작'을 안 알렸으면 멈춘 시각),
                                          한도 초과로 건너뛴 마지막 시각과 이유(관리자 화면이 읽음)
            system_control/mailbox_health: 못 읽는 메일함 목록 (관리자 화면도 읽음)

이 모듈의 오류는 메일 알림에 영향을 주지 않는다(모두 기록만 하고 넘어감).
"""
import functools
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.services.bundle_service import is_night
from app.services.settings_store import DEFAULT_COST_ALERT_RECIPIENT, QUICK, SYSTEM_CONTROL_COLLECTION
from app.services.slack_service import escape_mrkdwn, to_kst
from app.utils.logger import get_logger

logger = get_logger("ops_monitor")

OPS_ALERTS_DOC = "ops_alerts"
MAILBOX_HEALTH_DOC = "mailbox_health"

FAILURE_AFTER = timedelta(minutes=15)
RECOVERY_AFTER = timedelta(minutes=30)
PAUSE_REMINDER_AFTER = timedelta(hours=1)
MAILBOX_AFTER = timedelta(minutes=30)
ALERT_DAY_STARTS_AT = 9   # 같은 일을 다시 알리는 시각(한국 시간) — 자정에 울리지 않게
MAX_MAILBOX_LINES = 20


class BatchStoppedError(RuntimeError):
    """운영자에게 그대로 보여 줄 수 있는 쉬운 말로 된 배치 실패 이유."""


def mailbox_problem(error: Any) -> str:
    """메일함을 못 읽은 이유를 쉬운 말로 바꾼다."""
    text = str(error).lower()
    if "invalid email or user id" in text or "account not found" in text or "account has been deleted" in text:
        return "없는 계정 (퇴사·삭제 등)"
    if "unauthorized_client" in text or "mail service not enabled" in text or "failedprecondition" in text:
        return "개인 메일함이 아닌 주소 (그룹·별칭 등)"
    return "구글 쪽 오류"


def _parse(value: Any) -> Optional[datetime]:
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _clock(at: datetime) -> str:
    at = to_kst(at)
    return f"{at.month}월 {at.day}일 {at:%H:%M}"


def _length(d: timedelta) -> str:
    minutes = int(d.total_seconds() // 60)
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    return " ".join(f"{n}{unit}" for n, unit in ((days, "일"), (hours, "시간"), (minutes, "분")) if n) or "1분 미만"


def _never_raise(method):
    @functools.wraps(method)
    def wrapped(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Exception as e:
            logger.error(f"Ops monitor {method.__name__} failed: {e}")
    return wrapped


class OpsMonitor:
    def __init__(self, state_store, slack_service):
        self.state_store = state_store
        self.slack_service = slack_service
        self._told = set()                       # 이 서버가 이미 알린 것 (저장소가 고장 나도 5분마다 반복하지 않도록)
        self._failures = 0
        self._skipped_at: Optional[datetime] = None  # 한도 초과·일시 중지로 마지막에 건너뛴 시각
        self._last_ok: Optional[datetime] = None  # 저장소를 못 읽을 때 쓰는 마지막 정상 시각
        self._open: Optional[datetime] = None     # 저장하지 못한 open

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    @staticmethod
    def _doc(settings, name: str):
        db = getattr(settings, "db", None)
        return db.collection(SYSTEM_CONTROL_COLLECTION).document(name) if db else None

    @staticmethod
    def _recipient(settings) -> str:
        return settings.get_cost_alert_settings()["slack_channel"] if settings else DEFAULT_COST_ALERT_RECIPIENT

    def _send_once(self, settings, key: str, title: str, lines: List[str]) -> bool:
        """같은 key로는 한 번만 보낸다. 보냈거나 이미 처리된 것이면 True, 전송에 실패해 다음에 다시 보내야 하면 False."""
        if key in self._told:
            return True
        claimed = self.state_store.claim(f"ops:{key}", "operator")
        if claimed is False:
            # 다른 서버가 '보내는 중'인 것은 끝난 것이 아니다 — 그쪽이 실패하면 다음 배치가 다시 보내야 한다
            return self.state_store.is_sent(f"ops:{key}", "operator")
        sent = False
        try:
            sent = self.slack_service.send_operator_dm(self._recipient(settings), title, lines)
        finally:
            if sent:
                self._told.add(key)
            if claimed:
                (self.state_store.mark_processed if sent else self.state_store.release)(f"ops:{key}", "operator")
        return sent

    def _stop_key(self, kind: str, since: Optional[datetime]) -> str:
        """이번 멈춤을 가리키는 이름. 같은 멈춤은 하루 한 번, 다시 시작했다가 또 멈추면 새로 알린다."""
        day = (to_kst(self._now()) - timedelta(hours=ALERT_DAY_STARTS_AT)).strftime("%Y-%m-%d")
        return f"{kind}:{day}:{since:%m%d%H%M}" if since else f"{kind}:{day}"

    def _save(self, settings, data: Dict[str, Any]) -> bool:
        try:
            ref = self._doc(settings, OPS_ALERTS_DOC)
            if ref:
                ref.set(data, merge=True, **QUICK)
            return bool(ref)
        except Exception as e:
            logger.error(f"Could not save ops alert record: {e}")
            return False

    def _save_open(self, settings, since: datetime) -> None:
        self._open = None if self._save(settings, {"open": since.isoformat()}) else since

    # ── 1·2. 건너뛴 배치 ──────────────────────────────
    @_never_raise
    def on_skip(self, settings, status: Dict[str, Any], reason: str) -> None:
        self._failures, self._skipped_at = 0, self._now()  # 상태는 읽었으므로 '연달아 실패'가 아니다
        if status.get("enabled", True):
            monthly = reason.startswith("월")
            wait = "다음 달 1일이 되면" if monthly else "밤 12시가 지나면"
            last = _parse(status.get("last_batch_at"))
            self._send_once(settings, self._stop_key("limit", last), "🛑 메일 알림이 멈췄습니다", [
                f"이유: {escape_mrkdwn(reason)}",
                f"{wait} 자동으로 다시 시작합니다. 그때까지 새로 온 메일은 직원들에게 알리지 않습니다.",
                f"더 일찍 시작하려면 {'한 달 비용' if monthly else '하루'} 한도를 올려야 합니다. 올리면 5분 안에 다시 시작합니다.",
            ])
            self._save(settings, {"skipped_at": self._now().isoformat(), "skip_reason": reason, **({"open": last.isoformat()} if last else {})})
            return
        paused_at = _parse(status.get("paused_at"))
        if paused_at and self._now() - paused_at < PAUSE_REMINDER_AFTER:
            return
        told = self._send_once(settings, self._stop_key("paused", paused_at), "⏸️ 메일 알림이 꺼져 있습니다", [
            f"{_clock(paused_at)}에 일시 중지한 뒤 {_length(self._now() - paused_at)}이 지났습니다." if paused_at else "일시 중지된 상태입니다.",
            "켜기 전까지 직원들에게 메일 알림이 가지 않습니다. 관리자 첫 화면의 [시스템 재시작]을 누르면 다시 켜집니다.",
        ])
        if told and paused_at:
            self._save_open(settings, paused_at)

    def _last_skip(self, settings) -> Optional[datetime]:
        """마지막으로 건너뛴 시각. 서버가 새로 켜졌거나 다른 서버가 건너뛰었을 수 있어 저장된 것도 본다."""
        stored = None
        try:
            ref = self._doc(settings, OPS_ALERTS_DOC)
            stored = _parse((ref.get(**QUICK).to_dict() or {}).get("skipped_at")) if ref else None
        except Exception as e:
            logger.error(f"Could not read ops alert record: {e}")
        return max((at for at in (stored, self._skipped_at) if at), default=None)

    # ── 3. 실패한 배치 ────────────────────────────────
    @_never_raise
    def on_failure(self, settings, status: Dict[str, Any], error: Exception) -> None:
        self._failures += 1
        # 저장소 고장으로 못 읽었으면 연달아 실패한 횟수로 판단한다. 이 서버가 기억하는 시각은 적어 주기만 한다
        # (일시 중지해 둔 동안에는 오래된 시각이라, 한 번 못 읽은 것만으로 '멈췄다'고 알리게 된다)
        saved = _parse(status.get("last_batch_at"))
        last = saved or self._last_ok
        stopped = self._now() - saved >= FAILURE_AFTER if saved else self._failures >= 3
        if stopped and saved:  # 한도 초과 등으로 건너뛰던 중이면 정상 시각이 오래된 것이 당연하다 → 마지막으로 건너뛴 때부터 잰다
            skipped = self._last_skip(settings)
            stopped = not skipped or self._now() - skipped >= FAILURE_AFTER
        if not stopped:
            return
        why = str(error) if isinstance(error, BatchStoppedError) else f"프로그램 오류 ({type(error).__name__})"
        told = self._send_once(settings, self._stop_key("failure", last), "🛑 메일 확인이 안 되고 있습니다", [
            f"마지막으로 정상 확인한 시각: {_clock(last)} ({_length(self._now() - last)} 전)" if last else "최근 확인이 연달아 실패했습니다.",
            f"이유: {escape_mrkdwn(why)}",
            "5분마다 다시 시도하고 있고, 다시 되면 알려 드립니다. 그때까지 메일 알림이 늦어집니다.",
        ])
        if told:
            self._save_open(settings, last or self._open or self._now())

    # ── 4. 정상 배치 ──────────────────────────────────
    @_never_raise
    def on_success(self, settings, status_before: Dict[str, Any]) -> None:
        now, last = self._now(), _parse(status_before.get("last_batch_at"))
        self._failures, self._last_ok = 0, now
        saved = None
        try:
            ref = self._doc(settings, OPS_ALERTS_DOC)
            saved = _parse((ref.get(**QUICK).to_dict() or {}).get("open")) if ref else None
        except Exception as e:
            logger.error(f"Could not read ops alert record: {e}")
        since = saved or self._open or (last if last and now - last >= RECOVERY_AFTER else None)
        if not since:
            return
        if not saved:
            self._save_open(settings, since)  # 먼저 남겨야 전송이 실패해도 다음 배치가 다시 보낸다
        gap = now - since
        if self._send_once(settings, f"recovered:{since:%Y%m%d%H%M}", "✅ 메일 확인이 다시 시작됐습니다", [
            f"{_clock(since)}부터 {_clock(now)}까지 {_length(gap)} 동안 메일을 확인하지 못했습니다.",
            f"그 사이 온 메일 중 아직 안 읽은 것은 {'급한 것만 지금, 나머지는 아침에 모아서' if is_night(now) else '지금부터'} 알립니다." if gap < timedelta(hours=23)
            else "온 지 하루가 넘은 메일은 알림이 가지 않으니, 그 기간의 메일은 메일함에서 직접 확인해 주세요.",
        ]):
            self._open = None
            self._save(settings, {"open": None})

    # ── 5. 못 읽는 메일함 ─────────────────────────────
    @_never_raise
    def check_mailboxes(self, settings, failures: Dict[str, str], people: Dict[str, List[str]]) -> None:
        """failures: {메일 주소: 이유}, people: {메일 주소: 그 메일을 받는 직원 Slack ID 목록}"""
        ref = self._doc(settings, MAILBOX_HEALTH_DOC)
        if not ref:
            return
        now = self._now()
        before = (ref.get(**QUICK).to_dict() or {}).get("failing") or {}
        failing = {
            email: {
                "since": (before.get(email) or {}).get("since") or now.isoformat(),
                "reason": reason,
                "alerted_at": (before.get(email) or {}).get("alerted_at"),
            } for email, reason in failures.items()
        }
        key = lambda e: f"mailbox:{e}:{failing[e]['since']}"
        for email, f in failing.items():
            if not f["alerted_at"] and key(email) in self._told:  # 알렸는데 저장하지 못한 것 → 이번에 다시 저장
                f["alerted_at"] = now.isoformat()
        new = sorted(e for e, f in failing.items()
                     if not f["alerted_at"] and now - (_parse(f["since"]) or now) >= MAILBOX_AFTER)
        if new:
            to_channel = self._recipient(settings).startswith(("C", "G"))  # 채널에 이름을 적으면 직원들이 호출된다
            lines = []
            for email in new[:MAX_MAILBOX_LINES]:
                who = "" if to_channel else " · 받는 직원: " + (", ".join(f"<@{uid}>" for uid in people.get(email, [])) or "없음")
                lines.append(f"• *{escape_mrkdwn(email)}* — {failing[email]['reason']}{who}")
            if len(new) > MAX_MAILBOX_LINES:
                lines.append(f"• 그 밖에 {len(new) - MAX_MAILBOX_LINES}개")
            lines.append("이 주소로 온 메일은 알림이 가지 않습니다. 더 쓰지 않는 주소면 관리자 화면의 사용자 설정에서 빼 주세요."
                         + (" 받는 직원은 관리자 첫 화면에 나옵니다." if to_channel else ""))
            if self._send_once(settings, "+".join(map(key, new)), f"📭 메일함 {len(new)}개를 읽지 못하고 있습니다", lines):
                for email in new:
                    self._told.add(key(email))
                    failing[email]["alerted_at"] = now.isoformat()
        if failing != before:
            ref.set({"failing": failing, "updated_at": now.isoformat()}, **QUICK)
