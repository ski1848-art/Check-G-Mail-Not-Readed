/**
 * 관리자 화면 접근 권한 판단 — 로그인할 때와 요청마다 같은 기준을 쓴다.
 *
 * [환경변수]
 *   - ADMIN_EMAILS: 들어올 수 있는 사람 목록 (쉼표 구분)
 *   - ALLOWED_EMAIL_DOMAIN: 값이 있으면 그 도메인 계정 전체 허용. 비워 두면 ADMIN_EMAILS에 적힌 사람만 허용
 *   둘 다 비어 있으면 아무도 들어올 수 없다.
 *
 * 예전에는 로그인하는 순간에만 확인해서, 목록에서 빼도 이미 로그인된 사람은 최대 30일간 계속 쓸 수 있었다.
 */
import { getServerSession } from "next-auth";

export function isAllowedEmail(email?: string | null): boolean {
  const e = email?.trim().toLowerCase();
  if (!e) return false;

  const domain = process.env.ALLOWED_EMAIL_DOMAIN?.trim().toLowerCase();
  if (domain && e.endsWith(`@${domain}`)) return true;

  const admins = (process.env.ADMIN_EMAILS ?? "")
    .split(",")
    .map((a) => a.trim().toLowerCase())
    .filter(Boolean);
  return admins.includes(e);
}

/** 로그인돼 있고 지금도 접근이 허용된 사람의 세션. 아니면 null. */
export async function getAdminSession() {
  const session = await getServerSession();
  return isAllowedEmail(session?.user?.email) ? session : null;
}
