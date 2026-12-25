/**
 * layout.tsx - 루트 레이아웃 (서버 컴포넌트)
 * 
 * [역할]
 *   - 전체 앱의 HTML 구조 및 글로벌 스타일 적용
 *   - 로그인된 사용자에게만 상단 네비게이션 바 표시
 *   - SessionProvider로 클라이언트 세션 관리
 * 
 * [네비게이션 메뉴]
 *   사용자 | 모니터링 | 변경 이력 | 시스템 설정
 */
import type { Metadata } from "next";
import { Inter } from "next/font/google";
import "./globals.css";
import { getServerSession } from "next-auth";
import { isAllowedEmail } from "@/lib/auth";
import { Providers } from "@/components/providers";
import { Navigation } from "@/app/components/Navigation";

const inter = Inter({ subsets: ["latin"] });

export const metadata: Metadata = {
  title: "Gmail Notifier 관리자",
  description: "Gmail Notifier 관리 콘솔",
};

export default async function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  const session = await getServerSession();
  const allowed = isAllowedEmail(session?.user?.email);

  return (
    <html lang="ko">
      <body className={inter.className}>
        <Providers>
          {session && allowed && <Navigation session={session} />}
          <main className="container mx-auto px-6 py-8">
            {session && !allowed ? (
              <div className="card p-6 text-center">
                <p className="font-bold text-gray-900">이 화면을 볼 권한이 없습니다</p>
                <p className="mt-2 text-sm text-gray-500">필요하시면 시스템 담당자에게 요청해 주세요.</p>
                <a href="/api/auth/signout?callbackUrl=/login" className="mt-4 inline-block text-sm text-blue-600 underline">다른 계정으로 로그인</a>
              </div>
            ) : (
              children
            )}
          </main>
        </Providers>
      </body>
    </html>
  );
}
