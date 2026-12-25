/**
 * POST /api/email-events/[id]/trigger - 수동 알림 전송 API
 * 
 * 관리자가 모니터링 페이지에서 "알림 전송" 버튼 클릭 시 호출.
 * Flask 백엔드의 /trigger-notification 엔드포인트로 요청을 프록시.
 * 
 * [동작]
 *   1. Firestore에서 해당 이메일 이벤트 조회
 *   2. Flask 백엔드로 알림 전송 요청 (slack_targets 포함)
 *      (백엔드가 같은 발신자·같은 종류를 "앞으로도 받기"로 저장)
 *   3. audit_logs에 MANUAL_NOTIFICATION_TRIGGER 기록
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";
import { FLASK_SERVICE_URL } from "@/lib/constants";
import { backendHeaders } from "@/lib/backend";

export async function POST(
  req: NextRequest,
  { params }: { params: { id: string } }
) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const email_id = params.id;
  const db = getDb();

  try {
    // 1. 해당 메일 이벤트 정보 조회 (대상자 확인용)
    const doc = await db.collection("email_events").doc(email_id).get();
    if (!doc.exists) {
      return NextResponse.json({ error: "메일 정보를 찾을 수 없습니다" }, { status: 404 });
    }

    const eventData = doc.data();
    
    // 2. Flask 백엔드로 알림 전송 요청
    const response = await fetch(`${FLASK_SERVICE_URL}/trigger-notification`, {
      method: "POST",
      headers: backendHeaders(),
      body: JSON.stringify({
        email_id: email_id,
        target_ids: eventData?.slack_targets || []
      }),
    });

    const result = await response.json();

    if (!response.ok) {
      throw new Error(result.message || "알림 전송에 실패했습니다");
    }

    // 3. Audit Log 기록 — 이미 보낸 뒤이므로, 기록 실패를 '전송 실패'로 알리지 않는다(다시 누르면 두 번 감)
    try {
      await db.collection("audit_logs").add({
        actor_email: session.user?.email,
        action: "MANUAL_NOTIFICATION_TRIGGER",
        target_email_id: email_id,
        subject: eventData?.subject,
        created_at: new Date().toISOString()
      });
    } catch (auditError) {
      console.error("Audit log write failed after manual notification:", auditError);
    }

    return NextResponse.json({ success: true, sent: result.sent, failed: result.failed });
  } catch (error: any) {
    console.error("Error triggering manual notification:", error);
    return NextResponse.json({ error: error.message || "Internal Server Error" }, { status: 500 });
  }
}
