"""
config.py - 애플리케이션 설정 로더

환경변수(.env)와 JSON 설정 파일(config/)을 통합 관리.
Firestore의 동적 설정(system_settings)과 함께 사용됨.

[주요 설정 항목]
- Slack Bot 토큰/시크릿
- AWS Bedrock (AI 모델) 인증 정보
- Google 서비스 계정 (Gmail API, Firestore)
- 라우팅 소스 (firestore | json)
- 알림 임계값 (score_threshold_notify)
- AI 비용 절감 / 사용량 급증 재발방지 (LLM_SUMMARY_BODY_MAX_CHARS,
  USAGE_SPIKE_MULTIPLIER, USAGE_SPIKE_MIN_CALLS, MONTHLY_LIMIT_COST_USD)
"""
import os
import json
from datetime import time
from pathlib import Path
from typing import Dict, List, Any
from dotenv import load_dotenv
from app.utils.logger import get_logger

# .env는 프로젝트 루트(이 파일의 상위 폴더)에서만 읽는다.
# 인자 없는 load_dotenv()는 상위 폴더를 끝까지 거슬러 올라가며 .env를 찾기 때문에,
# 워크트리(.claude/worktrees/...)에서 실행하면 메인 체크아웃의 운영 .env를 읽어버린다
# (2026-10-28 테스트 환경 오염 원인). 파일이 없으면 조용히 건너뛴다.
# 운영(Cloud Run)은 환경변수를 직접 주입하므로 영향 없음 (override=False 유지).
load_dotenv(Path(__file__).parent.parent / ".env")

logger = get_logger("config")

class Config:
    """
    Application Configuration Loader.
    Loads environment variables and JSON config files.
    """
    
    # Environment Variables
    SLACK_BOT_TOKEN: str = os.environ.get("SLACK_BOT_TOKEN", "")
    SLACK_SIGNING_SECRET: str = os.environ.get("SLACK_SIGNING_SECRET", "")
    LLM_API_KEY: str = os.environ.get("LLM_API_KEY", "")
    GOOGLE_APPLICATION_CREDENTIALS: str = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    ADMIN_EMAIL: str = os.environ.get("ADMIN_EMAIL", "ski1848@hotseller.co.kr")  # Workspace admin for domain-wide delegation
    AWS_ACCESS_KEY_ID: str = os.environ.get("AWS_ACCESS_KEY_ID", "")
    AWS_SECRET_ACCESS_KEY: str = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    AWS_REGION: str = os.environ.get("AWS_REGION", "us-east-1")
    BEDROCK_MODEL_ID: str = os.environ.get("BEDROCK_MODEL_ID", "arn:aws:bedrock:us-east-1:210506716773:inference-profile/us.anthropic.claude-haiku-4-5-20251001-v1:0")
    # Token-Watcher v2 (LLM 프록시 게이트웨이)
    TOKEN_WATCHER_URL: str = os.environ.get("TOKEN_WATCHER_URL", "")
    TOKEN_WATCHER_KEY: str = os.environ.get("TOKEN_WATCHER_KEY", "")
    # 내부 API 인증 키 (Cloud Run 공개 시 /run-batch 등 보호)
    INTERNAL_API_KEY: str = os.environ.get("INTERNAL_API_KEY", "")
    # 내부 기능을 부를 수 있는 구글 서비스 계정(쉼표 구분) — Cloud Scheduler OIDC 토큰 검증용
    INTERNAL_INVOKER_EMAILS: list = [e.strip() for e in os.environ.get("INTERNAL_INVOKER_EMAILS", "").split(",") if e.strip()]
    # 구글 ID 토큰의 대상(aud) 검증값. 비우면 대상 검사는 생략하고 계정 목록만 확인
    INTERNAL_OIDC_AUDIENCE: str = os.environ.get("INTERNAL_OIDC_AUDIENCE", "")
    # Cloud Run에서 키·계정이 모두 비어 있을 때 내부 기능을 열어 둘지(기본: 닫음). 비상용 스위치.
    INTERNAL_AUTH_ALLOW_OPEN: bool = os.environ.get("INTERNAL_AUTH_ALLOW_OPEN", "false").lower() == "true"
    
    # Firestore / Routing
    ROUTING_SOURCE: str = os.environ.get("ROUTING_SOURCE", "firestore") # firestore | json
    FIRESTORE_PROJECT_ID: str = os.environ.get("FIRESTORE_PROJECT_ID", "")
    ROUTING_CACHE_TTL_SEC: int = int(os.environ.get("ROUTING_CACHE_TTL_SEC", "60"))
    LEARNING_ENABLED: bool = os.environ.get("LEARNING_ENABLED", "true").lower() == "true"
    
    # Configuration Paths
    BASE_DIR = Path(__file__).parent.parent  # /app/config.py -> /
    ROUTING_CONFIG_PATH = BASE_DIR / "config" / "routing_rules.json"
    SPAM_FILTER_CONFIG_PATH = BASE_DIR / "config" / "spam_filter.json"
    
    # Defaults
    SCORE_THRESHOLD_NOTIFY = 0.50

    # ── LLM 단가 (100만 토큰당 USD) — Claude Haiku 4.5, 미국 지역(us.) 교차 리전 프로필 기준.
    #    지역 지정 프로필은 전역(global) 단가($1/$5)보다 10% 비싸다. 관리자 화면과 같은 환경변수 이름 ──
    LLM_PRICE_INPUT_PER_1M: float = float(os.environ.get("LLM_PRICE_INPUT_PER_1M", "1.10"))
    LLM_PRICE_OUTPUT_PER_1M: float = float(os.environ.get("LLM_PRICE_OUTPUT_PER_1M", "5.50"))
    LLM_PRICE_CACHE_WRITE_PER_1M: float = float(os.environ.get("LLM_PRICE_CACHE_WRITE_PER_1M", "1.375"))
    LLM_PRICE_CACHE_READ_PER_1M: float = float(os.environ.get("LLM_PRICE_CACHE_READ_PER_1M", "0.11"))

    # 새벽 알림과 앱 심사 진행 소식을 모아 보내는 시각(한국 시간). 자정부터 이 시각까지 온 알림은 기다렸다가 한 통으로 간다
    BUNDLE_TIME_KST: time = time.fromisoformat(os.environ.get("BUNDLE_TIME_KST", "09:30"))

    # AI 판단이 연속 실패한 메일을 '안전을 위해 알림'으로 넘기기까지의 시도 횟수
    AI_FAILURE_MAX_RETRIES: int = int(os.environ.get("AI_FAILURE_MAX_RETRIES", "3"))

    # ── AI 비용 절감 / 재발 방지 설정 ───────────────────────────────
    # 요약(summary) 생성 시 LLM에 전달할 본문 최대 글자 수.
    # 중요도 '판단'에는 본문을 넣지 않고(비용 절감), 알림 대상(NOTIFY) 요약에만 본문 사용.
    LLM_SUMMARY_BODY_MAX_CHARS: int = int(os.environ.get("LLM_SUMMARY_BODY_MAX_CHARS", "1000"))
    # 최근 평균 대비 이 배수 이상으로 오늘 총비용/통당 비용이 뛰면 '급증'으로 판정하여 알림
    USAGE_SPIKE_MULTIPLIER: float = float(os.environ.get("USAGE_SPIKE_MULTIPLIER", "3.0"))
    # 급증 판정을 위한 오늘의 최소 표본(LLM 처리 건수) — 표본이 적으면 오탐 방지 위해 판정 보류
    USAGE_SPIKE_MIN_CALLS: int = int(os.environ.get("USAGE_SPIKE_MIN_CALLS", "20"))
    # 월 비용 상한(USD) — 초과 시 배치 자동 중단. Firestore system_control에서 재정의 가능
    MONTHLY_LIMIT_COST_USD: float = float(os.environ.get("MONTHLY_LIMIT_COST_USD", "30.0"))
    
    @classmethod
    def load_routing_rules(cls) -> List[Dict[str, Any]]:
        """Load email routing rules from JSON."""
        return cls._load_json_config(cls.ROUTING_CONFIG_PATH, [])

    @classmethod
    def load_spam_filter(cls) -> Dict[str, Any]:
        """Load spam/noise filter rules (blacklists, keywords)."""
        return cls._load_json_config(cls.SPAM_FILTER_CONFIG_PATH, {"blacklist_domains": [], "keywords": []})
    
    @staticmethod
    def _load_json_config(path: Path, default: Any) -> Any:
        try:
            if not path.exists():
                logger.warning(f"Config file not found: {path}. Using default.")
                return default
            
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load config {path}: {e}")
            return default

    @classmethod
    def validate(cls):
        """Check if essential configuration is present."""
        if not cls.SLACK_BOT_TOKEN:
            logger.warning("SLACK_BOT_TOKEN is missing. Notification will fail.")
        if not cls.SLACK_SIGNING_SECRET:
            logger.warning("SLACK_SIGNING_SECRET is missing. Slack signature verification will be skipped.")
        if not cls.LLM_API_KEY:
            logger.warning("LLM_API_KEY is missing. AI analysis will be skipped.")
        if not cls.AWS_ACCESS_KEY_ID or not cls.AWS_SECRET_ACCESS_KEY:
            logger.warning("AWS credentials are missing. Bedrock LLM calls will fail.")

