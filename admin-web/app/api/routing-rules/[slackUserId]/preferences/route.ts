/**
 * /api/routing-rules/[slackUserId]/preferences - 사용자 차단 목록 API
 * 
 * [GET]    사용자가 Slack에서 "알림 차단"한 발신자/유형 목록 조회
 * [DELETE] 관리자가 차단을 해제 (id 쿼리 파라미터 = GET이 준 문서 ID)
 * 
 * Firestore user_feedback 컬렉션에서 preference="silent"인 문서를 조회.
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";
export async function GET(
  req: NextRequest,
  { params }: { params: { slackUserId: string } }
) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const { slackUserId } = params;
  const db = getDb();

  try {
    const snapshot = await db.collection("user_feedback")
      .where("user_id", "==", slackUserId)
      .where("preference", "==", "silent")
      .orderBy("created_at", "desc")
      .get();

    const preferences = snapshot.docs.map(doc => ({
      id: doc.id,
      ...doc.data()
    }));

    return NextResponse.json(preferences);
  } catch (error) {
    console.error("Error fetching user preferences:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}

// DELETE /api/routing-rules/[slackUserId]/preferences?id=<문서 ID>
// 수신 거부 해제
//
// 2026-11-29 점검 ③: 예전에는 `${slackUserId}_${sender}` 라는 존재하지 않는 문서 이름으로 삭제해
// (백엔드는 sha256(user_sender_유형) 앞 32자로 저장) 화면에는 '성공'이 떠도 실제 차단이 남았다.
// 이제 GET이 내려준 실제 문서 ID로 삭제하고, 그 문서가 이 사용자 것인지 확인한다.
export async function DELETE(
  req: NextRequest,
  { params }: { params: { slackUserId: string } }
) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const { slackUserId } = params;
  const { searchParams } = new URL(req.url);
  const docId = searchParams.get("id");

  if (!docId) {
    return NextResponse.json({ error: "해제할 차단 항목(id)이 필요합니다" }, { status: 400 });
  }
  // 백엔드가 만드는 문서 ID는 16진수 32자. 빗금 등으로 다른 경로를 가리키지 못하게 형식 제한
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(docId)) {
    return NextResponse.json({ error: "차단 항목 id 형식이 올바르지 않습니다" }, { status: 400 });
  }

  const db = getDb();

  try {
    const ref = db.collection("user_feedback").doc(docId);
    const snap = await ref.get();
    if (!snap.exists) {
      return NextResponse.json({ error: "차단 항목을 찾을 수 없습니다" }, { status: 404 });
    }
    const data = snap.data() || {};
    if (data.user_id !== slackUserId) {
      return NextResponse.json({ error: "이 사용자의 차단 항목이 아닙니다" }, { status: 403 });
    }

    if (data.preference === "notify") {
      return NextResponse.json({ success: true }); // 그사이 '앞으로도 받기'로 바뀜 — 이미 차단이 아니다
    }

    // 삭제와 감사 기록을 한 번에 처리(한쪽만 성공해 '해제됐는데 실패로 보이는' 상태 방지)
    const batch = db.batch();
    if (data.restore_notify === true) {
      // 관리자가 '앞으로도 받기'로 지정했던 유형 → 지우지 않고 그 지정으로 되돌린다 (learning_store.py와 같은 기준)
      batch.update(ref, { preference: "notify", restore_notify: false, created_at: new Date().toISOString() });
    } else {
      batch.delete(ref);
    }
    batch.set(db.collection("audit_logs").doc(), {
      actor_email: session.user?.email,
      action: "DELETE_PREFERENCE",
      target_slack_user_id: slackUserId,
      before: {
        id: docId,
        sender: data.sender ?? null,
        subject_pattern: data.subject_pattern ?? null,
      },
      created_at: new Date().toISOString()
    });
    await batch.commit();

    return NextResponse.json({ success: true });
  } catch (error) {
    console.error("Error deleting user preference:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}
