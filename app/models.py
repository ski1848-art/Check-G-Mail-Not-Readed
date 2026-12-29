"""
models.py - Pydantic 데이터 모델 정의

이메일 처리 파이프라인에서 사용되는 핵심 데이터 구조.

[모델 관계]
  GmailEvent (입력) → Classifier → AnalysisResult (분석 결과)
  GmailEvent + AnalysisResult → Router → NotificationTarget (알림 대상)
  모든 것을 합쳐서 → ProcessedResult (최종 처리 결과, 로깅/디버깅용)
"""
from typing import List, Optional
from pydantic import BaseModel, Field
from enum import Enum
from datetime import datetime

class ImportanceCategory(str, Enum):
    """이메일 중요도 분류 결과 (2단계)"""
    NOTIFY = "notify"   # 알림 전송 대상
    SILENT = "silent"   # 무시 (알림 안 보냄)

class AnalysisSource(str, Enum):
    """분류 결정 주체"""
    RULE = "rule"  # 정적 규칙 (블랙리스트/화이트리스트/키워드)
    LLM = "llm"    # AI 분석 (Claude Haiku)

class GmailEvent(BaseModel):
    """
    Normalized internal representation of a Gmail log event.
    """
    timestamp: datetime
    message_id: str = Field(..., description="Unique Message ID from Gmail")
    subject: Optional[str] = None
    sender: str
    recipients: List[str] = Field(default_factory=list)
    owner: str = Field(..., description="Mailbox owner email (the user who received/sent)")
    event_type: str = Field(..., description="VIEW, RECEIVE, SEND etc.")
    attachments: List[str] = Field(default_factory=list, description="첨부파일 이름 (본문에 박힌 그림 제외)")
    bounced: bool = Field(default=False, description="우리가 보낸 메일이 전달되지 못해 되돌아온 메일(반송)인지")
    
    # Metadata for raw event
    raw_data: dict = Field(default_factory=dict, exclude=True)

class AnalysisResult(BaseModel):
    """
    Result of the importance classification pipeline.
    """
    score: float = Field(..., ge=0.0, le=1.0)
    category: ImportanceCategory
    reason: str
    summary: Optional[str] = Field(None, description="AI-generated 3-line summary")
    todo: Optional[str] = Field(None, description="받는 사람이 할 일 한 줄. 기한이 있으면 ' — 12월 30일까지'가 붙는다")
    source: AnalysisSource = AnalysisSource.RULE
    raw_data: Optional[dict] = Field(default_factory=dict)
    # 이 분류에 사용된 LLM 토큰 사용량(비용 추적용). 병렬 처리 시 공유 상태 대신
    # 결과 객체에 담아 스레드 안전하게 전달한다. 직렬화에서는 제외.
    llm_usage: Optional[dict] = Field(default=None, exclude=True)
    # AI 호출/응답 해석이 실패해 만든 '임시' 결과인지 표시. True면 임계값을 적용하지 않고
    # 저장하지 않아 다음 배치에서 다시 판단한다(2026-11-29 점검 ②).
    ai_failed: bool = Field(default=False, exclude=True)
    # 바로 보내지 않고 아침에 모아 보내는 메일인지 (새벽 알림, 앱 심사 진행 소식 — app/services/bundle_service.py)
    bundle: bool = False
    # 전에 판단해 저장해 둔 결과를 다시 쓴 것인지 (이번 배치에서 새로 처리한 메일이 아님)
    reused: bool = Field(default=False, exclude=True)

class NotificationTarget(BaseModel):
    """
    A destination for the Slack notification.
    """
    target_id: str = Field(..., description="Slack User ID (U...) or Channel ID (C...)")
    target_type: str = Field(..., description="'user' or 'channel'")
    
    def __hash__(self):
        return hash((self.target_id, self.target_type))
    
    def __eq__(self, other):
        return (self.target_id, self.target_type) == (other.target_id, other.target_type)

class ProcessedResult(BaseModel):
    """
    Final aggregation of the processing for logging/debugging.
    """
    event: GmailEvent
    analysis: AnalysisResult
    targets: List[NotificationTarget] = Field(default_factory=list)
    notification_sent: bool = False
    error: Optional[str] = None
    held: bool = False    # 저장소 문제로 판단하지 못하고 다음 배치로 미룬 것

