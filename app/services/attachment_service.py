"""
attachment_service.py - 알림 카드의 [첨부 받기] 처리

[흐름]
  직원이 [첨부 받기]를 누름 → "가져오는 중" 댓글 → 메일함에서 첨부파일을 하나씩 꺼냄
  → 그 카드의 댓글 하나로 올리고 "가져오는 중"은 지움.
  누른 카드가 있는 방에만 올린다 (카드가 개인 DM이면 본인만 본다).
  지금 그 메일함의 알림을 받는 사람이거나, 관리자가 직접 보내 준 메일일 때만 꺼내 준다.

[어느 서버가 하나]
  버튼을 받은 서버가 바로 시작한다(start). Cloud Run은 요청을 처리하는 동안에만 CPU를 주므로
  main이 이 서버로 '붙잡아 두는 요청'(hold)을 보낸다. 그 요청이 다른 서버로만 가면 여기서는 그만두고(give_up)
  일을 통째로 넘긴다(send). 슬랙에 보이는 것은 모두 _commit 뒤에 보내므로 두 서버가 같은 파일을 올리지 않는다.

[지킬 점]
  - Slack 봇에 files:write 권한이 있어야 한다. 없으면 버튼 자체가 나오지 않는다(SlackService.can_send_files).
  - 서버 메모리가 512MB라 한 번에 한 사람 것만, 파일도 하나씩 처리하고 큰 파일은 Gmail에서 받게 안내한다.
"""
import threading
import time
import uuid
from typing import Callable, List, Optional, Tuple

import requests
from slack_sdk.errors import SlackApiError

from app.utils.logger import get_logger

logger = get_logger("attachment_service")

MAX_FILE_BYTES = 25 * 1024 * 1024  # 이보다 크면 Gmail에서 직접 받게 한다
MAX_WAITING = 4  # 동시에 받아 둘 카드 수 — 기다리는 요청이 서버 자리(8개)를 다 차지해 다른 버튼이 멈추지 않게
HANDED_SECONDS = 60  # 다른 서버에 넘긴 카드를 기억하는 시간 — 그사이 또 누르면 두 번 올라간다 (새 서버가 켜져 끝내기까지 실측 23초)
NOTICE_SECONDS = 10  # 다 올린 뒤 늦은 "가져오는 중" 댓글을 기다려 주는 한도
HOLD_SECONDS = 500  # 붙잡아 두는 요청이 기다리는 한도 (Cloud Run 요청 제한 540초보다 짧게)


class _Task:
    """이 서버가 맡은 카드 하나. AttachmentService._busy에 들어 있는 동안만 '내 일'이다."""
    def __init__(self, card: Tuple[str, str], notice: str = ""):
        self.id = uuid.uuid4().hex
        self.card = card
        self.notice = notice  # "가져오는 중" 댓글 번호
        self.committed = False  # 슬랙에 올리기 시작함 — 이제 넘길 수 없다
        self.closed = False  # 끝났거나 넘김 — 이 뒤에 올라간 "가져오는 중"은 올린 쪽이 스스로 지운다
        self.held = threading.Event()  # 붙잡아 두는 요청이 이 서버에 도착했거나, 일이 끝남
        self.done = threading.Event()


class AttachmentService:
    def __init__(self, slack_service, get_gmail: Callable, may_receive: Callable):
        self.slack = slack_service
        self.get_gmail = get_gmail
        self.may_receive = may_receive  # (user_id, channel, owner, message_id) -> bool
        self._one_at_a_time = threading.Semaphore(1)
        self._lock = threading.Lock()
        self._busy = {}  # 카드 → _Task. 연달아 눌러도 한 번만 올린다
        self._handed = {}  # 다른 서버에 넘긴 카드 → 넘긴 시각

    # ── 시작 ────────────────────────────────────────
    def start(self, job: dict) -> Optional[_Task]:
        """이 서버에서 바로 시작하고 돌아온다. 이미 하고 있거나 방금 다른 서버에 넘긴 카드, 몰려 있을 때는 None."""
        with self._lock:
            handed_at = self._handed.get((job["channel"], job["thread_ts"]))
        if handed_at is not None and time.monotonic() - handed_at < HANDED_SECONDS:
            return None
        task = self._take(job)
        if task:
            notice = threading.Thread(target=self._post_notice, args=(task,), daemon=True)
            notice.start()
            threading.Thread(target=self._run, args=(task, job, notice), daemon=True).start()
        return task

    def send(self, job: dict, notice: str = "") -> bool:
        """다른 서버가 넘긴 일을 처음부터 끝까지 한다. 못 올리면 이유를 댓글로 알린다."""
        task = self._take(job, notice)
        if task:
            return self._run(task, job)
        self.remove_notice(job["channel"], notice)
        return False

    def hold(self, task_id: str) -> bool:
        """그 일이 이 서버에 있으면 끝날 때까지 기다린다(그동안 CPU가 유지된다). 없으면 바로 False.

        하나만 붙잡고 있으면 되므로 뒤늦게 온 요청은 바로 돌려보낸다 — 카드 하나가 서버 자리 여러 개를 차지하지 않게.
        """
        with self._lock:
            task = next((t for t in self._busy.values() if t.id == task_id), None)
            already = task and task.held.is_set()
            if task:
                task.held.set()
        if task and not already:
            task.done.wait(HOLD_SECONDS)
        return bool(task)

    def give_up(self, task: _Task) -> Optional[str]:
        """아직 슬랙에 올리기 전이면 여기서는 그만두고 "가져오는 중" 댓글 번호를 돌려준다(아직 안 올라갔으면 빈 글자).

        None이면 이미 올리고 있거나 끝난 일이라 넘기면 안 된다 — 두 번 간다.
        """
        with self._lock:
            if task.committed or self._busy.get(task.card) is not task:
                return None
            del self._busy[task.card]
            now = time.monotonic()
            self._handed = {c: t for c, t in self._handed.items() if now - t < HANDED_SECONDS}
            self._handed[task.card] = now
            task.closed = True
            return task.notice

    def handed_over(self, job: dict) -> None:
        """넘긴 일이 끝났다(성공이든 실패든). 이제 다시 누르면 새로 시작한다."""
        with self._lock:
            self._handed.pop((job["channel"], job["thread_ts"]), None)

    def _take(self, job: dict, notice: str = "") -> Optional[_Task]:
        card = (job["channel"], job["thread_ts"])
        with self._lock:
            if card in self._busy:
                return None
            if len(self._busy) < MAX_WAITING:
                self._busy[card] = task = _Task(card, notice)
                return task
        self.say(*card, "지금 첨부파일 요청이 몰려 있습니다. 1분쯤 뒤에 다시 눌러 주세요.")
        return None

    def _commit(self, task: _Task) -> bool:
        with self._lock:
            task.committed = self._busy.get(task.card) is task
            return task.committed

    # ── 처리 ────────────────────────────────────────
    def _run(self, task: _Task, job: dict, notice: Optional[threading.Thread] = None) -> bool:
        channel, thread_ts = task.card
        short_id = job["message_id"][:30]
        uploaded: List[dict] = []
        try:
            try:
                uploaded, text = self._collect(task, job)
            except Exception as e:
                text = self._explain(e, short_id)
            if not self._commit(task):
                return False  # 다른 서버에 넘겼다
            if uploaded:
                try:
                    self.slack.client.files_completeUploadExternal(
                        files=uploaded, channel_id=channel, thread_ts=thread_ts,
                        initial_comment=f"요청하신 첨부파일 {len(uploaded)}개입니다.")
                    logger.info(f"Attachments sent for {short_id}: {len(uploaded)} ok")
                except Exception as e:
                    uploaded, text = [], self._explain(e, short_id)
            if text:
                self.say(channel, thread_ts, text)
            if notice:
                notice.join(NOTICE_SECONDS)
            with self._lock:
                task.closed = True
                posted = task.notice
            self.remove_notice(channel, posted)
            return bool(uploaded)
        finally:
            with self._lock:
                if self._busy.get(task.card) is task:
                    del self._busy[task.card]
            task.done.set()
            task.held.set()

    def _collect(self, task: _Task, job: dict) -> Tuple[List[dict], str]:
        """첨부파일을 슬랙에 옮겨 둔다(아직 아무에게도 안 보임). (옮긴 파일, 댓글로 알릴 말)을 돌려준다."""
        message_id, owner = job["message_id"], job["owner"]
        if not self.may_receive(job["user_id"], job["channel"], owner, message_id):
            logger.warning(f"Attachment request refused: {job['user_id']} is not on {owner}")
            return [], "지금 이 메일함의 알림을 받는 분만 첨부파일을 받을 수 있습니다."
        uploaded: List[dict] = []
        skipped: List[str] = []
        with self._one_at_a_time:
            gmail = self.get_gmail()
            files = gmail.list_attachments(message_id, owner)
            if not files:
                return [], "메일함에서 첨부파일을 찾지 못했습니다. 메일이 지워졌을 수 있습니다."
            for file in files:
                if self._busy.get(task.card) is not task:
                    break  # 다른 서버에 넘긴 일
                if file["size"] > MAX_FILE_BYTES:
                    skipped.append(file["name"])
                    continue
                try:
                    data = gmail.read_attachment(file, owner)
                    slot = self.slack.client.files_getUploadURLExternal(filename=file["name"], length=len(data))
                    requests.post(slot["upload_url"], data=data, timeout=120).raise_for_status()
                    uploaded.append({"id": slot["file_id"], "title": file["name"]})
                except SlackApiError as e:
                    if e.response["error"] == "missing_scope":
                        raise
                    logger.error(f"Slack refused one attachment of {message_id[:30]}: {e.response['error']}")
                    skipped.append(file["name"])
                except Exception as e:
                    logger.error(f"One attachment of {message_id[:30]} failed: {type(e).__name__}")
                    skipped.append(file["name"])
        if not skipped:
            return uploaded, ""
        return uploaded, "다음 파일은 올리지 못했습니다. [Gmail 열기]로 받아 주세요.\n" + "\n".join(f"• {n}" for n in skipped[:10])

    @staticmethod
    def _explain(e: Exception, short_id: str) -> str:
        if isinstance(e, SlackApiError):
            reason = e.response["error"]
            logger.error(f"Attachment upload failed for {short_id}: {reason}")
            return ("알림 봇에 파일을 올릴 권한이 없습니다. 관리자에게 알려 주세요." if reason == "missing_scope"
                    else "첨부파일을 올리지 못했습니다. [Gmail 열기]로 받아 주세요.")
        logger.error(f"Attachment send failed for {short_id}: {type(e).__name__}: {e}")
        return "첨부파일을 가져오지 못했습니다. 잠시 뒤 다시 누르거나 [Gmail 열기]로 받아 주세요."

    # ── 댓글 ────────────────────────────────────────
    def say(self, channel: str, thread_ts: str, text: str) -> str:
        """카드의 댓글로 알리고 그 댓글 번호를 돌려준다. 못 보내면 빈 글자."""
        from app.services.slack_service import escape_mrkdwn
        try:
            sent = self.slack.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=escape_mrkdwn(text), unfurl_links=False)
            return sent["ts"]
        except Exception as e:
            logger.error(f"Could not post attachment notice: {e}")
            return ""

    def _post_notice(self, task: _Task) -> None:
        notice = self.say(*task.card, "첨부파일을 가져오는 중입니다. 잠시만 기다려 주세요.")
        with self._lock:
            task.notice = notice
            too_late = task.closed  # 지울 사람이 번호를 받지 못했으니 여기서 지운다
        if too_late:
            self.remove_notice(task.card[0], notice)

    def remove_notice(self, channel: str, notice: str) -> None:
        if not notice:
            return
        try:
            self.slack.client.chat_delete(channel=channel, ts=notice)
        except Exception as e:
            logger.warning(f"Could not remove attachment notice: {e}")
