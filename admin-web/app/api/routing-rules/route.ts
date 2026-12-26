/**
 * /api/routing-rules - 라우팅 규칙 CRUD API
 * 
 * [GET]  전체 라우팅 규칙 목록 조회 (updated_at 내림차순)
 * [POST] 새 라우팅 규칙 생성 (Slack User ID + Gmail 계정 매핑). 이미 있는 직원이면 덮어쓰지 않고 409
 * 
 * [Firestore 구조]
 *   Collection: routing_rules
 *   Document ID: Slack User ID (예: U04E9PMTLTZ)
 *   Fields: { slack_user_id, slack_display_name, gmail_accounts[], enabled, created_by, updated_by }
 * 
 * 모든 변경은 audit_logs에 자동 기록됨.
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";
import { FieldValue } from "firebase-admin/firestore";

export async function GET(req: NextRequest) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = getDb();
  try {
    const snapshot = await db.collection("routing_rules").orderBy("updated_at", "desc").get();
    const rules = snapshot.docs.map(doc => ({ id: doc.id, ...doc.data() }));
    return NextResponse.json(rules);
  } catch (error) {
    console.error("Error fetching routing rules:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}

export async function POST(req: NextRequest) {
  const session = await getAdminSession();
  if (!session || !session.user?.email) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = getDb();
  try {
    const body = await req.json();
    const { slack_user_id, slack_display_name, gmail_accounts, enabled } = body;

    // Validation
    if (!slack_user_id || !/^U[A-Z0-9]+$/.test(slack_user_id)) {
      return NextResponse.json({ error: "Slack User ID 형식이 올바르지 않습니다" }, { status: 400 });
    }
    if (!Array.isArray(gmail_accounts)) {
      return NextResponse.json({ error: "gmail_accounts는 배열 형식이어야 합니다" }, { status: 400 });
    }

    const data = {
      slack_user_id,
      slack_display_name: slack_display_name || "",
      gmail_accounts: gmail_accounts.map((e: string) => e.toLowerCase().trim()),
      enabled: enabled ?? true,
      created_at: FieldValue.serverTimestamp(),
      updated_at: FieldValue.serverTimestamp(),
      created_by: session.user.email,
      updated_by: session.user.email,
    };

    try {
      await db.collection("routing_rules").doc(slack_user_id).create(data);
    } catch (error: any) {
      if (error?.code !== 6) throw error; // 6 = ALREADY_EXISTS
      return NextResponse.json({ error: "이미 등록된 직원입니다", exists: true }, { status: 409 });
    }

    // Audit Log
    await db.collection("audit_logs").add({
      actor_email: session.user.email,
      action: "CREATE",
      target_slack_user_id: slack_user_id,
      after: data,
      created_at: FieldValue.serverTimestamp(),
    });

    return NextResponse.json({ success: true, id: slack_user_id });
  } catch (error) {
    console.error("Error creating routing rule:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}
