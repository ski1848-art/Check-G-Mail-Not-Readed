/**
 * 백엔드(Flask) 내부 기능 호출용 헤더
 *
 * 2026-11-29 점검 ①: 백엔드 /run-batch · /trigger-notification · /block-notification 은
 * 인증 없이 열려 있었다. 백엔드가 X-Internal-Key 헤더를 검사하도록 바뀌었으므로
 * 관리자 화면은 같은 키(INTERNAL_API_KEY, 서버 전용 환경변수)를 함께 보낸다.
 * 키가 비어 있으면 헤더를 생략한다(백엔드도 키가 없으면 검사하지 않음 — 단계적 운영 반영용).
 */
export function backendHeaders(): Record<string, string> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const key = process.env.INTERNAL_API_KEY;
  if (key) headers["X-Internal-Key"] = key;
  return headers;
}
