/**
 * NextAuth 인증 설정 - Google OAuth 로그인
 * 
 * [접근 제어]
 *   허용 기준은 lib/auth.ts 한 곳에서 정한다 (ALLOWED_EMAIL_DOMAIN / ADMIN_EMAILS)
 */
import NextAuth from "next-auth";
import GoogleProvider from "next-auth/providers/google";
import { isAllowedEmail } from "@/lib/auth";

const handler = NextAuth({
  providers: [
    GoogleProvider({
      clientId: process.env.GOOGLE_CLIENT_ID || "",
      clientSecret: process.env.GOOGLE_CLIENT_SECRET || "",
    }),
  ],
  callbacks: {
    async signIn({ user }) {
      const allowed = isAllowedEmail(user.email);
      if (!allowed) console.error("권한이 없는 계정의 로그인 시도:", user.email);
      return allowed;
    },
  },
  pages: {
    signIn: "/login",
    error: "/login",
  },
});

export { handler as GET, handler as POST };
