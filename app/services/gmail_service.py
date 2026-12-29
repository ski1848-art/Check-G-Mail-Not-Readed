"""
gmail_service.py - Gmail API 연동 서비스

[인증 방식]
  Google Workspace 도메인 전체 위임(Domain-wide Delegation)을 사용.
  서비스 계정이 각 사용자의 Gmail에 대리 접근.

[주요 기능]
  - fetch_unread_emails(): 등록된 사용자들의 미읽은 메일을 병렬 조회
  - mark_as_read(): Slack에서 "읽음 처리" 버튼 클릭 시 Gmail UNREAD 라벨 제거
  - fetch_domain_logs(): Admin SDK Reports API로 도메인 전체 메일 로그 조회 (미사용)

[스코프 분리]
  - Admin Reports API: admin.reports.audit.readonly (관리자 전용)
  - Gmail API: gmail.readonly + gmail.modify (사용자별 위임)
  ※ 비관리자에게 Admin 스코프를 요청하면 403 에러 발생하므로 분리 필수
"""
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any
import os
import json
import base64
import re
import unicodedata
import google.auth
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app.models import GmailEvent
from app.config import Config
from app.utils.logger import get_logger

logger = get_logger("gmail_service")

class GmailService:
    """
    Service to interact with Gmail API for fetching unread emails.
    Uses Domain-wide Delegation to access user mailboxes.
    """
    # Separate scopes for Admin-only tasks and User-level tasks
    REPORTS_SCOPES = ['https://www.googleapis.com/auth/admin.reports.audit.readonly']
    GMAIL_SCOPES = [
        'https://www.googleapis.com/auth/gmail.readonly',
        'https://www.googleapis.com/auth/gmail.modify'
    ]
    # Combined scopes for initializing the base credentials
    ALL_SCOPES = REPORTS_SCOPES + GMAIL_SCOPES

    def __init__(self):
        # Load base credentials with all necessary scopes
        self.base_creds = self._load_base_credentials(self.ALL_SCOPES)
        
        # Admin delegated creds for Reports API
        self.admin_creds = self.base_creds.with_scopes(self.REPORTS_SCOPES).with_subject(Config.ADMIN_EMAIL)
        self.admin_service = build('admin', 'reports_v1', credentials=self.admin_creds)
        
        # Default gmail service delegated to admin (for backward compatibility)
        self.creds = self.base_creds.with_scopes(self.GMAIL_SCOPES).with_subject(Config.ADMIN_EMAIL)
        self.gmail_service = build('gmail', 'v1', credentials=self.creds)

    def _load_base_credentials(self, scopes: List[str]):
        """
        Load base Google credentials from GOOGLE_APPLICATION_CREDENTIALS.
        """
        creds_env = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
        
        if not creds_env:
            logger.info("GOOGLE_APPLICATION_CREDENTIALS not set, using default application credentials")
            creds, project = google.auth.default(scopes=scopes)
            if isinstance(creds, service_account.Credentials):
                return creds
            raise ValueError(f"Unsupported credentials type for domain-wide delegation: {type(creds)}")
        
        try:
            creds_info = json.loads(creds_env)
            return service_account.Credentials.from_service_account_info(creds_info, scopes=scopes)
        except (json.JSONDecodeError, ValueError):
            return service_account.Credentials.from_service_account_file(creds_env, scopes=scopes)

    def fetch_domain_logs(self, max_results: int = 1000, start_time: Optional[str] = None, end_time: Optional[str] = None) -> List[GmailEvent]:
        """
        Fetch domain-wide email receive logs using Admin SDK Reports API.
        """
        logger.info(f"Fetching domain-wide mail logs (max {max_results})...")
        all_events = []
        next_page_token = None
        
        now = datetime.now(timezone.utc)
        if not start_time:
            start_time = (now - timedelta(days=29)).isoformat().replace('+00:00', 'Z')
        if not end_time:
            end_time = now.isoformat().replace('+00:00', 'Z')
        
        while len(all_events) < max_results:
            try:
                fetch_count = min(max_results - len(all_events), 1000)
                results = self.admin_service.activities().list(
                    userKey='all',
                    applicationName='gmail',
                    maxResults=fetch_count,
                    pageToken=next_page_token,
                    startTime=start_time,
                    endTime=end_time
                ).execute()
                
                activities = results.get('items', [])
                if not activities: break
                
                for activity in activities:
                    event = self._parse_activity(activity)
                    if event: all_events.append(event)
                
                next_page_token = results.get('nextPageToken')
                if not next_page_token or len(all_events) >= max_results: break
            except Exception as e:
                logger.error(f"Error fetching domain logs: {e}")
                break
                
        return all_events[:max_results]
    
    def _get_gmail_client_for_user(self, user_email: str):
        """
        Create a Gmail API client delegated to a specific user with ONLY Gmail scopes.
        Requesting Admin scopes for a non-admin user causes 403 error.
        """
        delegated_creds = self.base_creds.with_scopes(self.GMAIL_SCOPES).with_subject(user_email)
        return build('gmail', 'v1', credentials=delegated_creds, cache_discovery=False)

    def fetch_unread_emails(self, user_emails: List[str], max_results: int = 50, failures: Optional[dict] = None) -> List[GmailEvent]:
        """
        Fetch unread emails from Gmail for multiple users in parallel.
        failures를 넘기면 읽지 못한 메일함을 {주소: 예외}로 채운다 (운영자 알림용).
        """
        failures = {} if failures is None else failures
        all_events = []
        from concurrent.futures import ThreadPoolExecutor, as_completed
        max_workers = min(len(user_emails), 10)
        
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_user = {executor.submit(self._fetch_unread_for_user, user, max_results, failures): user for user in user_emails}
            for future in as_completed(future_to_user):
                try:
                    user_events = future.result()
                    all_events.extend(user_events)
                except Exception as e:
                    logger.error(f"Error fetching for {future_to_user[future]}: {e}")
                    failures[future_to_user[future]] = e
        
        return all_events
    
    def _fetch_unread_for_user(self, user_email: str, max_results: int = 50, failures: Optional[dict] = None) -> List[GmailEvent]:
        gmail_client = self._get_gmail_client_for_user(user_email)
        query = 'is:unread in:inbox newer_than:1d'
        events = []
        try:
            response = gmail_client.users().messages().list(userId='me', q=query, maxResults=max_results).execute()
            messages = response.get('messages', [])
        except Exception as e:
            logger.error(f"Gmail API error for {user_email}: {e}")
            if failures is not None:
                failures[user_email] = e
            return events

        # 한 통씩 따로 처리한다 — 한 통을 못 읽어도 뒤의 메일은 계속 확인하고,
        # 못 읽은 메일은 안 읽음 상태로 남아 있으므로 다음 배치에서 다시 시도된다.
        unread_errors = []
        for msg_ref in messages:
            try:
                message = gmail_client.users().messages().get(
                    userId='me', id=msg_ref['id'], format='full'
                ).execute()
                event = self._parse_gmail_message(message, user_email)
                if event:
                    events.append(event)
                else:
                    logger.error(f"Gmail message parse failed for {user_email}: id={msg_ref['id']} (skipped, others continue)")
            except Exception as e:
                logger.error(f"Gmail message fetch failed for {user_email}: id={msg_ref.get('id')}: {e} (skipped, others continue)")
                unread_errors.append(e)
        if failures is not None and messages and len(unread_errors) == len(messages):
            failures[user_email] = unread_errors[-1]  # 목록은 받았지만 한 통도 열지 못함 → 못 읽는 메일함으로 본다
        return events
    
    @staticmethod
    def _extract_sender_address(from_header: str) -> str:
        """From 헤더에서 실제 발신 주소만 뽑는다.

        보낸 사람 '이름'에 '<noreply@hometax.go.kr>' 같은 가짜 주소를 넣은 메일이 공식 발신처로 보이지 않도록,
        따옴표로 묶인 이름과 괄호 설명을 걷어낸 뒤 마지막 <주소>를 쓴다. (주소 형식이 특이하면 예전 방식)
        """
        header = from_header or ''
        bare = re.sub(r'\\.', ' ', re.sub(r'"(?:\\.|[^"\\])*"', ' ', header))
        nested = 1
        while nested:  # 괄호 설명은 겹칠 수 있어 안쪽부터 모두 걷어낸다
            bare, nested = re.subn(r'\([^()]*\)', ' ', bare)
        found = re.findall(r'<([^<>\s]*@[^<>\s]*)>', bare)
        if found:
            return found[-1]
        return header.split('<')[1].split('>')[0] if '<' in header else header

    def _parse_gmail_message(self, message: dict, owner_email: str) -> Optional[GmailEvent]:
        try:
            headers = message.get('payload', {}).get('headers', [])
            header_dict = {h['name'].lower(): h['value'] for h in headers}
            subject = header_dict.get('subject', '(제목 없음)')
            from_header = header_dict.get('from', '')
            message_id = header_dict.get('message-id', message['id'])
            sender = self._extract_sender_address(from_header)

            timestamp = datetime.now(timezone.utc)
            if message.get('internalDate'):
                timestamp = datetime.fromtimestamp(int(message.get('internalDate')) / 1000, tz=timezone.utc)

            body_text = self._extract_body_text(message.get('payload', {}))

            bounced = self._is_bounce(message.get('payload', {}))

            raw_data = {'gmail_id': message['id'], 'snippet': message.get('snippet', '')}
            if body_text:
                raw_data['body_text'] = body_text

            return GmailEvent(
                timestamp=timestamp, message_id=message_id, subject=subject, sender=sender,
                owner=owner_email, event_type='UNREAD',
                # 반송 메일에 딸린 것은 아이콘·진단 기록·내가 보냈던 파일뿐이라 첨부로 보여 주지 않는다
                attachments=[] if bounced else self._attachment_names(message.get('payload', {})),
                bounced=bounced, raw_data=raw_data
            )
        except Exception: return None

    @classmethod
    def _is_bounce(cls, payload: dict) -> bool:
        """우리가 보낸 메일이 전달되지 못해 되돌아온 메일인지.

        제목은 서버와 언어마다 다르다("배달되지 않음: …", "Undeliverable: …", "Returned mail: …"). 그래서 반송 메일의
        표준 형식(RFC 3464)에 적힌 결과를 본다. 아직 다시 보내는 중(delayed)이거나 잘 도착했다는 알림(delivered)은 반송이 아니다.
        """
        try:
            mime = payload.get('mimeType', '').lower()
            if mime != 'multipart/report':
                # 전자서명·안내 문구를 붙이느라 한 번 더 감싼 것은 안을 본다 (첨부된 다른 메일의 안은 보지 않는다)
                return mime.startswith('multipart/') and any(cls._is_bounce(p) for p in payload.get('parts') or [])
            for part in payload.get('parts') or []:
                if part.get('mimeType', '').lower() in ('message/delivery-status', 'message/global-delivery-status'):
                    for p in [part, *(part.get('parts') or [])]:
                        data = (p.get('body') or {}).get('data')
                        if data and re.search(r'^Action:\s*failed\b', cls._decode_base64(data), re.IGNORECASE | re.MULTILINE):
                            return True
        except Exception as e:  # 형식이 깨진 메일이라고 알림까지 빠지면 안 된다 — 다른 메일처럼 판단한다
            logger.error(f"Could not read the delivery report: {type(e).__name__}: {e}")
        return False

    @classmethod
    def _attachment_names(cls, payload: dict) -> List[str]:
        try:
            return [f['name'] for f in cls._attachment_parts(payload)]
        except Exception as e:  # 첨부 이름을 못 읽는다고 메일 알림까지 빠지면 안 된다
            logger.error(f"Could not list attachments: {type(e).__name__}: {e}")
            return []

    @classmethod
    def _attachment_parts(cls, payload: dict) -> List[dict]:
        """메일에 붙은 파일 목록 [{name, size, attachment_id, data}]. 본문에 박힌 그림(서명 로고 등)은 뺀다."""
        found = []
        body = payload.get('body') or {}
        if payload.get('filename') and (body.get('attachmentId') or body.get('data')):
            headers = {h['name'].lower(): h['value'].lower() for h in payload.get('headers', [])}
            embedded = (payload.get('mimeType', '').startswith('image/') and 'content-id' in headers
                        and not headers.get('content-disposition', '').startswith('attachment'))
            if not embedded:
                # 맥에서 보낸 한글 이름은 자모가 풀려(NFD) 있어 합쳐 준다. 줄바꿈 같은 제어 문자는 뺀다
                name = ''.join(c for c in unicodedata.normalize('NFC', payload['filename']) if c.isprintable()).strip()
                found.append({'name': name or '이름 없는 파일', 'size': body.get('size', 0),
                              'attachment_id': body.get('attachmentId'), 'data': body.get('data')})
        for part in payload.get('parts') or []:
            found.extend(cls._attachment_parts(part))
        return found

    def list_attachments(self, message_id: str, user_email: str) -> List[dict]:
        """메일 번호(Message-ID)로 첨부파일 목록을 다시 읽는다. 메일이 없으면 빈 목록."""
        messages = self._get_gmail_client_for_user(user_email).users().messages()
        gmail_id = message_id
        if '@' in message_id or message_id.startswith('<'):  # Message-ID가 없는 메일은 Gmail 내부 번호로 저장돼 있다
            if re.search(r'[\s(){}"]', message_id):
                return []  # 번호는 보낸 쪽이 정하는 값이라, 띄어쓰기나 괄호로 다른 검색 조건을 끼워 넣지 못하게 한다
            found = messages.list(userId='me', q=f'rfc822msgid:{message_id} -in:spam', maxResults=1, includeSpamTrash=True).execute().get('messages')
            if not found:
                return []
            gmail_id = found[0]['id']
        message = messages.get(userId='me', id=gmail_id, format='full').execute()
        return [{**f, 'gmail_id': gmail_id, 'messages': messages} for f in self._attachment_parts(message.get('payload', {}))]

    def read_attachment(self, file: dict, user_email: str) -> bytes:
        """list_attachments가 돌려준 파일 하나의 내용."""
        data = file.get('data')
        if not data:
            messages = file.get('messages') or self._get_gmail_client_for_user(user_email).users().messages()  # 목록을 읽은 연결을 그대로 써서 로그인을 한 번 아낀다
            data = messages.attachments().get(
                userId='me', messageId=file['gmail_id'], id=file['attachment_id']).execute()['data']
        return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))

    def _extract_body_text(self, payload: dict) -> Optional[str]:
        """MIME 파트에서 본문 텍스트를 추출. text/plain 우선, text/html 폴백."""
        plain_text = None
        html_text = None

        parts = payload.get('parts', [])
        if not parts:
            # 단일 파트 메시지 (parts가 없는 경우)
            mime_type = payload.get('mimeType', '')
            body_data = payload.get('body', {}).get('data', '')
            if body_data:
                decoded = self._decode_base64(body_data)
                if mime_type == 'text/plain':
                    return decoded
                elif mime_type == 'text/html':
                    return self._strip_html_tags(decoded)
            return None

        for part in parts:
            mime_type = part.get('mimeType', '')
            body_data = part.get('body', {}).get('data', '')

            if mime_type == 'text/plain' and body_data:
                plain_text = self._decode_base64(body_data)
            elif mime_type == 'text/html' and body_data:
                html_text = self._decode_base64(body_data)
            elif mime_type.startswith('multipart/') and part.get('parts'):
                # 중첩된 multipart 처리
                nested = self._extract_body_text(part)
                if nested:
                    return nested

        if plain_text:
            return plain_text
        if html_text:
            return self._strip_html_tags(html_text)
        return None

    @staticmethod
    def _decode_base64(data: str) -> str:
        """URL-safe base64 디코딩."""
        padded = data + '=' * (4 - len(data) % 4) if len(data) % 4 else data
        return base64.urlsafe_b64decode(padded).decode('utf-8', errors='replace')

    @staticmethod
    def _strip_html_tags(html: str) -> str:
        """HTML 태그를 제거하여 plain text로 변환."""
        text = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'</?p[^>]*>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'<[^>]+>', '', text)
        text = re.sub(r'&nbsp;', ' ', text)
        text = re.sub(r'&amp;', '&', text)
        text = re.sub(r'&lt;', '<', text)
        text = re.sub(r'&gt;', '>', text)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text.strip()

    def _parse_activity(self, activity: dict) -> Optional[GmailEvent]:
        try:
            timestamp_str = activity.get('id', {}).get('time')
            timestamp = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
            owner_email = activity.get('actor', {}).get('email')
            events_list = activity.get('events', [])
            if not events_list: return None
            params = {p.get('name'): p.get('value') or p.get('multiValue') for p in events_list[0].get('parameters', [])}
            message_id = params.get('message_id') or params.get('rfc2822_message_id')
            sender = params.get('from_address') or params.get('sender') or owner_email
            if not message_id: return None
            return GmailEvent(
                timestamp=timestamp, message_id=message_id, subject=params.get('subject'),
                sender=sender, owner=owner_email, event_type=events_list[0].get('name', ''),
                raw_data=activity
            )
        except Exception: return None
    
    def is_message_unread(self, message_id: str, user_email: str) -> bool:
        try:
            gmail_client = self._get_gmail_client_for_user(user_email)
            internal_id = message_id
            if '@' in message_id or message_id.startswith('<'):
                res = gmail_client.users().messages().list(userId='me', q=f'rfc822msgid:{message_id}', maxResults=1).execute()
                if not res.get('messages'): return False
                internal_id = res['messages'][0]['id']
            msg = gmail_client.users().messages().get(userId='me', id=internal_id, format='minimal').execute()
            return 'UNREAD' in msg.get('labelIds', [])
        except Exception: return True

    def mark_as_read(self, message_id: str, user_email: str) -> bool:
        """
        Mark a Gmail message as read by removing the UNREAD label.
        """
        try:
            gmail_client = self._get_gmail_client_for_user(user_email)
            internal_msg_id = message_id
            if message_id.startswith('<') or '@' in message_id:
                query = f'rfc822msgid:{message_id}'
                results = gmail_client.users().messages().list(userId='me', q=query, maxResults=1).execute()
                msgs = results.get('messages', [])
                if not msgs:
                    logger.warning(f"Message {message_id} not found to mark as read for {user_email}")
                    return False
                internal_msg_id = msgs[0]['id']

            gmail_client.users().messages().modify(
                userId='me',
                id=internal_msg_id,
                body={'removeLabelIds': ['UNREAD']}
            ).execute()
            logger.info(f"Successfully marked message {message_id} as read for {user_email}")
            return True
        except Exception as e:
            logger.error(f"Failed to mark message {message_id} as read for {user_email}: {e}")
            return False
