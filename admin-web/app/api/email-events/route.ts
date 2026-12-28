/**
 * GET /api/email-events - 이메일 처리 이력 조회 (모니터링 페이지용)
 * 
 * [쿼리 파라미터]
 *   - limit: 조회 건수 (기본 50, 날짜를 고르면 그날 전체라 쓰지 않음)
 *   - category: 'notify' | 'silent' | 'all'
 *   - date: 'YYYY-MM-DD' (한국 시간 기준 그날 하루)
 * 
 * [상태 필터를 여기서 거르는 이유]
 *   상태와 시각을 함께 조건으로 걸려면 Firestore 복합 색인이 필요한데 운영에 없다.
 *   날짜를 고르면 그날 전체(하루 최대 273통, 2026-12 실측), 아니면 최근 500통을 읽어 거른다.
 * 
 * [응답 보강]
 *   - slack_targets_with_names: Slack User ID → 표시 이름 매핑 추가
 */
import { NextRequest, NextResponse } from "next/server";
import { getAdminSession } from "@/lib/auth";
import { getDb } from "@/lib/firebase-admin";

const RECENT_SCAN = 500;
const DAY_MAX = 2000; // 하루치 안전 상한

export async function GET(req: NextRequest) {
  const session = await getAdminSession();
  if (!session) return NextResponse.json({ error: "Unauthorized" }, { status: 401 });

  const { searchParams } = new URL(req.url);
  const limit = parseInt(searchParams.get("limit") || "50");
  const category = searchParams.get("category"); // 'notify' or 'silent'
  const date = searchParams.get("date"); // 'YYYY-MM-DD'
  const byCategory = !!category && category !== "all";

  const startOfDay = date ? new Date(`${date}T00:00:00+09:00`) : null;
  if (startOfDay && isNaN(startOfDay.getTime())) {
    return NextResponse.json({ error: "날짜 형식이 올바르지 않습니다" }, { status: 400 });
  }

  const db = getDb();
  try {
    // 1. 사용자 이름 매핑 정보 가져오기
    const usersSnapshot = await db.collection("routing_rules").get();
    const userMap: Record<string, string> = {};
    usersSnapshot.docs.forEach(doc => {
      userMap[doc.id] = doc.data().slack_display_name || doc.id;
    });

    // 2. 이메일 이벤트 가져오기
    const latest = db.collection("email_events").orderBy("timestamp", "desc");
    const snapshot = startOfDay
      ? await latest
          .where("timestamp", ">=", startOfDay)
          .where("timestamp", "<", new Date(startOfDay.getTime() + 24 * 60 * 60 * 1000))
          .limit(DAY_MAX)
          .get()
      : await latest.limit(byCategory ? RECENT_SCAN : limit).get();

    let docs = snapshot.docs;
    if (byCategory) docs = docs.filter(d => d.data().final_category === category);
    if (!startOfDay) docs = docs.slice(0, limit);

    return NextResponse.json(docs.map(doc => {
      const { summary, todo, ...data } = doc.data(); // 요약·할 일에는 인증번호가 들어갈 수 있어 내려주지 않는다(화면도 안 씀)
      let timestamp = data.timestamp;
      if (timestamp && typeof timestamp.toDate === "function") {
        timestamp = timestamp.toDate().toISOString();
      }
      return {
        id: doc.id,
        ...data,
        timestamp,
        slack_targets_with_names: (data.slack_targets || []).map((id: string) => ({
          id,
          name: userMap[id] || id
        }))
      };
    }));
  } catch (error) {
    console.error("Error fetching email events:", error);
    return NextResponse.json({ error: "Internal Server Error" }, { status: 500 });
  }
}
