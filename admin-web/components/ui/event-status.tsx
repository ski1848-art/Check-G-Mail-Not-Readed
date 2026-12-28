/**
 * event-status.tsx - 메일 처리 결과 배지 (메일 모니터링 · 직원 상세 화면 공용)
 */
import { Ban, BellOff, CheckCircle2, Layers } from "lucide-react";

export interface EventStatusFields {
  final_category: string;
  muted_only?: boolean; // 받는 직원 모두에게 꺼져 있는 종류
  bundled?: boolean; // 아침에 모아 보내는 메일 (새벽 알림, 앱 심사 진행 소식)
  sent_at_once?: boolean; // 모아 보내는 메일이지만 바로 보낸 것 (관리자의 [알림 전송], 모두 '앞으로도 받기')
  manually_blocked?: boolean; // 관리자가 [앞으로 차단]을 누른 메일
}

export function eventStatus(event: EventStatusFields) {
  if (event.final_category === "notify") {
    return event.bundled && !event.sent_at_once
      ? { label: "모아서", icon: Layers, color: "bg-blue-50 text-blue-700 ring-blue-600/20", help: "아침에 한 통으로 모아서 알리는 메일입니다." }
      : { label: "알림", icon: CheckCircle2, color: "bg-green-50 text-green-700 ring-green-600/20", help: "담당 직원에게 알린 메일입니다." };
  }
  if (event.muted_only && !event.manually_blocked) {
    return { label: "모두 차단", icon: BellOff, color: "bg-amber-50 text-amber-700 ring-amber-600/20", help: "받는 직원 모두에게 꺼져 있는 종류라 알리지 않았습니다." };
  }
  return {
    label: "무시", icon: Ban, color: "bg-gray-50 text-gray-600 ring-gray-500/10",
    help: event.manually_blocked ? "관리자가 앞으로 차단한 메일입니다." : "중요하지 않다고 판단해 알리지 않았습니다.",
  };
}

export function StatusBadge({ event }: { event: EventStatusFields }) {
  const { label, icon: Icon, color, help } = eventStatus(event);
  return (
    <span title={help} className={`badge shrink-0 whitespace-nowrap px-2 py-1 ring-1 ring-inset ${color}`}>
      <Icon className="h-3 w-3" /> {label}
    </span>
  );
}
