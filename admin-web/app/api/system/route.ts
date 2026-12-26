/**
 * /api/system - 시스템 제어 API (긴급 중지/재시작/수동 배치 실행)
 * 
 * [GET]  시스템 상태 + 오늘 사용량 조회
 * [POST] 시스템 제어 액션 실행
 *   - action: "pause"     → 시스템 일시 중지 (다음 배치부터 스킵)
 *   - action: "resume"    → 시스템 재시작
 *   - action: "run_batch" → 수동 배치 실행 (Flask 백엔드 /run-batch 호출)
 *   - action: "set_limits" → 일일 AI 호출/비용 한도 변경
 * 
 * [state] 화면에 보여 줄 실제 상태
 *   paused(일시 중지) | limit(한도 초과로 쉬는 중) | stalled(15분 넘게 실행 기록 없음) | running(정상)
 * 
 * [Firestore 구조]
 *   system_control/ops_alerts, system_control/mailbox_health: 백엔드 ops_monitor가 기록
 *   system_control/status: { enabled, paused_at, daily_limit_calls, daily_limit_cost_usd, ... }
 *   daily_usage/{YYYY-MM-DD}: { calls, cost_usd, input_tokens, output_tokens }
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";
import { SYSTEM_CONTROL_COLLECTION, SYSTEM_CONTROL_DOC, OPS_ALERTS_DOC, MAILBOX_HEALTH_DOC, DAILY_USAGE_COLLECTION, BACKEND_URL } from "@/lib/constants";
import { backendHeaders } from "@/lib/backend";

const STALLED_AFTER_MS = 15 * 60 * 1000;   // 5분마다 도는 배치가 세 번 연속 빠진 시간
const MAILBOX_AFTER_MS = 30 * 60 * 1000;   // 잠깐의 오류는 보여 주지 않는다 (운영자 알림과 같은 기준)

const toMs = (value: unknown) => (value ? new Date(String(value)).getTime() || 0 : 0);

// changedAt: 재시작·한도 변경 시각 — 재시작 직후 다음 배치를 기다리는 동안 '멈춤'으로 보이지 않게
function systemState(enabled: boolean, lastBatchAt: unknown, skippedAt: unknown, changedAt: unknown) {
  if (!enabled) return "paused";
  const [batch, skipped] = [toMs(lastBatchAt), toMs(skippedAt)];
  if (Date.now() - Math.max(batch, skipped, toMs(changedAt)) > STALLED_AFTER_MS) return "stalled";
  return skipped > batch ? "limit" : "running";
}

async function failingMailboxes(db: FirebaseFirestore.Firestore, failing: Record<string, { since: string; reason: string }>) {
  const entries = Object.entries(failing || {}).filter(([, f]) => Date.now() - toMs(f.since) >= MAILBOX_AFTER_MS);
  if (!entries.length) return [];
  const rules = (await db.collection("routing_rules").get()).docs;
  return entries.sort(([a], [b]) => a.localeCompare(b)).map(([email, f]) => ({
    email,
    reason: f.reason,
    since: f.since,
    users: rules
      .filter(d => (d.data().gmail_accounts || []).includes(email))
      .map(d => ({ id: d.id, name: d.data().slack_display_name || d.id })),
  }));
}

/**
 * GET /api/system - 시스템 상태 조회
 */
export async function GET(req: NextRequest) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = getDb();
  
  try {
    // 1. 시스템 상태 조회
    const control = db.collection(SYSTEM_CONTROL_COLLECTION);
    const [statusData, opsData, healthData] = (
      await db.getAll(control.doc(SYSTEM_CONTROL_DOC), control.doc(OPS_ALERTS_DOC), control.doc(MAILBOX_HEALTH_DOC))
    ).map(doc => doc.data());
    
    // 2. 오늘 일일 사용량 조회 (KST 기준)
    const kstOffset = 9 * 60 * 60 * 1000;
    const now = new Date();
    const kstNow = new Date(now.getTime() + kstOffset);
    const today = kstNow.toISOString().split('T')[0];
    
    const usageDoc = await db.collection(DAILY_USAGE_COLLECTION).doc(today).get();
    const usageData = usageDoc.exists ? usageDoc.data() : {};
    
    return NextResponse.json({
      // 시스템 상태
      enabled: statusData?.enabled ?? true,
      state: systemState(statusData?.enabled ?? true, statusData?.last_batch_at, opsData?.skipped_at, statusData?.updated_at),
      limitReason: opsData?.skip_reason || null,
      failingMailboxes: await failingMailboxes(db, healthData?.failing),
      pausedAt: statusData?.paused_at || null,
      pausedBy: statusData?.paused_by || null,
      pauseReason: statusData?.pause_reason || null,
      
      // 일일 한도
      dailyLimitCalls: statusData?.daily_limit_calls ?? 1000,
      dailyLimitCostUsd: statusData?.daily_limit_cost_usd ?? 5.0,
      
      // 마지막 배치 정보
      lastBatchAt: statusData?.last_batch_at || null,
      lastBatchProcessed: statusData?.last_batch_processed ?? 0,
      
      // 오늘 사용량
      todayUsage: {
        date: today,
        calls: usageData?.calls ?? 0,
        costUsd: usageData?.cost_usd ?? 0,
        inputTokens: usageData?.input_tokens ?? 0,
        outputTokens: usageData?.output_tokens ?? 0,
      },
      
      lastUpdated: new Date().toISOString(),
    });
  } catch (error) {
    console.error("Error fetching system status:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}

/**
 * POST /api/system - 시스템 제어 (중지/재시작/수동 실행)
 */
export async function POST(req: NextRequest) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = getDb();
  const body = await req.json();
  const { action, reason, dailyLimitCalls, dailyLimitCostUsd } = body;
  
  try {
    const userEmail = session.user?.email || "unknown";
    const now = new Date().toISOString();
    
    switch (action) {
      case "pause": {
        // 시스템 일시 중지
        await db.collection(SYSTEM_CONTROL_COLLECTION).doc(SYSTEM_CONTROL_DOC).set({
          enabled: false,
          paused_at: now,
          paused_by: userEmail,
          pause_reason: reason || "관리자가 수동으로 일시 중지",
          updated_at: now,
          updated_by: userEmail,
        }, { merge: true });
        
        console.log(`[SYSTEM] Paused by ${userEmail}. Reason: ${reason}`);
        return NextResponse.json({ success: true, message: "시스템이 일시 중지되었습니다." });
      }
      
      case "resume": {
        // 시스템 재시작
        await db.collection(SYSTEM_CONTROL_COLLECTION).doc(SYSTEM_CONTROL_DOC).set({
          enabled: true,
          paused_at: null,
          paused_by: null,
          pause_reason: null,
          updated_at: now,
          updated_by: userEmail,
        }, { merge: true });
        
        console.log(`[SYSTEM] Resumed by ${userEmail}`);
        return NextResponse.json({ success: true, message: "시스템이 재시작되었습니다." });
      }
      
      case "run_batch": {
        // 수동 배치 실행
        try {
          const response = await fetch(`${BACKEND_URL}/run-batch`, {
            method: 'POST',
            headers: backendHeaders(),
          });
          const result = await response.json().catch(() => ({}));
          if (!response.ok) {
            // 인증 실패(401) 등을 "0건 처리 완료"로 잘못 보이지 않게 실패로 돌려준다
            console.error(`[SYSTEM] Manual batch failed (${response.status}) by ${userEmail}:`, result);
            return NextResponse.json({
              success: false,
              message: response.status === 401
                ? "배치 실행 실패: 백엔드 인증 키가 맞지 않습니다(INTERNAL_API_KEY 확인)."
                : `배치 실행 실패 (백엔드 응답 ${response.status})`,
            }, { status: 502 });
          }

          if (result.status === "skipped") {
            return NextResponse.json({ success: false, message: `실행하지 않았습니다: ${result.reason}` }, { status: 409 });
          }

          console.log(`[SYSTEM] Manual batch triggered by ${userEmail}. Result:`, result);
          return NextResponse.json({ 
            success: true, 
            message: `배치 실행 완료: ${result.processed || 0}건 처리`,
            result 
          });
        } catch (error) {
          console.error("Error triggering batch:", error);
          return NextResponse.json({ 
            success: false, 
            message: "배치 실행 실패. 백엔드 서비스를 확인하세요." 
          }, { status: 500 });
        }
      }
      
      case "set_limits": {
        // 일일 한도 설정
        const updates: Record<string, unknown> = {
          updated_at: now,
          updated_by: userEmail,
        };
        
        if (dailyLimitCalls !== undefined) {
          updates.daily_limit_calls = dailyLimitCalls;
        }
        if (dailyLimitCostUsd !== undefined) {
          updates.daily_limit_cost_usd = dailyLimitCostUsd;
        }
        
        await db.collection(SYSTEM_CONTROL_COLLECTION).doc(SYSTEM_CONTROL_DOC).set(updates, { merge: true });
        
        console.log(`[SYSTEM] Limits updated by ${userEmail}:`, { dailyLimitCalls, dailyLimitCostUsd });
        return NextResponse.json({ success: true, message: "일일 한도가 업데이트되었습니다." });
      }
      
      default:
        return NextResponse.json({ error: "Invalid action" }, { status: 400 });
    }
  } catch (error) {
    console.error("Error controlling system:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}

