"""
classifier.py - 이메일 중요도 분류 파이프라인

[4단계 분류 프로세스]
  Step 0-1: 규칙 기반 필터 (_apply_rules)
    - 블랙리스트 도메인 → 즉시 SILENT
    - 차단 키워드 → 즉시 SILENT ('광고'는 '(광고)' 표시가 있을 때만)
    - 반송 메일(보낸 메일이 전달되지 않음) / 화이트리스트 도메인 / 무조건 알림 키워드 / 인증번호 → 즉시 NOTIFY (AI 요약은 별도 호출)
    - 발신 전용(no-reply) 주소 → 견적서·계산서 같은 업무 종류는 NOTIFY, 애매하면 AI 판단, 나머지 SILENT
      (종류 목록: app/core/business_mail.py)
    - 앱 심사(애플) 메일 → 문제·할 일은 즉시 NOTIFY(새벽이면 아침에), 진행 소식은 bundle 표시(아침에 모아서 알림, AI 호출 없음)

  Step 2: AI 분석 (LLMService.analyze_email)
    - 메일 제목/발신자/스니펫을 Claude에게 전달 (본문은 전달하지 않음)
    - 직원별 차단 목록(muted_patterns)도 참고로 전달하되, 같은 발신자의 차단은 뺀 것만 받는다
      (이유: learning_store.muted_patterns_for_ai). 차단은 main.process_single_event에서 사람별로 적용
    - JSON 응답: {score, category, reason, summary}

  Step 3: 임계값 적용 (_apply_thresholds)
    - AI 점수가 score_threshold_notify 이상이면 NOTIFY, 미만이면 SILENT

  Step 4: 본문 기반 요약 (LLMService.summarize_email) — AI 비용 절감 핵심
    - 알림 대상(NOTIFY)으로 최종 확정된 메일만 본문을 포함해 요약을 생성
    - SILENT로 확정된 메일(다수)은 본문을 전혀 읽지 않아 LLM 비용을 절감
    - Step 0-1에서 화이트리스트로 즉시 NOTIFY 확정된 경우도 동일하게 적용

[설정 소스]
  Firestore system_settings (동적) + config/spam_filter.json (정적 기본값)
"""
from typing import Any, Dict, Optional
from app.models import GmailEvent, AnalysisResult, ImportanceCategory, AnalysisSource
from app.config import Config
from app.core import business_mail
from app.services.llm_service import LLMService
from app.utils.logger import get_logger
from app.utils.text_utils import split_todo

from app.services.settings_store import SettingsStore

logger = get_logger("classifier")

class Classifier:
    def __init__(self):
        self.llm_service = LLMService()
        self.settings_store = SettingsStore()

    def _get_filter_config(self):
        """환경변수/JSON 기반 기본값과 Firestore 설정을 결합하여 반환"""
        # 1. Firestore에서 최신 설정 가져오기
        dynamic_settings = self.settings_store.get_all_settings()
        
        # 2. 기본값 (Config 및 JSON 파일) 로드
        spam_config = Config.load_spam_filter()
        
        return {
            "blacklist_domains": dynamic_settings.get("blacklist_domains", spam_config.get("blacklist_domains", [])),
            "whitelist_domains": dynamic_settings.get("whitelist_domains", spam_config.get("whitelist_domains", [])),
            "spam_keywords": dynamic_settings.get("spam_keywords", spam_config.get("spam_keywords", [])),
            "urgent_keywords": dynamic_settings.get("urgent_keywords", spam_config.get("urgent_keywords", [])),
            "noreply_patterns": dynamic_settings.get("noreply_patterns", spam_config.get("noreply_patterns", [])),
            "score_threshold_notify": self._threshold(dynamic_settings.get("score_threshold_notify", Config.SCORE_THRESHOLD_NOTIFY))
        }

    @staticmethod
    def _threshold(value) -> float:
        """잘못 저장된 기준값 때문에 AI 비용만 쓰고 실패하거나, 인증번호처럼 AI가 필요 없는 알림까지 멈추지 않게 한다."""
        try:
            return float(value)
        except (TypeError, ValueError):
            logger.error(f"Invalid score_threshold_notify {value!r}, using the default")
            return float(Config.SCORE_THRESHOLD_NOTIFY)

    def _validate_summary(self, summary: Optional[str]) -> Optional[str]:
        """요약 품질 검증: None, 빈 문자열, 공백만, 10자 미만 → None"""
        if summary is None:
            return None
        if not isinstance(summary, str):
            return None
        stripped = summary.strip()
        if not stripped or len(stripped) < 10:
            return None
        return summary

    def notify_with_summary(self, event: GmailEvent, reason: str) -> AnalysisResult:
        """AI 판단 없이 알림으로 정하고 요약만 만든다 (규칙으로 알림이 정해진 메일용)."""
        summary, todo, usage = self._summarize(event)
        return AnalysisResult(
            score=1.0, category=ImportanceCategory.NOTIFY, reason=reason,
            summary=summary, todo=todo, source=AnalysisSource.RULE, llm_usage=usage,
        )

    def _summarize(self, event: GmailEvent) -> tuple:
        """Returns: (요약, 할 일 한 줄, usage). 요약이나 할 일이 없으면 각각 None."""
        text, usage = self.llm_service.summarize_email(event)
        try:
            summary, todo = split_todo(text, self.llm_service.summary_source(event))
        except Exception as e:  # 비용은 이미 나갔다 — 여기서 멈추면 집계도 저장도 안 되고 5분마다 다시 부른다
            logger.error(f"[{event.message_id}] Could not read the summary: {e}")
            summary, todo = None, None
        return self._validate_summary(summary), todo, usage

    def classify(self, event: GmailEvent, muted_patterns: Optional[Dict[str, Any]] = None) -> AnalysisResult:
        """
        Execute the 3-step classification pipeline with dynamic settings.
        """
        config = self._get_filter_config()

        # Step 0 & 1: Rule-based Filter
        rule_result = self._apply_rules(event, config)
        if rule_result:
            if rule_result.category == ImportanceCategory.NOTIFY and not rule_result.bundle:
                # 규칙으로 알림 대상(화이트리스트 등)인 경우 요약만 경량 호출 (전체 분류 불필요)
                logger.info(f"[{event.message_id}] RULE is NOTIFY, calling summarize_email for summary...")
                rule_result = self.notify_with_summary(event, rule_result.reason)

            logger.info(f"[{event.message_id}] Classified by RULE: {rule_result.category}")
            return rule_result

        # Step 2: LLM Analysis
        logger.info(f"[{event.message_id}] calling LLM for analysis...")
        # 규칙을 지나온 발신 전용 메일은 '업무일 수도 있는 종류'뿐이므로 AI에게 그 사정을 알려 준다
        hint = business_mail.classify_noreply(event.subject) if self._is_noreply(event.sender, config) else None
        llm_result = self.llm_service.analyze_email(event, muted_patterns, noreply_kind=hint[1] if hint else None)

        # AI 고장으로 만든 임시 결과는 점수 규칙을 적용하지 않는다.
        # (적용하면 '안전하게 알림' 0.5가 임계값 0.7 미만이라 무시로 뒤집혀 영구 확정됨 — 2026-11-29 점검 ②)
        # 판단은 호출자(process_single_event)가 다음 배치 재시도 / 반복 실패 시 안전 알림으로 처리한다.
        if llm_result.ai_failed:
            logger.warning(f"[{event.message_id}] AI judgment failed: {llm_result.reason}")
            return llm_result

        # 요약 품질 검증
        llm_result.summary = self._validate_summary(llm_result.summary)

        # Step 3: Thresholding (Refine LLM result based on thresholds)
        final_result = self._apply_thresholds(llm_result, config)

        # Step 4: 알림 대상(NOTIFY)으로 확정된 메일만 본문 기반 요약 생성.
        # SILENT(무시할) 메일은 본문을 읽지 않아 비용을 절감한다.
        if final_result.category == ImportanceCategory.NOTIFY:
            logger.info(f"[{event.message_id}] NOTIFY → calling summarize_email (with body)...")
            summary, final_result.todo, usage = self._summarize(event)
            if summary:
                final_result.summary = summary
            final_result.llm_usage = self.llm_service._merge_usage(final_result.llm_usage, usage)

        logger.info(f"[{event.message_id}] Classified by LLM: {final_result.category} (Score: {final_result.score})")

        return final_result

    @staticmethod
    def _is_noreply(sender: Optional[str], config: Dict[str, Any]) -> bool:
        s = (sender or "").lower()
        return any(s.startswith(p) or f"<{p}" in s for p in config.get("noreply_patterns", []))

    def _apply_rules(self, event: GmailEvent, config: Dict[str, Any]) -> Optional[AnalysisResult]:
        subject = event.subject or ""
        sender = (event.sender or "").lower()

        # 1. Blacklist / Spam Keywords -> SILENT
        if any(d in sender for d in config["blacklist_domains"]):
            matched_domain = next(d for d in config["blacklist_domains"] if d in sender)
            return AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason=f"차단된 발신처 (블랙리스트: {matched_domain})", source=AnalysisSource.RULE)
        
        matched_keyword = next((k for k in config["spam_keywords"] if business_mail.keyword_in_subject(k, subject)), None)
        if matched_keyword:
            return AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason=f"광고/스팸 키워드 포함 ({matched_keyword})", source=AnalysisSource.RULE)
            
        # 반송 메일 → NOTIFY. 내가 보낸 메일이 상대에게 가지 않았다는 소식이라 놓치면 안 된다
        if event.bounced and not business_mail.is_ad_labeled(subject):
            return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason="반송 메일 (보낸 메일이 전달되지 않음)", source=AnalysisSource.RULE)

        # 2. Whitelist -> NOTIFY (공식 파트너사 등은 유지, no-reply보다 우선)
        if any(d in sender for d in config["whitelist_domains"]):
            return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason=f"공식 발신처 (화이트리스트: {sender})", source=AnalysisSource.RULE)

        # 3. 무조건 알림 키워드 (관리자 화면 [키워드] 탭) — '(광고)' 표시 메일은 제외
        if not business_mail.is_ad_labeled(subject):
            urgent = next((k for k in config.get("urgent_keywords", []) if business_mail.keyword_in_subject(k, subject)), None)
            if urgent:
                return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason=f"무조건 알림 키워드 포함 ({urgent})", source=AnalysisSource.RULE)

        # 4. 인증번호 → 발신자와 상관없이 NOTIFY
        if business_mail.is_verification_code(subject):
            return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason="인증번호 메일", source=AnalysisSource.RULE)

        # 5. 앱 심사 메일 → 문제·할 일은 바로, 진행 소식은 아침에 모아서 (모으는 메일은 요약도 만들지 않는다)
        app_review = business_mail.classify_app_review(sender, subject)
        if app_review:
            bundle = app_review[0] == business_mail.BUNDLE
            reason = f"앱 심사 진행 소식 ({app_review[1]}) — 아침에 모아서 알림" if bundle else f"앱 심사 메일 ({app_review[1]})"
            return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason=reason, source=AnalysisSource.RULE, bundle=bundle)

        # 6. 발신 전용(no-reply) 주소 → 업무 종류만 살리고 나머지는 SILENT
        if self._is_noreply(sender, config):
            kind = business_mail.classify_noreply(subject)
            if kind is None:
                return AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason="no-reply sender", source=AnalysisSource.RULE)
            action, label = kind
            if action == business_mail.NOTIFY:
                return AnalysisResult(score=1.0, category=ImportanceCategory.NOTIFY, reason=f"발신 전용 주소로 온 업무 메일 ({label})", source=AnalysisSource.RULE)

        # 그 외 모든 메일은 LLM(AI)이 문맥을 분석하여 결정한다.
        return None

    def _apply_thresholds(self, result: AnalysisResult, config: Dict[str, Any]) -> AnalysisResult:
        """
        Adjust category based on dynamic thresholds.
        """
        threshold = config["score_threshold_notify"]
        if result.score >= threshold:
            result.category = ImportanceCategory.NOTIFY
        else:
            result.category = ImportanceCategory.SILENT
            # AI 점수가 낮은데 사유가 없는 경우 기본 사유 채워넣기
            if not result.reason or result.reason == "사유 미기재":
                result.reason = f"AI 분석 결과 점수({result.score})가 임계치({threshold})보다 낮아 무시되었습니다."
            
        return result

