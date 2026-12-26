/**
 * GET /api/stats - 대시보드 통계 API
 * 
 * [반환 데이터]
 *   - totalUsers / activeUsers: 전체/활성 사용자 수
 *   - totalProcessedToday: 오늘 처리된 메일 수 (KST 기준)
 *   - notifiedToday / bundledToday / silencedToday: 바로 알림 / 하루 한 번 모아서 알림 / 무시 건수
 *   - systemStatus: 시스템 상태 ("Healthy")
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";

export async function GET(req: NextRequest) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const db = getDb();
  try {
    const now = new Date();
    const kstOffset = 9 * 60 * 60 * 1000;
    const kstNow = new Date(now.getTime() + kstOffset);
    
    // KST 날짜의 00:00:00 계산
    const kstTodayStart = new Date(kstNow.getFullYear(), kstNow.getMonth(), kstNow.getDate());
    // 다시 UTC로 변환하여 Firestore 쿼리에 사용
    const todayStart = new Date(kstTodayStart.getTime() - kstOffset);
    
    // 1. 전체 사용자 수
    const usersSnapshot = await db.collection("routing_rules").get();
    const totalUsers = usersSnapshot.size;
    const activeUsers = usersSnapshot.docs.filter(doc => doc.data().enabled !== false).length;

    // 2. 오늘 처리된 메일 수 (timestamp 기준 - 실제 메일 수신 시각)
    // created_at이 누락된 예전 데이터를 위해 timestamp도 함께 체크
    const todayEventsSnapshot = await db.collection("email_events")
      .where("timestamp", ">=", todayStart)
      .get();
    
    // 로그로 데이터 수 확인 (Cloud Run 로그에서 확인 가능)
    console.log(`[STATS] Found ${todayEventsSnapshot.size} events for today since ${todayStart.toISOString()}`);
    
    const totalProcessedToday = todayEventsSnapshot.size;
    const notifying = todayEventsSnapshot.docs.map(doc => doc.data()).filter(d => d.final_category === 'notify');
    const bundledToday = notifying.filter(d => d.bundled && !d.sent_at_once).length;
    const notifiedToday = notifying.length - bundledToday;
    const silencedToday = totalProcessedToday - notifying.length;

    // 3. AI 판단 정확도 (예측값 - 이 데이터는 학습 데이터가 더 쌓여야 의미가 있지만 일단 구색을 맞춤)
    // 여기서는 간단히 전체 대비 알림 비중 등을 보냄
    
    return NextResponse.json({
      totalUsers,
      activeUsers,
      totalProcessedToday,
      notifiedToday,
      bundledToday,
      silencedToday,
      systemStatus: "Healthy",
      lastUpdated: new Date().toISOString()
    });
  } catch (error) {
    console.error("Error fetching stats:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}



