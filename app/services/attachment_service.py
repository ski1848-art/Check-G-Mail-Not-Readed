"""
attachment_service.py - 알림 카드의 [첨부 받기] 처리

[흐름]
  직원이 [첨부 받기]를 누름 → 메일함에서 첨부파일을 하나씩 꺼냄 → 그 카드의 댓글 하나로 올림.
  누른 카드가 있는 방에만 올린다 (카드가 개인 DM이면 본인만 본다).
  지금 그 메일함의 알림을 받는 사람이거나, 관리자가 직접 보내 준 메일일 때만 꺼내 준다.

[지킬 점]
  - Slack 봇에 files:write 권한이 있어야 한다. 없으면 버튼 자체가 나오지 않는다(SlackService.can_send_files).
  - 서버 메모리가 512MB라 한 번에 한 사람 것만, 파일도 하나씩 처리하고 큰 파일은 Gmail에서 받게 안내한다.
"""
import threading
from typing import Callable, List

import requests
from slack_sdk.errors import SlackApiError

from app.utils.logger import get_logger

logger = get_logger("attachment_service")

MAX_FILE_BYTES = 25 * 1024 * 1024  # 이보다 크면 Gmail에서 직접 받게 한다
SLOW_BYTES = 5 * 1024 * 1024  # 합쳐서 이보다 크면 시간이 걸리니 먼저 알린다 (20MB에 약 23초)
MAX_WAITING = 4  # 동시에 받아 둘 카드 수 — 기다리는 요청이 서버 자리(8개)를 다 차지해 다른 버튼이 멈추지 않게


class AttachmentService:
    def __init__(self, slack_service, get_gmail: Callable, may_receive: Callable):
        self.slack = slack_service
        self.get_gmail = get_gmail
        self.may_receive = may_receive  # (user_id, channel, owner, message_id) -> bool
        self._one_at_a_time = threading.Semaphore(1)
        self._lock = threading.Lock()
        self._busy = set()  # 처리 중인 카드 — 연달아 눌러도 한 번만 올린다

    def send(self, message_id: str, owner: str, channel: str, thread_ts: str, user_id: str) -> bool:
        """첨부파일을 카드의 댓글로 올린다. 못 올리면 이유를 댓글로 알린다."""
        card = (channel, thread_ts)
        with self._lock:
            if card in self._busy:
                return True
            crowded = len(self._busy) >= MAX_WAITING
            if not crowded:
                self._busy.add(card)
        if crowded:
            self.say(channel, thread_ts, "지금 첨부파일 요청이 몰려 있습니다. 1분쯤 뒤에 다시 눌러 주세요.")
            return False
        try:
            if not self.may_receive(user_id, channel, owner, message_id):
                logger.warning(f"Attachment request refused: {user_id} is not on {owner}")
                self.say(channel, thread_ts, "지금 이 메일함의 알림을 받는 분만 첨부파일을 받을 수 있습니다.")
                return False
            with self._one_at_a_time:
                return self._send(message_id, owner, channel, thread_ts)
        except SlackApiError as e:
            reason = e.response["error"]
            logger.error(f"Attachment upload failed for {message_id[:30]}: {reason}")
            self.say(channel, thread_ts, "알림 봇에 파일을 올릴 권한이 없습니다. 관리자에게 알려 주세요." if reason == "missing_scope"
                      else "첨부파일을 올리지 못했습니다. [Gmail 열기]로 받아 주세요.")
        except Exception as e:
            logger.error(f"Attachment send failed for {message_id[:30]}: {type(e).__name__}: {e}")
            self.say(channel, thread_ts, "첨부파일을 가져오지 못했습니다. 잠시 뒤 다시 누르거나 [Gmail 열기]로 받아 주세요.")
        finally:
            with self._lock:
                self._busy.discard(card)
        return False

    def _send(self, message_id: str, owner: str, channel: str, thread_ts: str) -> bool:
        gmail = self.get_gmail()
        files = gmail.list_attachments(message_id, owner)
        if not files:
            self.say(channel, thread_ts, "메일함에서 첨부파일을 찾지 못했습니다. 메일이 지워졌을 수 있습니다.")
            return False
        if sum(f["size"] for f in files if f["size"] <= MAX_FILE_BYTES) > SLOW_BYTES:
            self.say(channel, thread_ts, f"첨부파일 {len(files)}개를 가져오는 중입니다. 잠시만 기다려 주세요.")
        uploaded: List[dict] = []
        skipped: List[str] = []
        for file in files:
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
        if uploaded:
            self.slack.client.files_completeUploadExternal(
                files=uploaded, channel_id=channel, thread_ts=thread_ts,
                initial_comment=f"요청하신 첨부파일 {len(uploaded)}개입니다.")
        if skipped:
            self.say(channel, thread_ts, "다음 파일은 올리지 못했습니다. [Gmail 열기]로 받아 주세요.\n" + "\n".join(f"• {n}" for n in skipped[:10]))
        logger.info(f"Attachments sent for {message_id[:30]}: {len(uploaded)} ok, {len(skipped)} skipped")
        return bool(uploaded)

    def say(self, channel: str, thread_ts: str, text: str) -> None:
        from app.services.slack_service import escape_mrkdwn
        try:
            self.slack.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=escape_mrkdwn(text), unfurl_links=False)
        except Exception as e:
            logger.error(f"Could not post attachment notice: {e}")
