"""
main.py - Flask 애플리케이션 엔트리포인트

[API 엔드포인트]
  POST /run-batch           - 배치 실행 (Cloud Scheduler가 5분마다 호출)
  POST /trigger-notification - 관리자 수동 알림 전송 + 학습
  POST /block-notification   - 관리자 수동 차단 + 학습
  POST /slack/interactive    - Slack 버튼 클릭 처리 (알림 끄기/다시 받기/읽음 처리)

[배치 처리 흐름] (/run-batch)
  1. 시스템 상태 체크 (일시중지/한도초과 시 스킵)
  2. 등록된 모든 사용자의 Gmail 미읽은 메일 조회
  3. 각 메일을 병렬로 처리 (process_single_event)
     a. 라우팅 대상자 조회
     b. 중복 체크 (이미 처리된 메일이면 LLM 스킵)
     c. AI 분류 (Classifier) → 규칙 기반 차단 체크
     d. Slack 알림 전송 (새벽 알림과 앱 심사 진행 소식은 쌓아 두었다가 아침에 한 통 — bundle_service)
     e. Firestore에 스냅샷 저장 + 일일 사용량 업데이트
  4. 보낼 차례가 된 묶음 전송
  5. 멈춤·읽기 실패·비용 이상을 운영자에게 알림 (ops_monitor)
"""
import os
import sys
import json
import argparse
import hmac
import hashlib
import threading
import time
import requests
from datetime import datetime, timedelta
from types import SimpleNamespace
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv

from app.config import Config
from app.utils.logger import setup_logging, get_logger
from app.utils.state_store import create_state_store
from app.services.gmail_service import GmailService
from app.services.slack_service import SlackService, build_silence_confirm, escape_mrkdwn, mail_kind_name
from app.services.attachment_service import AttachmentService
from app.services.bundle_service import BundleService
from app.services.ops_monitor import BatchStoppedError, OpsMonitor, mailbox_problem
from app.models import ProcessedResult, ImportanceCategory, GmailEvent, AnalysisResult, AnalysisSource, NotificationTarget
from app.core.business_mail import is_bundled, is_verification_code
from app.core.classifier import Classifier
from app.core.router import Router

# ── 초기화 ──────────────────────────────────────────
load_dotenv()
setup_logging()
logger = get_logger("main")

app = Flask(__name__)

# Slack 인터랙션 및 관리자 API에 CORS 허용
CORS(app, resources={
    r"/slack/*": {"origins": "*"},
})

# ── 서비스 인스턴스 ──────────────────────────────────
state_store = create_state_store()   # 중복 알림 방지 (File 또는 Firestore)
gmail_service = None                 # Gmail API 클라이언트 (lazy init)
classifier = Classifier()           # 이메일 중요도 분류기 (규칙 + AI)
router = Router()                   # 이메일 → Slack 대상 라우팅
slack_service = SlackService()       # Slack Bot 메시지 전송
bundle_service = BundleService(state_store, slack_service)  # 새벽 알림·앱 심사 진행 소식 아침에 모아 보내기
ops_monitor = OpsMonitor(state_store, slack_service)  # 멈춤·메일함 읽기 실패를 운영자에게 알림
# [첨부 받기] → 카드 댓글로 파일 전송
attachment_service = AttachmentService(slack_service, lambda: get_gmail_service(), lambda *a: _may_get_files(*a))

from app.utils.ai_retry import AiFailureTracker
ai_failure_tracker = AiFailureTracker(max_failures=Config.AI_FAILURE_MAX_RETRIES)  # AI 판단 실패 재시도 횟수

# --dry-run 옵션: 실제 Slack 전송 없이 테스트
parser = argparse.ArgumentParser()
parser.add_argument("--dry-run", action="store_true", help="Run without sending Slack notifications")
args, unknown = parser.parse_known_args()
DRY_RUN = args.dry_run

if DRY_RUN:
    logger.info("⚠️ RUNNING IN DRY-RUN MODE. No notifications will be sent.")

def get_gmail_service():
    """Gmail API 클라이언트를 lazy 초기화하여 반환 (첫 호출 시에만 생성)"""
    global gmail_service
    if gmail_service is None:
        gmail_service = GmailService()
    return gmail_service

def _check_internal_auth():
    """내부 API 엔드포인트 인증 체크 (상세: app/utils/internal_auth.py).

    허용: X-Internal-Key 헤더(관리자 화면) / Bearer 키(기존 방식) /
          INTERNAL_INVOKER_EMAILS에 등록된 서비스 계정의 구글 ID 토큰(Cloud Scheduler).
    키와 계정 목록이 둘 다 비어 있으면 Cloud Run에서는 차단(INTERNAL_AUTH_ALLOW_OPEN=true일 때만 열림),
    로컬 개발에서는 열어 둔다.
    """
    from app.utils.internal_auth import check_internal_request
    ok, why = check_internal_request(
        request.headers,
        api_key=Config.INTERNAL_API_KEY,
        invoker_emails=Config.INTERNAL_INVOKER_EMAILS,
        audience=Config.INTERNAL_OIDC_AUDIENCE,
        expected_host=request.host,
        on_cloud_run=bool(os.environ.get("K_SERVICE")),
        allow_open=Config.INTERNAL_AUTH_ALLOW_OPEN,
    )
    if ok:
        if why == "not_configured_open":
            logger.warning(f"Internal auth NOT configured — {request.path} is open (local dev or INTERNAL_AUTH_ALLOW_OPEN=true)")
        return None
    logger.warning(f"Unauthorized internal API call to {request.path} from {request.remote_addr} ({why})")
    return jsonify({"status": "error", "message": "Unauthorized"}), 401

def _send_due_bundles():
    """새벽 알림·앱 심사 진행 소식: 보낼 시각이 지난 묶음 전송 (실패하면 대기열에 남아 다음 배치가 다시 보낸다)"""
    try:
        if not DRY_RUN:
            bundle_service.send_due()
    except Exception as e:
        logger.error(f"Daily bundle failed, will retry next batch: {e}")

@app.route('/run-batch', methods=['POST'])
def run_batch():
    auth_err = _check_internal_auth()
    if auth_err:
        return auth_err
    settings, status, user_emails, usage_unknown = None, {}, [], False
    try:
        logger.info("Starting batch processing...")

        # ✅ 시스템 상태 체크 (일시 중지 또는 한도 초과 시 즉시 리턴)
        from app.services.settings_store import SettingsStore, USAGE_UNKNOWN
        settings = SettingsStore()
        status = settings.get_system_status()
        if status.get("unknown"):  # 실제 한도·일시 중지 여부를 모르는 채로 진행하지 않는다
            raise BatchStoppedError("저장소에 연결하지 못했습니다")
        enabled, reason = settings.is_system_enabled(status)
        usage_unknown = reason == USAGE_UNKNOWN
        if usage_unknown:  # 한도 초과가 아니라 저장소 고장
            raise BatchStoppedError(reason)
        
        if not enabled:
            logger.warning(f"Batch skipped: {reason}")
            ops_monitor.on_skip(settings, status, reason)
            if status.get("enabled", True):  # 한도 초과여도 이미 알리기로 정한 묶음은 AI 비용 없이 보낼 수 있다
                _send_due_bundles()
            return jsonify({
                "status": "skipped",
                "reason": reason,
                "processed": 0,
                "sent": 0,
                "ignored": 0
            }), 200
        
        Config.validate()
        from app.services.routing_store import RoutingStore
        routing_store = RoutingStore()
        user_emails = routing_store.get_all_monitored_emails()
        
        if not user_emails:
            raise BatchStoppedError("확인할 메일함 목록을 불러오지 못했습니다")
        
        unreadable = {}
        events = get_gmail_service().fetch_unread_emails(user_emails, failures=unreadable)
        if len(unreadable) >= len(user_emails):
            raise BatchStoppedError("메일함을 하나도 읽지 못했습니다 (구글 연결 문제)")
        ops_monitor.check_mailboxes(
            settings, {email: mailbox_problem(e) for email, e in unreadable.items()},
            {email: [t.target_id for t in routing_store.get_targets_for_gmail(email)] for email in unreadable},
        )
        results = []
        
        from concurrent.futures import ThreadPoolExecutor, as_completed
        # LLM 호출 병렬화를 위해 스레드 사용 (10~15개 적절)
        max_workers = min(len(events), 15) if events else 1
        
        if events:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_event = {executor.submit(process_single_event, event): event for event in events}
                for future in as_completed(future_to_event):
                    event = future_to_event[future]
                    try:
                        result = future.result()
                        results.append(result)
                    except Exception as e:
                        logger.error(f"Error processing {event.message_id}: {e}")
        
        sent_count = sum(1 for r in results if r.notification_sent)
        ignored_count = sum(1 for r in results if r.analysis.category == ImportanceCategory.SILENT)
        
        # ✅ 배치 실행 정보 업데이트 + 멈췄다가 다시 시작했으면 운영자에게 알림
        # 안 읽은 메일은 하루 동안 다시 읽히므로, 전에 처리해 둔 것은 빼고 본다. 한두 통은 그 메일만의 문제일 수 있다
        undone = len(events) - len(results) + sum(r.held for r in results)
        if undone >= 3 and all(r.held or r.analysis.reused for r in results):
            ops_monitor.on_failure(settings, status, BatchStoppedError(f"새 메일 {undone}통을 하나도 처리하지 못했습니다"))
        elif settings.update_last_batch_info(len(results)):
            ops_monitor.on_success(settings, status)
        else:
            ops_monitor.on_failure(settings, status, BatchStoppedError("처리 기록을 저장하지 못하고 있습니다 (저장소 문제)"))

        _send_due_bundles()

        # ✅ 사용량 기반 알림 — daily_usage를 1회만 읽어 두 알림(한도 근접 + 급증)이 공용
        usage = {}
        try:
            usage = settings.get_daily_usage()
        except Exception as e:
            logger.error(f"get_daily_usage failed: {e}")

        # (1) 비용 한도 근접 알림 (한도 대비 임계값 초과 시 담당자에게 DM)
        try:
            if usage and not usage.get("cost_alert_sent", False):
                alert_cfg = settings.get_cost_alert_settings()  # TTL 캐시 경유
                limit_cost = status.get("daily_limit_cost_usd", 5.0)
                current_cost = usage.get("cost_usd", 0.0)
                if limit_cost > 0 and (current_cost / limit_cost) >= alert_cfg["threshold_percent"]:
                    sent = slack_service.send_cost_alert_dm(
                        recipient_id=alert_cfg["slack_channel"],
                        current_cost_usd=current_cost,
                        limit_cost_usd=limit_cost,
                        threshold_percent=alert_cfg["threshold_percent"],
                        date_str=usage.get("date", ""),
                    )
                    if sent:
                        settings.mark_cost_alert_sent_today()
        except Exception as e:
            logger.error(f"Cost alert check failed: {e}")

        # (2) 급증 감지 알림 — 고정 한도와 무관하게 최근 평균 대비 급증 시 즉시 통보 (재발 방지 핵심)
        try:
            if usage and not usage.get("spike_alert_sent", False):
                is_spike, spike_detail = settings.check_usage_spike(today_usage=usage)
                if is_spike:
                    logger.warning(f"[SPIKE] Usage spike detected: {spike_detail}")
                    alert_cfg = settings.get_cost_alert_settings()
                    sent = slack_service.send_usage_spike_alert_dm(
                        recipient_id=alert_cfg["slack_channel"],
                        detail=spike_detail,
                    )
                    if sent:
                        settings.mark_spike_alert_sent_today()
        except Exception as e:
            logger.error(f"Usage spike check failed: {e}")

        return jsonify({
            "status": "success",
            "processed": len(results),
            "sent": sent_count,
            "ignored": ignored_count
        }), 200
    except Exception as e:
        logger.error(f"Batch failed: {e}", exc_info=True)
        ops_monitor.on_failure(settings, status, e)
        # 켜져 있는데 메일함이나 사용량만 못 읽는 날에도 이미 쌓인 묶음은 보낸다 (AI 비용 없음). 저장이 막혀 있으면 오래 걸리므로 운영자 안내가 먼저다
        if user_emails or usage_unknown:
            _send_due_bundles()
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/trigger-notification', methods=['POST'])
def trigger_notification():
    """알림 수동 전송 및 '앞으로 알림 받기' 학습"""
    auth_err = _check_internal_auth()
    if auth_err:
        return auth_err
    try:
        data = request.json
        email_id = data.get('email_id')
        target_ids = data.get('target_ids', [])
        learn = data.get('learn', True)

        from app.services.learning_store import get_email_event, save_user_notify_preferences
        event_dict = get_email_event(email_id)
        if not event_dict: return jsonify({"status": "error", "message": "Event not found"}), 404

        # Reconstruct Event
        event = GmailEvent(
            timestamp=event_dict.get('timestamp'),
            message_id=event_dict.get('email_id') or email_id,
            subject=event_dict.get('subject'),
            sender=event_dict.get('from_email'),
            recipients=[event_dict.get('to_email')],
            owner=event_dict.get('to_email'),
            attachments=event_dict.get('attachments') or [],
            event_type='MANUAL_TRIGGER'
        )
        # Firestore에 저장된 summary와 reason을 가져와서 사용
        saved_summary = event_dict.get('summary')
        saved_reason = event_dict.get('reason', '관리자 수동 전송')
        analysis = AnalysisResult(
            score=1.0, 
            category=ImportanceCategory.NOTIFY, 
            reason=saved_reason, 
            summary=saved_summary,
            todo=event_dict.get('todo'),
            source=AnalysisSource.RULE
        )

        # Real-time target lookup if missing
        if not target_ids:
            targets = router.get_targets(event)
            target_ids = [t.target_id for t in targets]
        
        if not target_ids: return jsonify({"status": "error", "message": "No targets available"}), 400
        targets = [NotificationTarget(target_id=tid, target_type="user" if tid.startswith('U') else "channel") for tid in target_ids]

        # 1. 학습: 이 발신자의 같은 종류 메일은 앞으로도 알림 (같은 유형의 기존 차단은 이 저장이 덮어써서 풀림)
        # 보내기 전에 저장한다 — 보낸 뒤 저장이 실패하면 다시 눌러야 하는데, 그러면 같은 알림이 또 간다.
        if learn:
            users = [tid for tid in target_ids if tid.startswith('U')]
            if users and not save_user_notify_preferences(users, event.sender, event.subject):
                return jsonify({"status": "error", "message": "'앞으로도 알리기'를 저장하지 못해 아직 보내지 않았습니다. 잠시 뒤 다시 눌러 주세요."}), 500

        # 2. 전송. 이미 받은 사람은 뺀다 (오래된 화면에서 다시 눌러도 같은 알림이 두 번 가지 않게).
        #    배치가 원래 메일 번호(event.message_id)로 확인하므로 같은 번호로 기록한다.
        #    (관리자 화면은 문서 이름 mid_…를 넘길 수 있음 — 2026-11-29 교차 검토 반영)
        delivered, already = deliver_once(targets, event, analysis)
        failed = len(targets) - len(delivered) - already
        if delivered or already:
            # 3. DB 업데이트 (reason 포함). 이미 보낸 뒤라 여기서 실패해도 '전송 실패'로 알리지 않는다.
            try:
                from google.cloud import firestore
                from app.services.learning_store import _get_firestore_client, COLLECTION_EMAIL_EVENTS, email_event_doc_id
                db = _get_firestore_client()
                if db:
                    db.collection(COLLECTION_EMAIL_EVENTS).document(email_event_doc_id(email_id)).update({
                        "final_category": "notify",
                        "reason": "관리자가 수동으로 알림 전송 및 학습 처리함",
                        "manually_triggered": True,
                        "manual_targets": firestore.ArrayUnion(target_ids),  # [첨부 받기]를 누를 수 있는 사람 확인용
                        "sent_at_once": True,
                        "triggered_at": datetime.utcnow()
                    })
            except Exception as e:
                logger.error(f"Event update failed after manual notification ({email_id}): {e}")

            return jsonify({"status": "success", "sent": len(delivered), "already": already, "failed": failed}), 200
        return jsonify({"status": "error", "message": "Slack send failed"}), 500
    except Exception as e:
        logger.error(f"Manual trigger failed: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/block-notification', methods=['POST'])
def block_notification():
    """알림 수동 차단 및 '앞으로 무시' 학습"""
    auth_err = _check_internal_auth()
    if auth_err:
        return auth_err
    try:
        data = request.json
        email_id = data.get('email_id')
        
        from app.services.learning_store import get_email_event, save_user_silent_preference, extract_email_type_pattern
        event_dict = get_email_event(email_id)
        if not event_dict: return jsonify({"status": "error", "message": "Event not found"}), 404

        sender = event_dict.get('from_email')
        subject = event_dict.get('subject')  # 제목도 가져오기
        target_ids = event_dict.get('slack_targets', [])
        # 같은 메일이 다른 메일함에도 와서 아침 묶음을 기다리는 직원까지
        target_ids = list(dict.fromkeys([*target_ids, *bundle_service.waiting(event_dict.get('email_id') or email_id)]))

        # 1. 학습: 발신자 + 유형 패턴을 차단 리스트에 추가
        if sender and target_ids:
            saved = [save_user_silent_preference(user_id=tid, sender=sender, subject=subject, keep_notify=False)
                     for tid in target_ids if tid.startswith('U')]
            if not all(saved):
                return jsonify({"status": "error", "message": "차단을 저장하지 못했습니다. 잠시 뒤 다시 눌러 주세요."}), 500
        
        # 2. DB 업데이트 (reason 포함)
        from app.services.learning_store import _get_firestore_client, COLLECTION_EMAIL_EVENTS, email_event_doc_id
        db = _get_firestore_client()
        if db:
            type_pattern = extract_email_type_pattern(subject)
            db.collection(COLLECTION_EMAIL_EVENTS).document(email_event_doc_id(email_id)).update({
                "final_category": "silent",
                "reason": f"관리자가 수동으로 차단 처리함 (발신자: {sender}, 유형: {type_pattern})",
                "manually_blocked": True,
                "blocked_at": datetime.utcnow()
            })
        
        return jsonify({"status": "success"}), 200
    except Exception as e:
        logger.error(f"Manual block failed: {e}", exc_info=True)
        return jsonify({"status": "error", "message": str(e)}), 500

def _record_llm_usage(llm_usage) -> None:
    """LLM 호출 1건의 토큰·비용을 일일/월 사용량에 더한다(한도·급증 감지의 기준).
    판단 실패로 저장하지 않는 경우에도 실제 과금은 일어났으므로 반드시 집계한다."""
    if not llm_usage:
        return
    input_tokens = llm_usage.get("input_tokens") or 0
    output_tokens = llm_usage.get("output_tokens") or 0
    if not (input_tokens or output_tokens):
        return
    from app.services.settings_store import SettingsStore
    from app.utils.cost import compute_llm_cost_usd
    SettingsStore().increment_daily_usage(
        calls=1,
        cost_usd=compute_llm_cost_usd(
            input_tokens, output_tokens,
            llm_usage.get("cache_write_tokens"), llm_usage.get("cache_read_tokens"),
        ),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )

def deliver_once(targets, event, analysis):
    """사람마다 '보내는 중' 표시 → 전송 → '보냄' 기록 순서로 보내 같은 알림이 두 번 가지 않게 한다.

    Returns: (받은 대상 목록, 이미 받았거나 다른 쪽이 보내는 중인 사람 수)
    못 보낸 사람은 표시를 지우므로 다음 배치에서 그 사람에게만 다시 보낸다.
    """
    delivered, already = [], 0
    for target in targets:
        claimed = state_store.claim(event.message_id, target.target_id)
        if not claimed:
            already += claimed is False
            continue
        ok = False
        try:
            ok = bool(slack_service.deliver([target], event, analysis))
        finally:
            if ok:
                state_store.mark_processed(event.message_id, target.target_id, sender=event.sender, subject=event.subject)
                delivered.append(target)
            else:
                state_store.release(event.message_id, target.target_id)
    return delivered, already

def process_single_event(event) -> ProcessedResult:
    """
    개별 이메일 처리 파이프라인 (병렬 실행됨)
    
    [처리 순서]
    1. 라우팅 대상자 조회 (Router)
    2. 중복 체크: 이미 처리된 메일이면 캐시된 결과 재사용 (LLM 비용 절감)
    3. AI 분류 (Classifier): 규칙 기반 필터 → LLM 분석 → 임계값 적용
    4. 사람별 지정 적용: 직원이 Slack에서 차단한 유형은 그 사람만 제외(모두가 차단했으면 AI 판단 생략),
       관리자가 '앞으로도 받기'로 지정한 유형은 AI 판단 없이 알림
    5. Firestore에 이메일 스냅샷 저장 + 일일 사용량 업데이트
    6. 새벽에 온 알림(급한 종류 제외)과 앱 심사 진행 소식은 아침에 모아 보낼 대기열에 저장
    7. 중복 알림 방지 후 Slack 전송
    """
    targets = router.get_targets(event)
    if not targets:
        return ProcessedResult(event=event, analysis=AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason="알림 대상자 없음", source=AnalysisSource.RULE), targets=[], notification_sent=False)

    # ✅ 중복 체크: LLM 호출 전에 이미 처리된 메일인지 확인 (비용 절감)
    from app.services.learning_store import get_user_preferences, get_user_decision, muted_patterns_for_ai, get_email_event, made_before
    try:
        existing_event = get_email_event(event.message_id)
        prefs_by_user = {t.target_id: get_user_preferences(t.target_id) for t in targets if t.target_type == "user"}
    except Exception as e:
        # Firestore 오류 시 LLM 호출 스킵 (비용 폭증 방지). 저장하지 않으므로 다음 배치에서 다시 처리된다.
        logger.error(f"[{event.message_id[:30]}] Firestore unavailable, skipping LLM: {e}")
        return ProcessedResult(event=event, analysis=AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason=f"Firestore 오류로 처리 보류", source=AnalysisSource.RULE), targets=targets, notification_sent=False, held=True)

    # 사람별 지정: "silent"(직원이 차단) / "notify"(관리자가 앞으로도 받기로 지정) / None
    decisions = {uid: get_user_decision(uid, event.sender, event.subject, prefs) for uid, prefs in prefs_by_user.items()}
    wanted = "notify" in decisions.values()

    def decisions_at(saved_at):
        """그 기록이 저장되기 전에 이미 있던 지정만으로 본 판단."""
        return {uid: get_user_decision(uid, event.sender, event.subject, [p for p in prefs if made_before(p, saved_at)])
                for uid, prefs in prefs_by_user.items()}

    all_muted = all(decisions.get(t.target_id) == "silent" for t in targets)

    # '무시'로 저장된 기록이라도 다음 두 경우는 다시 판단한다. 같은 메일이 여러 메일함에 오면 먼저 처리된
    # 메일함의 결과가 저장되므로, 그대로 쓰면 다른 메일함 직원의 지정이 순서에 따라 무시된다.
    # 기록보다 나중에 생긴 지정은 보지 않는다 — [알림 전송]은 '앞으로'의 지정이라, 이미 지나간 같은 종류의
    # 메일 수십 통이 다음 배치에서 한꺼번에 가면 안 된다.
    if existing_event and existing_event.get("final_category") == "silent" and not existing_event.get("manually_blocked"):
        then = decisions_at(existing_event.get("created_at"))
        wanted_then = any(d == "notify" == then[uid] for uid, d in decisions.items())
        not_muted_then = any(decisions.get(t.target_id) != "silent" and decisions.get(t.target_id) == then.get(t.target_id) for t in targets)
        if wanted_then or (existing_event.get("muted_only") and not_muted_then):
            existing_event = None
            wanted = wanted_then  # 다른 이유로 다시 판단하더라도, 나중에 생긴 '받기'가 섞여 지나간 메일이 쏟아지지 않게

    if existing_event:
        # 이미 처리된 메일 → 기존 분석 결과 재사용, LLM 호출 스킵
        logger.info(f"[{event.message_id[:30]}] Already processed, reusing cached result (LLM skipped)")
        try:
            cached_category = ImportanceCategory(existing_event.get('final_category', 'silent'))
        except ValueError:
            cached_category = ImportanceCategory.SILENT
        
        analysis = AnalysisResult(
            score=existing_event.get('llm_score_raw', 0.0) or 0.0,
            category=cached_category,
            reason=existing_event.get('reason', '이전 분석 결과 재사용'),
            summary=existing_event.get('summary'),
            todo=existing_event.get('todo'),
            source=AnalysisSource.RULE,  # 캐시된 결과임을 표시
            bundle=bool(existing_event.get('bundled')),
            reused=True,
        )
        llm_usage = None
    else:
        # 신규 메일 → LLM 호출
        # 배치 중 실시간 한도 체크 (병렬 스레드에서 한도 돌파 방지)
        from app.services.settings_store import SettingsStore, USAGE_UNKNOWN
        mid_batch_settings = SettingsStore()
        enabled, reason = mid_batch_settings.is_system_enabled()
        if not enabled:
            logger.info(f"[BATCH] Daily limit reached mid-batch, skipping {event.subject[:50] if event.subject else ''}")
            return ProcessedResult(event=event, analysis=AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason=f"한도 초과 스킵: {reason}", source=AnalysisSource.RULE), targets=targets, notification_sent=False, held=reason == USAGE_UNKNOWN)

        if all_muted:
            # 받는 사람이 모두 직접 끈 유형 → 판단·요약 비용을 쓰지 않는다
            analysis = AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason="받는 직원 모두가 직접 차단한 유형", source=AnalysisSource.RULE)
        elif wanted:
            analysis = classifier.notify_with_summary(event, "관리자가 앞으로도 알림을 받기로 지정한 유형")
            analysis.bundle = is_bundled(event.sender, event.subject)  # 지정하지 않은 동료에게는 모아서
        else:
            analysis = classifier.classify(event, muted_patterns_for_ai(prefs_by_user, event.sender))
        # LLM 사용량 정보 (결과 객체에 담겨 옴 — 병렬 처리 시 스레드 안전)
        llm_usage = analysis.llm_usage
        try:
            _record_llm_usage(llm_usage)  # 돈은 이미 나갔으므로, 뒤에서 무엇이 실패하든 바로 센다
        except Exception as e:
            logger.error(f"Usage record failed for {event.message_id[:30]}: {e}")

        # ② AI 고장: 저장하지 않고 다음 배치에서 다시 판단. 연속 실패가 한도에 닿으면 안전을 위해 알림.
        if analysis.ai_failed:
            from app.services.learning_store import increment_ai_failure_count
            persisted = increment_ai_failure_count(event.message_id)  # 재시작·다중 인스턴스 대비
            if ai_failure_tracker.record_failure(event.message_id, persisted_count=persisted):
                logger.warning(f"[{event.message_id[:30]}] AI failed {Config.AI_FAILURE_MAX_RETRIES}x — notifying for safety")
                analysis.category = ImportanceCategory.NOTIFY
                analysis.reason = f"AI 판단 {Config.AI_FAILURE_MAX_RETRIES}회 실패 - 안전을 위해 알림 전송"
            else:
                logger.warning(f"[{event.message_id[:30]}] AI failed — will retry next batch ({analysis.reason})")
                return ProcessedResult(event=event, analysis=AnalysisResult(score=0.0, category=ImportanceCategory.SILENT, reason="AI 판단 실패 - 다음 확인 때 다시 판단", source=AnalysisSource.LLM), targets=targets, notification_sent=False)
        else:
            ai_failure_tracker.clear(event.message_id)

    # 메일의 중요도(analysis)는 모두에게 같고, 차단은 차단한 본인에게만 적용한다
    final_targets = []
    for target in targets:
        if decisions.get(target.target_id) == "silent":
            logger.info(f"[{event.message_id[:30]}] Target {target.target_id} silenced by own preference")
            continue
        if analysis.category == ImportanceCategory.NOTIFY:
            final_targets.append(target)

    # 자정~아침에 온 알림은 급한 종류만 빼고 아침 한 통에 넣는다 (관리자 화면에는 '모아서'로 표시)
    can_wait = bundle_service.available() and not DRY_RUN
    overnight = can_wait and analysis.category == ImportanceCategory.NOTIFY and bundle_service.waits_for_morning(event)
    if overnight and not existing_event:
        analysis.bundle = True

    # 새로 판단한 결과는 다른 일을 하기 전에 바로 저장한다. 그 사이에 저장소를 읽다가 실패하면
    # 판단이 남지 않아 5분마다 같은 메일에 AI 비용이 다시 든다
    if not existing_event:
        try:
            from app.services.learning_store import save_email_event_snapshot
            # 토큰 사용량 추출
            input_tokens = llm_usage.get("input_tokens") if llm_usage else None
            output_tokens = llm_usage.get("output_tokens") if llm_usage else None
            cache_read_tokens = llm_usage.get("cache_read_tokens") if llm_usage else None
            cache_write_tokens = llm_usage.get("cache_write_tokens") if llm_usage else None
            
            result = save_email_event_snapshot(
                email_id=event.message_id, subject=event.subject,
                from_email=event.sender, from_domain=event.sender.split('@')[-1] if '@' in event.sender else "",
                to_email=event.owner, timestamp=event.timestamp,
                rule_decision=analysis.source.value, llm_score_raw=analysis.score,
                llm_category_raw=analysis.category.value, llm_score_adjusted=analysis.score,
                prior_used="none", prior_value=None, alpha_used=None,
                final_category=analysis.category.value,
                slack_targets=[t.target_id for t in final_targets] if final_targets else [t.target_id for t in targets],
                reason=analysis.reason,
                summary=analysis.summary,  # AI 핵심 요약 추가
                thread_id=None, canonical_message_id=event.message_id,
                # 토큰 사용량 (비용 추적용)
                llm_input_tokens=input_tokens,
                llm_output_tokens=output_tokens,
                llm_cache_read_tokens=cache_read_tokens,
                llm_cache_write_tokens=cache_write_tokens,
                muted_only=all_muted,
                bundled=analysis.bundle,
                sent_at_once=analysis.bundle and not overnight and all(decisions.get(t.target_id) == "notify" for t in targets),
                todo=analysis.todo, attachments=event.attachments,
            )
            logger.info(f"[{event.message_id[:30]}] Snapshot save result: {result}, tokens: in={input_tokens}, out={output_tokens}")
        except Exception as e:
            logger.warning(f"Snapshot error for {event.message_id[:30]}: {e}")

    if not final_targets: return ProcessedResult(event=event, analysis=analysis, targets=[], notification_sent=False)
    
    # 새벽 알림과 앱 심사 진행 소식은 쌓아 두었다가 아침에 한 통으로 보낸다. 진행 소식을 '앞으로도 받기'로 지정받은
    # 사람에게는 낮이면 바로 보낸다.
    if can_wait and (overnight or analysis.bundle):
        at_once = {} if overnight else decisions
        later = [t for t in final_targets if at_once.get(t.target_id) != "notify"]
        bundle_service.queue([t for t in later if not state_store.is_processed(event.message_id, t.target_id)], event, analysis.summary)
        final_targets = [t for t in final_targets if t not in later]
        if not final_targets: return ProcessedResult(event=event, analysis=analysis, targets=later, notification_sent=False)
    
    # 같은 제목은 10분에 한 번만 보내되, 인증번호는 다시 요청한 새 번호가 늦지 않도록 예외로 둔다.
    # 반송도 예외다 — 구글 반송은 제목이 늘 같아서, 여러 명에게 보낸 것이 함께 돌아오면 뒤의 것이 한참 늦어진다
    # (같은 메일이 두 번 가는 것은 is_processed가 메일 번호로 막는다)
    allow_repeat = is_verification_code(event.subject) or event.bounced
    new_targets = [
        t for t in final_targets
        if not state_store.is_processed(event.message_id, t.target_id)
        and (allow_repeat or not state_store.is_duplicate_by_content(event.sender, event.subject, t.target_id, window_minutes=10))
    ]
    
    if new_targets and existing_event and can_wait:
        # 이미 쌓인 메일은 낱장으로 꺼내지 않는다 — 자정 직전에 못 보내 새벽에 쌓인 것, 쌓인 뒤에 '받기'로 지정된 것
        # (꺼내면 같은 종류 여러 통이 다음 배치에서 한꺼번에 쏟아진다)
        waiting = bundle_service.waiting(event.message_id)
        new_targets = [t for t in new_targets if t.target_id not in waiting]

    if not new_targets: return ProcessedResult(event=event, analysis=analysis, targets=final_targets, notification_sent=False)
    
    if DRY_RUN:
        logger.info(f"[DRY-RUN] Would send notification to {[t.target_id for t in new_targets]} for {event.subject}")
        for t in new_targets:
            state_store.mark_processed(event.message_id, t.target_id, sender=event.sender, subject=event.subject)
        return ProcessedResult(event=event, analysis=analysis, targets=new_targets, notification_sent=True)

    delivered, _ = deliver_once(new_targets, event, analysis)
    if delivered:
        return ProcessedResult(event=event, analysis=analysis, targets=delivered, notification_sent=True)
    return ProcessedResult(event=event, analysis=analysis, targets=new_targets, notification_sent=False)

def _is_mute_status(block: dict) -> bool:
    """[알림 끄기]·[다시 알림 받기]를 누른 결과를 적어 둔 줄인지. '알림 차단'은 2026-12-28 이전에 누른 카드에 남아 있는 말."""
    return block.get('type') == 'context' and any(w in str(block.get('elements')) for w in ('*알림 꺼짐*', '*알림 다시 켜짐*', '*알림 차단'))


def _kind_label(sender, subject) -> str:
    """Slack `…` 칸에 넣을 메일 종류 이름 (메일 제목에서 온 글자가 링크로 바뀌거나 칸을 벗어나지 않게)."""
    return escape_mrkdwn(mail_kind_name(sender, subject)).replace("`", "'")

def _send_slack_response(response_url: str, data: dict):
    """response_url로 비동기 응답 전송"""
    try:
        resp = requests.post(
            response_url,
            json=data,
            headers={"Content-Type": "application/json"},
            timeout=10
        )
        logger.info(f"[SLACK] response_url POST result: {resp.status_code}")
    except Exception as e:
        logger.error(f"[SLACK] response_url POST failed: {e}")

def _may_get_files(user_id: str, channel: str, owner: str, message_id: str) -> bool:
    """첨부파일을 받아도 되는 사람인지 — 담당에서 빠진 뒤 예전 카드를 눌러 계속 꺼내 가지 못하게 한다."""
    receivers = {t.target_id for t in router.get_targets(SimpleNamespace(recipients=[], owner=owner))}
    if receivers & {user_id, channel}:
        return True
    if not receivers and Config.ROUTING_SOURCE == "firestore" and not router.routing_store.get_all_monitored_emails():
        raise RuntimeError("담당자 목록을 읽지 못함")  # '담당이 아님'이 아니라 '잠시 뒤 다시'로 안내된다
    from app.services.learning_store import get_email_event
    sent_by_admin = (get_email_event(message_id) or {}).get("manual_targets") or []  # 관리자가 [알림 전송]으로 직접 보내 준 사람
    return user_id in sent_by_admin or channel in sent_by_admin


def _call_ourselves(body: dict, host: str) -> int:
    """이 서비스의 /send-attachments를 부르고 응답 번호를 돌려준다."""
    base = Config.INTERNAL_OIDC_AUDIENCE.strip().rstrip("/") or f"https://{host}"  # 내부 키는 정해 둔 우리 주소로만 보낸다
    return requests.post(f"{base}/send-attachments", json=body,
                         headers={"X-Internal-Key": Config.INTERNAL_API_KEY}, timeout=(5, 510)).status_code


HOLD_TRIES, HOLD_WAIT = 3, 0.5  # 붙잡아 두는 요청을 몇 번, 몇 초 간격으로 보내 볼지


def _start_attachments(job: dict, host: str) -> None:
    """[첨부 받기]를 버튼을 받은 이 서버에서 바로 처리한다.

    Cloud Run은 요청을 처리하는 동안에만 CPU를 준다. 슬랙에는 3초 안에 답해야 하므로, 답한 뒤에도 CPU가 유지되게
    스스로에게 '붙잡아 두는 요청'을 보낸다. 그 요청이 새로 켜지는 다른 서버로 가면(2026-12-28 실측 23초) 다시 보내 보고,
    끝내 이 서버에 닿지 않으면 여기서는 그만두고 일을 통째로 넘긴다. 이미 슬랙에 올리는 중이면 넘기지 않고
    조금 더 붙잡아 본다. 다 합쳐 2.5초(HOLD_WAIT × 5)를 넘지 않는다.
    """
    task = attachment_service.start(job)
    if not task or not os.environ.get("K_SERVICE"):
        return

    def hold():
        try:
            _call_ourselves({"hold": task.id}, host)
        except Exception as e:
            logger.warning(f"[SLACK] hold request failed: {type(e).__name__}")

    def held(tries: int) -> bool:
        for _ in range(tries):
            threading.Thread(target=hold, daemon=True).start()
            if task.held.wait(HOLD_WAIT):
                return True
        return False

    if held(HOLD_TRIES):
        return
    notice = attachment_service.give_up(task)
    if notice is None:
        held(2)
        return
    worker = threading.Thread(target=_hand_over_attachments, args=(job, host, notice), daemon=True)
    worker.start()
    worker.join(HOLD_WAIT * 2)  # 넘기는 요청이 확실히 출발할 때까지


def _hand_over_attachments(job: dict, host: str, notice: str) -> None:
    """이 서버를 붙잡아 두지 못했을 때, 일을 통째로 다른 요청에 넘긴다."""
    try:
        why = _call_ourselves({**job, "notice": notice}, host)
        if why == 200:
            return
    except requests.exceptions.ReadTimeout:
        return  # 저쪽에서 아직 처리 중일 수 있다
    except Exception as e:
        why = type(e).__name__
    finally:
        attachment_service.handed_over(job)
    # 여기서 직접 보내지 않는다 — 이미 올라간 파일이 두 번 가거나, CPU가 끊겨 말없이 멈출 수 있다
    logger.error(f"[SLACK] /send-attachments failed: {why}")
    attachment_service.remove_notice(job["channel"], notice)
    attachment_service.say(job["channel"], job["thread_ts"], "첨부파일을 보내는 중 문제가 생겼습니다. 파일이 보이지 않으면 [첨부 받기]를 다시 눌러 주세요.")


@app.route('/send-attachments', methods=['POST'])
def send_attachments():
    """메일 첨부파일을 카드의 댓글로 올린다 (_call_ourselves만 부르는 내부 기능).

    {"hold": 번호}면 이 서버가 하고 있는 그 일이 끝날 때까지 기다리기만 한다.
    """
    auth_err = _check_internal_auth()
    if auth_err:
        return auth_err
    data = request.get_json(silent=True) or {}
    if data.get("hold"):
        return jsonify({"success": True, "data": {"here": attachment_service.hold(data["hold"])}}), 200
    job = {k: data.get(k) for k in ("message_id", "owner", "channel", "thread_ts", "user_id")}
    if not all(isinstance(v, str) and v for v in job.values()):
        return jsonify({"success": False, "error": "message_id, owner, channel, thread_ts, user_id가 필요합니다"}), 400
    # 실패 이유는 send가 카드 댓글로 알리므로 여기서는 처리했다는 뜻으로 200을 준다
    return jsonify({"success": True, "data": {"sent": attachment_service.send(job, str(data.get("notice") or ""))}}), 200


@app.route('/slack/interactive', methods=['POST', 'OPTIONS'])
def slack_interactive():
    """Slack interactive components (버튼 클릭 등) 처리 엔드포인트
    
    Cold Start 타임아웃 방지를 위해 response_url로 비동기 응답 전송
    """
    if request.method == 'OPTIONS':
        return '', 204

    # Slack 서명 검증 (미설정 시 요청 거부)
    slack_signing_secret = Config.SLACK_SIGNING_SECRET
    if not slack_signing_secret:
        logger.error("[SECURITY] SLACK_SIGNING_SECRET not set. Rejecting Slack request.")
        return '', 403

    timestamp = request.headers.get('X-Slack-Request-Timestamp', '')
    slack_signature = request.headers.get('X-Slack-Signature', '')
    if not timestamp or not slack_signature:
        return '', 403
    # 리플레이 공격 방지: 5분 이내 요청만 허용
    if abs(time.time() - float(timestamp)) > 300:
        return '', 403
    sig_basestring = f"v0:{timestamp}:{request.get_data(as_text=True)}"
    computed = 'v0=' + hmac.new(
        slack_signing_secret.encode(),
        sig_basestring.encode(),
        hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(computed, slack_signature):
        return '', 403

    try:
        payload_raw = request.form.get('payload')
        if not payload_raw: 
            return '', 400
        
        payload = json.loads(payload_raw)
        response_url = payload.get('response_url')
        logger.info(f"[SLACK] Received: type={payload.get('type')}, response_url exists={bool(response_url)}")
        
        if payload.get('type') == 'block_actions':
            action = payload['actions'][0]
            action_id = action.get('action_id')
            user_id = payload.get('user', {}).get('id')
            logger.info(f"[SLACK] Action: {action_id} by user {user_id}")
            
            if action_id == 'silent_forever':
                v = json.loads(action['value'])
                sender = v.get('sender', 'Unknown')
                subject = v.get('subject', '(제목 없음)')
                
                # 원래 메시지 블록 가져오기
                original_message = payload.get('message', {})
                original_blocks = original_message.get('blocks', [])
                
                # 백그라운드에서 모든 처리 수행
                def process_silent_forever(uid, snd, subj, resp_url, orig_blocks):
                    try:
                        # 1. 학습 저장 (subject 포함하여 유형 패턴 추출)
                        from app.services.learning_store import save_user_silent_preference, extract_email_type_pattern
                        save_result = save_user_silent_preference(user_id=uid, sender=snd, subject=subj)
                        type_pattern = extract_email_type_pattern(subj)

                        if not save_result:
                            logger.error(f"[SLACK] Failed to save silent preference for {uid}, {snd}, type: {type_pattern}")
                            # 저장 실패 시 사용자에게 에러 알림
                            error_data = {
                                "replace_original": False,
                                "text": f"⚠️ 알림을 끄지 못했습니다. 잠시 후 다시 시도해주세요. (발신자: {snd})"
                            }
                            _send_slack_response(resp_url, error_data)
                            return

                        logger.info(f"[SLACK] Saved silent preference for {uid}, {snd}, type: {type_pattern}")
                        
                        # 2. 원래 메시지 블록 유지하면서 버튼만 교체
                        new_blocks = []
                        for block in orig_blocks:
                            # 기존 context 블록 중 알림 상태 관련 메시지는 제거 (중복 방지)
                            if _is_mute_status(block):
                                continue
                            
                            # 기존 actions 블록을 찾아 내용물만 수정
                            if block.get('type') == 'actions':
                                new_elements = []
                                for element in block.get('elements', []):
                                    # '알림 끄기' 버튼만 '다시 알림 받기'로 교체
                                    if element.get('action_id') == 'silent_forever':
                                        new_elements.append({
                                            "type": "button",
                                            "text": {"type": "plain_text", "text": "다시 알림 받기"},
                                            "value": json.dumps({"sender": snd, "subject": subj}, ensure_ascii=False),  # 한글·일본어 제목 6배 부풀림 방지(2000자 한도)
                                            "action_id": "undo_silent"
                                        })
                                    else:
                                        # Gmail 열기, 읽음 처리 버튼은 그대로 유지
                                        new_elements.append(element)
                                block['elements'] = new_elements
                            
                            new_blocks.append(block)
                        
                        # 차단 완료 상태 메시지 추가 (actions 블록 바로 앞에 삽입)
                        final_blocks = []
                        for block in new_blocks:
                            if block.get('type') == 'actions':
                                final_blocks.append({
                                    "type": "context",
                                    "elements": [
                                        {
                                            "type": "mrkdwn",
                                            "text": f"🔕 *알림 꺼짐* — `{_kind_label(snd, subj)}` 종류의 메일 알림을 껐습니다. 나에게만 적용됩니다."
                                        }
                                    ]
                                })
                            final_blocks.append(block)
                        
                        response_data = {
                            "replace_original": True,
                            "blocks": final_blocks
                        }
                        _send_slack_response(resp_url, response_data)
                    except Exception as e:
                        logger.error(f"[SLACK] process_silent_forever error: {e}", exc_info=True)
                        if resp_url:
                            _send_slack_response(resp_url, {"text": "처리 중 오류가 발생했습니다. 다시 시도해 주세요."})

                if response_url:
                    thread = threading.Thread(target=process_silent_forever, args=(user_id, sender, subject, response_url, original_blocks))
                    thread.start()
                    # 즉시 빈 응답 (Slack 타임아웃 방지)
                    return '', 200
                else:
                    # response_url이 없으면 동기 응답 (fallback)
                    from app.services.learning_store import save_user_silent_preference
                    save_user_silent_preference(user_id=user_id, sender=sender, subject=subject)
                    return jsonify({
                        "replace_original": True,
                        "text": f"🔕 `{sender}`에서 오는 같은 종류의 알림을 껐습니다. 나에게만 적용됩니다."
                    })

            elif action_id == 'undo_silent':
                v = json.loads(action['value'])
                sender = v.get('sender', 'Unknown')
                subject = v.get('subject', '(제목 없음)')
                
                # 원래 메시지 블록 가져오기
                original_message = payload.get('message', {})
                original_blocks = original_message.get('blocks', [])
                
                def process_undo_silent(uid, snd, subj, resp_url, orig_blocks):
                    try:
                        from app.services.learning_store import delete_user_silent_preference, extract_email_type_pattern
                        delete_user_silent_preference(user_id=uid, sender=snd, subject=subj)
                        type_pattern = extract_email_type_pattern(subj)
                        logger.info(f"[SLACK] Deleted silent preference for {uid}, {snd}, type: {type_pattern}")
                        
                        # 원래 메시지 블록 유지하면서 상태 변경
                        new_blocks = []
                        for block in orig_blocks:
                            # 기존 context 블록 중 알림 상태 관련 메시지는 제거 (중복 방지)
                            if _is_mute_status(block):
                                continue
                            
                            # 기존 actions 블록을 찾아 내용물만 수정
                            if block.get('type') == 'actions':
                                new_elements = []
                                for element in block.get('elements', []):
                                    # '다시 알림 받기' 버튼을 '알림 끄기' 버튼으로 복구
                                    if element.get('action_id') == 'undo_silent':
                                        new_elements.append({
                                            "type": "button",
                                            "text": {"type": "plain_text", "text": "알림 끄기"},
                                            "style": "danger",
                                            "value": json.dumps({"sender": snd, "subject": subj}, ensure_ascii=False),  # 한글·일본어 제목 6배 부풀림 방지(2000자 한도)
                                            "action_id": "silent_forever",
                                            "confirm": build_silence_confirm(snd, subj)
                                        })
                                    else:
                                        # Gmail 열기, 읽음 처리 버튼은 그대로 유지
                                        new_elements.append(element)
                                block['elements'] = new_elements
                            
                            new_blocks.append(block)
                        
                        # 차단 해제 상태 메시지 추가 (actions 블록 바로 앞에 삽입)
                        final_blocks = []
                        for block in new_blocks:
                            if block.get('type') == 'actions':
                                final_blocks.append({
                                    "type": "context",
                                    "elements": [
                                        {
                                            "type": "mrkdwn",
                                            "text": f"✅ *알림 다시 켜짐* — `{_kind_label(snd, subj)}` 종류의 메일 알림을 다시 받습니다."
                                        }
                                    ]
                                })
                            final_blocks.append(block)
                        
                        response_data = {
                            "replace_original": True,
                            "blocks": final_blocks
                        }
                        _send_slack_response(resp_url, response_data)
                    except Exception as e:
                        logger.error(f"[SLACK] process_undo_silent error: {e}", exc_info=True)
                        if resp_url:
                            _send_slack_response(resp_url, {"text": "처리 중 오류가 발생했습니다. 다시 시도해 주세요."})

                if response_url:
                    thread = threading.Thread(target=process_undo_silent, args=(user_id, sender, subject, response_url, original_blocks))
                    thread.start()
                    return '', 200
                else:
                    from app.services.learning_store import delete_user_silent_preference
                    delete_user_silent_preference(user_id=user_id, sender=sender, subject=subject)
                    return jsonify({
                        "replace_original": True,
                        "text": f"✅ `{sender}`에서 오는 같은 종류의 알림을 다시 받습니다."
                    })
            
            elif action_id == 'mark_as_read':
                return jsonify({
                    "replace_original": True,
                    "text": "✅ 확인 완료되었습니다."
                })
            
            # open_gmail 등 URL 버튼은 별도 처리 불필요
            elif action_id == 'open_gmail':
                return '', 200
            
            elif action_id == 'get_attachments':
                v = json.loads(action['value'])
                job = {"message_id": v["message_id"], "owner": v["owner"],
                       "channel": payload["channel"]["id"], "thread_ts": payload["message"]["ts"], "user_id": user_id}
                _start_attachments(job, request.host)
                return '', 200

            elif action_id == 'mark_as_read_gmail':
                v = json.loads(action['value'])
                message_id = v.get('message_id')
                owner = v.get('owner')
                
                def process_mark_as_read(msg_id, user_email, resp_url, orig_blocks):
                    try:
                        # 1. Gmail 읽음 처리
                        success = get_gmail_service().mark_as_read(msg_id, user_email)
                        
                        if success:
                            # 2. UI 업데이트 (버튼 유지, 읽음 완료 표시만 추가)
                            new_blocks = []
                            read_context_exists = False
                            
                            for block in orig_blocks:
                                # 기존 읽음 처리 완료 context가 있으면 스킵 (중복 방지)
                                if block.get('type') == 'context':
                                    elements = block.get('elements', [])
                                    if elements and 'Gmail에서 읽음 처리' in str(elements):
                                        read_context_exists = True
                                        continue
                                new_blocks.append(block)
                            
                            # 읽음 완료 context가 없으면 actions 블록 바로 앞에 추가
                            if not read_context_exists:
                                final_blocks = []
                                for block in new_blocks:
                                    if block.get('type') == 'actions':
                                        # actions 블록 앞에 읽음 처리 완료 메시지 삽입
                                        final_blocks.append({
                                            "type": "context",
                                            "elements": [
                                                {
                                                    "type": "mrkdwn",
                                                    "text": "✅ *Gmail에서 읽음 처리되었습니다.*"
                                                }
                                            ]
                                        })
                                    final_blocks.append(block)
                                new_blocks = final_blocks
                            
                            _send_slack_response(resp_url, {"replace_original": True, "blocks": new_blocks})
                        else:
                            _send_slack_response(resp_url, {"replace_original": False, "text": "❌ 읽음 처리에 실패했습니다. 잠시 후 다시 시도해주세요."})
                            
                    except Exception as e:
                        logger.error(f"[SLACK] mark_as_read_gmail error: {e}", exc_info=True)
                        _send_slack_response(resp_url, {"replace_original": False, "text": "❌ 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."})

                if response_url:
                    thread = threading.Thread(target=process_mark_as_read, args=(message_id, owner, response_url, payload.get('message', {}).get('blocks', [])))
                    thread.start()
                    return '', 200
                
        return '', 200
    except Exception as e:
        logger.error(f"[SLACK] Error: {e}", exc_info=True)
        return '', 200

if __name__ == "__main__":
    app.run(host='0.0.0.0', port=8080)
