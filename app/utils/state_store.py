"""
state_store.py - 중복 알림 방지 상태 관리

[역할]
  같은 메일에 대해 같은 대상에게 중복 알림을 보내지 않도록 관리.
  두 가지 중복 방지 메커니즘:
  1. Message ID 기반: 동일 메일 ID + 동일 대상 → 중복
  2. Content 기반: 동일 발신자 + 동일 제목 + 동일 대상 (10분 윈도우) → 중복

[보내기 순서] (2026-12-26) — 같은 알림이 두 번 가지 않게
  claim(보내는 중 표시) → Slack 전송 → mark_processed(보냄) / release(실패 → 표시 지움)
  예전에는 보낸 '뒤'에만 기록해서, 배치 두 개가 겹치거나 같은 메일이 여러 메일함에 동시에 오면
  둘 다 '아직 안 보냄'으로 보고 두 번 보냈다. 표시만 남기고 서버가 죽은 경우에는
  CLAIM_LEASE_MINUTES 뒤 다른 배치가 이어받으므로 빠지는 알림은 없다.

[구현체]
  - FileStateStore: 로컬 개발용 (state.json 파일)
  - FirestoreStateStore: 프로덕션용 (Cloud Run, 다중 인스턴스 지원)
    - processed_notifications: Message ID 기반 (TTL 7일)
    - notification_throttling: Content 기반 (TTL 1시간)

[팩토리]
  create_state_store() → FIRESTORE_PROJECT_ID 설정 시 Firestore, 아니면 File
"""
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from abc import ABC, abstractmethod
from typing import Optional, List, Dict
from pathlib import Path
from app.utils.logger import get_logger

logger = get_logger("state_store")

# Firestore 관련 import (lazy loading으로 처리)
_firestore_client = None
_firestore_lock = threading.Lock()

# '보내는 중' 표시가 이만큼 지나도록 '보냄'이 되지 않으면 보내던 서버가 멈춘 것으로 보고 이어받는다
CLAIM_LEASE_MINUTES = 10

class StateStore(ABC):
    @abstractmethod
    def get_last_fetched_time(self) -> datetime:
        """Get the timestamp of the last successfully processed batch."""
        pass

    @abstractmethod
    def set_last_fetched_time(self, timestamp: datetime):
        """Update the last fetched timestamp."""
        pass
        
    @abstractmethod
    def is_processed(self, message_id: str, target_id: str) -> bool:
        """Check if a specific notification for a message has already been sent."""
        pass
        
    @abstractmethod
    def is_duplicate_by_content(self, sender: str, subject: str, target_id: str, window_minutes: int = 10) -> bool:
        """Check if a notification with same sender/subject was recently sent to the target."""
        pass
        
    @abstractmethod
    def mark_processed(self, message_id: str, target_id: str, sender: str = None, subject: str = None):
        """Mark a notification as sent with optional content info for duplicate checking."""
        pass

    def is_sent(self, message_id: str, target_id: str) -> bool:
        """전송까지 끝났는지. is_processed와 달리 '보내는 중'은 아직 아닌 것으로 본다."""
        return self.is_processed(message_id, target_id)

    # ── 보내기 직전 표시 (저장소가 없을 때는 이 프로그램 안에서만 겹침을 막는다) ──
    _local_claims: set = set()
    _local_claims_lock = threading.Lock()

    def claim(self, message_id: str, target_id: str) -> Optional[bool]:
        """이 사람에게 이 메일을 내가 보내겠다고 먼저 표시한다.

        True: 내가 보낸다 / False: 이미 보냈거나 다른 쪽이 보내는 중 / None: 표시를 남기지 못함(보내지 말 것)
        True를 받았으면 반드시 mark_processed(성공) 또는 release(실패)로 끝내야 한다.
        """
        with self._local_claims_lock:
            if (message_id, target_id) in self._local_claims or self.is_processed(message_id, target_id):
                return False
            self._local_claims.add((message_id, target_id))
            return True

    def release(self, message_id: str, target_id: str):
        """보내지 못했을 때 표시를 지워 다음 배치가 다시 보내게 한다."""
        with self._local_claims_lock:
            self._local_claims.discard((message_id, target_id))

class FileStateStore(StateStore):
    """
    Simple file-based state store for local dev / single instance Cloud Run (with volume).
    In production, this should be replaced by Firestore or Redis.
    """
    def __init__(self, file_path: str = "state.json"):
        self.file_path = Path(file_path)
        self.state = self._load()
        
    def _load(self) -> dict:
        if not self.file_path.exists():
            # Default to 10 minutes ago if no state exists
            return {
                "last_fetched_at": (datetime.utcnow() - timedelta(minutes=10)).isoformat(),
                "processed_ids": {},  # Key: message_id, Value: list of target_ids
            }
        try:
            with open(self.file_path, "r") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load state file: {e}")
            return {
                "last_fetched_at": (datetime.utcnow() - timedelta(minutes=10)).isoformat(),
                "processed_ids": {},
            }

    def _save(self):
        try:
            with open(self.file_path, "w") as f:
                json.dump(self.state, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save state file: {e}")

    def get_last_fetched_time(self) -> datetime:
        ts_str = self.state.get("last_fetched_at")
        if ts_str:
            return datetime.fromisoformat(ts_str)
        return datetime.utcnow() - timedelta(minutes=10)

    def set_last_fetched_time(self, timestamp: datetime):
        self.state["last_fetched_at"] = timestamp.isoformat()
        self._save()

    def is_processed(self, message_id: str, target_id: str) -> bool:
        processed = self.state.get("processed_ids", {}).get(message_id, [])
        return target_id in processed

    def is_duplicate_by_content(self, sender: str, subject: str, target_id: str, window_minutes: int = 10) -> bool:
        # FileStateStore doesn't efficiently support time-windowed content checks
        # But for local dev, we can iterate through the last entries
        content_key = f"{sender}:{subject}"
        recent_cutoff = (datetime.utcnow() - timedelta(minutes=window_minutes)).isoformat()
        
        # Check against a (hypothetical) recent_content_notifications list
        # To keep it simple for FileStateStore, we'll just check everything
        recent_content = self.state.get("recent_content", {})
        if target_id in recent_content:
            for entry in recent_content[target_id]:
                if entry["content_key"] == content_key and entry["sent_at"] > recent_cutoff:
                    return True
        return False

    def mark_processed(self, message_id: str, target_id: str, sender: str = None, subject: str = None):
        if "processed_ids" not in self.state:
            self.state["processed_ids"] = {}
        
        if message_id not in self.state["processed_ids"]:
            self.state["processed_ids"][message_id] = []
            
        if target_id not in self.state["processed_ids"][message_id]:
            self.state["processed_ids"][message_id].append(target_id)
            
            # Also track recent content for throttling
            if sender and subject:
                if "recent_content" not in self.state:
                    self.state["recent_content"] = {}
                if target_id not in self.state["recent_content"]:
                    self.state["recent_content"][target_id] = []
                
                content_key = f"{sender}:{subject}"
                self.state["recent_content"][target_id].append({
                    "content_key": content_key,
                    "sent_at": datetime.utcnow().isoformat()
                })
                # Keep only last 100 entries per target
                self.state["recent_content"][target_id] = self.state["recent_content"][target_id][-100:]
                
            self._save()
        self.release(message_id, target_id)


def _get_firestore_client():
    """
    Get Firestore client with proper authentication for Cloud Run.
    Handles the case where GOOGLE_APPLICATION_CREDENTIALS is a JSON string.
    """
    global _firestore_client
    
    if _firestore_client is not None:
        return _firestore_client
    
    with _firestore_lock:
        if _firestore_client is not None:
            return _firestore_client
        
        try:
            from google.cloud import firestore
            from app.config import Config
            import google.auth
            from google.oauth2 import service_account
            
            if not Config.FIRESTORE_PROJECT_ID:
                logger.warning("FIRESTORE_PROJECT_ID not set. Firestore StateStore disabled.")
                return None
            
            logger.info(f"Initializing Firestore client for StateStore...")
            
            # GOOGLE_APPLICATION_CREDENTIALS가 JSON 문자열인 경우 처리
            creds_env = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
            
            if creds_env and creds_env.startswith('{'):
                try:
                    import json
                    creds_info = json.loads(creds_env)
                    credentials = service_account.Credentials.from_service_account_info(creds_info)
                    logger.info("Initialized Firestore with JSON credentials from environment")
                except Exception as e:
                    logger.warning(f"Failed to parse GOOGLE_APPLICATION_CREDENTIALS as JSON: {e}")
                    credentials, project = google.auth.default()
            else:
                credentials, project = google.auth.default()
            
            _firestore_client = firestore.Client(
                project=Config.FIRESTORE_PROJECT_ID, 
                credentials=credentials
            )
            
            logger.info("Firestore client initialized successfully for StateStore")
            return _firestore_client
            
        except Exception as e:
            logger.error(f"Failed to initialize Firestore client for StateStore: {e}")
            return None


class FirestoreStateStore(StateStore):
    """
    Firestore-based state store for production Cloud Run deployment.
    Provides persistent storage across multiple instances.
    
    Collections:
    - processed_notifications: Stores message_id + target_id combinations
    - state_metadata: Stores last_fetched_time and other metadata
    """
    
    PROCESSED_COLLECTION = "processed_notifications"
    THROTTLING_COLLECTION = "notification_throttling" # New collection for content-based check
    METADATA_COLLECTION = "state_metadata"
    METADATA_DOC_ID = "global"
    
    # 7일 후 자동 삭제 (TTL)
    PROCESSED_TTL_DAYS = 7
    # 콘텐츠 기반 중복 방지 시간 (기본 10분)
    THROTTLING_TTL_MINUTES = 10
    
    def __init__(self):
        self.db = _get_firestore_client()
        # 보냈는데 '보냄' 기록이 끝내 저장되지 않은 것 — 이 서버가 다시 보내지 않도록 기억하고, 볼 때마다 다시 저장한다
        self._unsaved = set()
        self._claims = {}  # 이 서버가 남긴 '보내는 중' 표시 — 늦게 실패했을 때 다른 서버의 기록을 지우지 않도록 구분한다
        if not self.db:
            logger.warning("Firestore not available. Falling back to in-memory state (중복 알림 발생 가능)")
            # 메모리 기반 fallback
            self._memory_state = {
                "last_fetched_at": (datetime.utcnow() - timedelta(minutes=10)).isoformat(),
                "processed_ids": {},
                "recent_content": {}
            }
    
    def get_last_fetched_time(self) -> datetime:
        if not self.db:
            ts_str = self._memory_state.get("last_fetched_at")
            return datetime.fromisoformat(ts_str) if ts_str else datetime.utcnow() - timedelta(minutes=10)
        
        try:
            doc = self.db.collection(self.METADATA_COLLECTION).document(self.METADATA_DOC_ID).get()
            if doc.exists:
                ts_str = doc.to_dict().get("last_fetched_at")
                if ts_str:
                    return datetime.fromisoformat(ts_str)
            return datetime.utcnow() - timedelta(minutes=10)
        except Exception as e:
            logger.error(f"Error getting last_fetched_time: {e}")
            return datetime.utcnow() - timedelta(minutes=10)

    def set_last_fetched_time(self, timestamp: datetime):
        if not self.db:
            self._memory_state["last_fetched_at"] = timestamp.isoformat()
            return
        
        try:
            self.db.collection(self.METADATA_COLLECTION).document(self.METADATA_DOC_ID).set({
                "last_fetched_at": timestamp.isoformat(),
                "updated_at": datetime.utcnow().isoformat()
            }, merge=True)
        except Exception as e:
            logger.error(f"Error setting last_fetched_time: {e}")

    def _make_doc_id(self, message_id: str, target_id: str) -> str:
        """Create a unique document ID from message_id and target_id."""
        # message_id에는 특수문자가 있을 수 있으므로 안전한 ID 생성
        import hashlib
        combined = f"{message_id}:{target_id}"
        return hashlib.sha256(combined.encode()).hexdigest()[:32]

    def _make_throttling_id(self, sender: str, subject: str, target_id: str) -> str:
        """Create a unique document ID for content-based throttling."""
        import hashlib
        # normalize subject: remove whitespace
        normalized_subject = "".join(subject.split()) if subject else ""
        combined = f"{sender}:{normalized_subject}:{target_id}"
        return hashlib.sha256(combined.encode()).hexdigest()[:32]

    def is_processed(self, message_id: str, target_id: str) -> bool:
        if not self.db:
            processed = self._memory_state.get("processed_ids", {}).get(message_id, [])
            return target_id in processed
        
        if (message_id, target_id) in self._unsaved:
            self._save_sent(message_id, target_id, attempts=1)
            return True

        # 읽기에 실패하면 '안 보냄'으로 여기지 않고 예외를 그대로 올린다 → 이번에는 넘기고 다음 배치가 다시 본다.
        # (False로 돌려주면 이미 묶음으로 받은 메일이 대기열에 다시 들어가 다음 날 또 간다)
        doc = self._processed_ref(message_id, target_id).get()
        return doc.exists and not self._claim_expired(doc.to_dict() or {})

    def is_sent(self, message_id: str, target_id: str) -> bool:
        if not self.db or (message_id, target_id) in self._unsaved:
            return super().is_sent(message_id, target_id)
        doc = self._processed_ref(message_id, target_id).get()
        return doc.exists and (doc.to_dict() or {}).get("status") != "sending"

    def _processed_ref(self, message_id: str, target_id: str):
        return self.db.collection(self.PROCESSED_COLLECTION).document(self._make_doc_id(message_id, target_id))

    @staticmethod
    def _claim_expired(data: dict) -> bool:
        """'보내는 중' 표시만 남고 오래된 기록인지 (status가 없는 예전 기록은 모두 '보냄')."""
        if data.get("status") != "sending":
            return False
        try:
            return datetime.utcnow() - datetime.fromisoformat(data["claimed_at"]) >= timedelta(minutes=CLAIM_LEASE_MINUTES)
        except (KeyError, TypeError, ValueError):
            return True

    def claim(self, message_id: str, target_id: str) -> Optional[bool]:
        if not self.db:
            return super().claim(message_id, target_id)
        if (message_id, target_id) in self._unsaved:
            return False

        from google.api_core.exceptions import AlreadyExists, FailedPrecondition, NotFound
        now = datetime.utcnow()
        data = {
            "message_id": message_id,
            "target_id": target_id,
            "status": "sending",
            "claim": uuid.uuid4().hex,
            "claimed_at": now.isoformat(),
            "expire_at": (now + timedelta(days=self.PROCESSED_TTL_DAYS)).isoformat(),
        }
        try:
            ref = self._processed_ref(message_id, target_id)
            try:
                ref.create(data)
                self._claims[(message_id, target_id)] = data["claim"]
                return True
            except AlreadyExists:
                pass
            doc = ref.get()
            current = doc.to_dict() or {}
            if current.get("claim") == data["claim"]:  # 저장은 됐는데 응답만 늦어 라이브러리가 다시 시도한 경우
                self._claims[(message_id, target_id)] = data["claim"]
                return True
            if not doc.exists or not self._claim_expired(current):
                return False
            # 보내던 서버가 멈춘 표시 → 읽은 뒤 바뀌지 않았을 때만 이어받는다
            ref.update(data, option=self.db.write_option(last_update_time=doc.update_time))
            self._claims[(message_id, target_id)] = data["claim"]
            logger.warning(f"Took over an unfinished send: {message_id} -> {target_id}")
            return True
        except (FailedPrecondition, NotFound):
            return False
        except Exception as e:
            # 표시를 남길 수 없으면 '보냄'도 남길 수 없어 배치마다 또 보내게 된다 → 이번에는 보내지 않는다
            logger.error(f"Could not claim {message_id} -> {target_id}, will retry next batch: {e}")
            return None

    def release(self, message_id: str, target_id: str):
        if not self.db:
            return super().release(message_id, target_id)
        from google.api_core.exceptions import FailedPrecondition, NotFound
        mine = self._claims.pop((message_id, target_id), None)
        try:
            ref = self._processed_ref(message_id, target_id)
            doc = ref.get()
            # 너무 오래 걸려 다른 서버가 이어받았거나 이미 보냈으면 그 기록은 그대로 둔다
            if mine and (doc.to_dict() or {}).get("claim") == mine:
                ref.delete(option=self.db.write_option(last_update_time=doc.update_time))
        except (FailedPrecondition, NotFound):
            pass
        except Exception as e:
            logger.error(f"Could not release {message_id} -> {target_id} (retried after {CLAIM_LEASE_MINUTES} min): {e}")

    def _save_sent(self, message_id: str, target_id: str, attempts: int = 3) -> bool:
        now = datetime.utcnow()
        for i in range(attempts):
            try:
                self._processed_ref(message_id, target_id).set({
                    "message_id": message_id,
                    "target_id": target_id,
                    "status": "sent",
                    "processed_at": now.isoformat(),
                    "expire_at": (now + timedelta(days=self.PROCESSED_TTL_DAYS)).isoformat(),
                })
                self._unsaved.discard((message_id, target_id))
                return True
            except Exception as e:
                logger.error(f"Error marking as processed ({i + 1}/{attempts}): {e}")
                if i + 1 < attempts:
                    time.sleep(0.3 * (i + 1))
        self._unsaved.add((message_id, target_id))
        return False

    def is_duplicate_by_content(self, sender: str, subject: str, target_id: str, window_minutes: int = 10) -> bool:
        if not self.db:
            recent_content = self._memory_state.get("recent_content", {}).get(target_id, [])
            content_key = f"{sender}:{subject}"
            cutoff = (datetime.utcnow() - timedelta(minutes=window_minutes)).isoformat()
            for entry in recent_content:
                if entry["key"] == content_key and entry["sent_at"] > cutoff:
                    return True
            return False
            
        try:
            throttling_id = self._make_throttling_id(sender, subject, target_id)
            doc = self.db.collection(self.THROTTLING_COLLECTION).document(throttling_id).get()
            if doc.exists:
                data = doc.to_dict()
                sent_at = datetime.fromisoformat(data.get("sent_at"))
                if datetime.utcnow() - sent_at < timedelta(minutes=window_minutes):
                    return True
            return False
        except Exception as e:
            logger.error(f"Error checking is_duplicate_by_content: {e}")
            return False

    def mark_processed(self, message_id: str, target_id: str, sender: str = None, subject: str = None):
        if not self.db:
            if "processed_ids" not in self._memory_state:
                self._memory_state["processed_ids"] = {}
            if message_id not in self._memory_state["processed_ids"]:
                self._memory_state["processed_ids"][message_id] = []
            if target_id not in self._memory_state["processed_ids"][message_id]:
                self._memory_state["processed_ids"][message_id].append(target_id)
                
            if sender and subject:
                if "recent_content" not in self._memory_state:
                    self._memory_state["recent_content"] = {}
                if target_id not in self._memory_state["recent_content"]:
                    self._memory_state["recent_content"][target_id] = []
                self._memory_state["recent_content"][target_id].append({
                    "key": f"{sender}:{subject}",
                    "sent_at": datetime.utcnow().isoformat()
                })
            super().release(message_id, target_id)
            return
        
        # 1. RFC822 Message-ID 기반 중복 방지 기록
        self._claims.pop((message_id, target_id), None)
        saved = self._save_sent(message_id, target_id)

        # 2. 콘텐츠 기반 중복 방지(Throttling) 기록
        try:
            if sender and subject:
                throttling_id = self._make_throttling_id(sender, subject, target_id)
                self.db.collection(self.THROTTLING_COLLECTION).document(throttling_id).set({
                    "sender": sender,
                    "subject": subject,
                    "target_id": target_id,
                    "sent_at": datetime.utcnow().isoformat(),
                    # 1시간 정도만 유지하면 충분
                    "expire_at": (datetime.utcnow() + timedelta(hours=1)).isoformat()
                })
                
            logger.info(f"Marked as processed: {message_id} -> {target_id} (Content tracking: {bool(sender)})")
        except Exception as e:
            logger.error(f"Error saving throttling record: {e}")
        return saved


def create_state_store() -> StateStore:
    """
    Factory function to create the appropriate state store.
    Uses Firestore in production (Cloud Run), File-based for local development.
    """
    from app.config import Config
    
    # Firestore 프로젝트 ID가 설정되어 있으면 Firestore 사용 시도
    if Config.FIRESTORE_PROJECT_ID:
        logger.info("Attempting to use FirestoreStateStore...")
        store = FirestoreStateStore()
        if store.db:
            logger.info("FirestoreStateStore initialized successfully")
            return store
        else:
            logger.warning("Firestore not available, falling back to FileStateStore")
    
    # Fallback to FileStateStore
    logger.info("Using FileStateStore (local/development mode)")
    return FileStateStore()

