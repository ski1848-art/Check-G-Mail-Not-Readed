/**
 * settings/page.tsx - 시스템 설정 페이지
 * 
 * [3개 탭]
 *   1. AI & 성능: 알림 임계값 슬라이더 (0.1~0.9), 라우팅 캐시 TTL
 *   2. 키워드 필터: 긴급 키워드 (즉시 알림), 스팸 키워드 (즉시 차단) - 칩 UI
 *   3. 도메인 정책: 화이트리스트 (우선 알림), 블랙리스트 (즉시 차단) - 칩 UI
 * 
 * [저장] PUT /api/settings → Firestore system_settings/general에 merge
 * [리셋] 서버에서 현재 설정값 다시 로드
 */
"use client";
import { useState, useEffect } from "react";
import { Slider } from "@/components/ui/slider";
import { RotateCcw, Save, BrainCircuit, Clock, ShieldCheck, Plus, X, AlertTriangle, AlertCircle } from "lucide-react";
import { useToast } from "@/components/ui/toast";

interface Settings {
  score_threshold_notify: number;
  routing_cache_ttl: number;
  blacklist_domains: string[];
  whitelist_domains: string[];
  spam_keywords: string[];
  urgent_keywords: string[];
  cost_alert_threshold_percent?: number;
  cost_alert_slack_channel?: string;
}

export default function SettingsPage() {
  const { toast } = useToast();
  const [settings, setSettings] = useState<Settings | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [activeTab, setActiveTab] = useState("ai");

  // Temporary inputs for chips
  const [newBlacklist, setNewBlacklist] = useState("");
  const [newWhitelist, setNewWhitelist] = useState("");
  const [newSpam, setNewSpam] = useState("");
  const [newUrgent, setNewUrgent] = useState("");

  useEffect(() => {
    fetchSettings();
  }, []);

  const fetchSettings = async () => {
    setLoading(true);
    try {
      const res = await fetch("/api/settings");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setSettings(data);
    } catch (error) {
      console.error("Failed to fetch settings:", error);
      setSettings(null);
    } finally {
      setLoading(false);
    }
  };

  const handleSave = async () => {
    if (!settings) return;
    setSaving(true);
    try {
      const res = await fetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings),
      });
      if (res.ok) {
        toast("시스템 설정이 업데이트되었습니다.", "success");
      } else {
        throw new Error("Failed to save");
      }
    } catch (error) {
      toast("설정을 저장하는 중 오류가 발생했습니다.", "error");
    } finally {
      setSaving(false);
    }
  };

  const addChip = (field: keyof Settings, value: string, setter: (v: string) => void) => {
    if (!settings || !value.trim()) return;
    const current = settings[field] as string[];
    if (current.includes(value.trim())) return;
    
    setSettings({
      ...settings,
      [field]: [...current, value.trim()]
    });
    setter("");
  };

  const removeChip = (field: keyof Settings, value: string) => {
    if (!settings) return;
    setSettings({
      ...settings,
      [field]: (settings[field] as string[]).filter(v => v !== value)
    });
  };

  if (loading) return (
    <div className="flex items-center justify-center py-12">
      <div className="flex items-center gap-3">
        <div className="h-5 w-5 animate-spin rounded-full border-2 border-blue-600 border-t-transparent"></div>
        <p className="text-sm text-gray-600">설정을 불러오는 중...</p>
      </div>
    </div>
  );
  if (!settings) return (
    <div className="card mx-auto mt-12 max-w-md p-8 text-center">
      <AlertCircle className="mx-auto mb-3 h-10 w-10 text-red-400" />
      <p className="font-medium text-red-700">설정을 불러오지 못했습니다.</p>
      <button onClick={fetchSettings} className="btn btn-primary mt-3">다시 시도</button>
    </div>
  );

  return (
    <div className="max-w-4xl mx-auto space-y-6 pb-20">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold tracking-tight text-gray-900">시스템 설정</h1>
          <p className="text-gray-500 text-sm mt-1">AI 판별 로직 및 필터링 정책을 한 곳에서 관리합니다.</p>
        </div>
        <div className="flex gap-2">
          <button className="btn btn-secondary" onClick={fetchSettings} disabled={saving}>
            <RotateCcw className="mr-2 h-4 w-4" /> 취소
          </button>
          <button className="btn btn-primary" onClick={handleSave} disabled={saving}>
            {saving ? "저장 중..." : <><Save className="mr-2 h-4 w-4" /> 모든 설정 저장</>}
          </button>
        </div>
      </div>

      <div className="flex border-b border-gray-200 mb-6">
        <button 
          className={`px-6 py-3 text-sm font-medium transition-colors border-b-2 ${activeTab === 'ai' ? 'border-blue-600 text-blue-600' : 'border-transparent text-gray-500 hover:text-gray-700'}`}
          onClick={() => setActiveTab('ai')}
        >
          AI & 성능
        </button>
        <button 
          className={`px-6 py-3 text-sm font-medium transition-colors border-b-2 ${activeTab === 'keywords' ? 'border-blue-600 text-blue-600' : 'border-transparent text-gray-500 hover:text-gray-700'}`}
          onClick={() => setActiveTab('keywords')}
        >
          키워드 필터
        </button>
        <button
          className={`px-6 py-3 text-sm font-medium transition-colors border-b-2 ${activeTab === 'domains' ? 'border-blue-600 text-blue-600' : 'border-transparent text-gray-500 hover:text-gray-700'}`}
          onClick={() => setActiveTab('domains')}
        >
          도메인 정책
        </button>
        <button
          className={`px-6 py-3 text-sm font-medium transition-colors border-b-2 ${activeTab === 'cost' ? 'border-blue-600 text-blue-600' : 'border-transparent text-gray-500 hover:text-gray-700'}`}
          onClick={() => setActiveTab('cost')}
        >
          비용 알림
        </button>
      </div>

      {activeTab === 'ai' && (
        <div className="space-y-6">
          <div className="card p-6">
            <h3 className="text-lg font-bold flex items-center gap-2 mb-2">
              <BrainCircuit className="h-5 w-5 text-blue-600" /> AI 판별 민감도
            </h3>
            <p className="text-sm text-gray-500 mb-6">AI가 분석한 중요도 점수가 이 값 이상일 때만 알림을 보냅니다.</p>
            
            <div className="space-y-6 px-2">
              <div className="flex justify-between items-center">
                <span className="text-sm font-semibold text-gray-700">알림 임계값</span>
                <span className="text-3xl font-bold text-blue-600">{settings.score_threshold_notify.toFixed(2)}</span>
              </div>
              <Slider 
                value={[settings.score_threshold_notify]} 
                min={0.1} 
                max={0.9} 
                step={0.05}
                onValueChange={(v) => setSettings({...settings, score_threshold_notify: v[0]})}
                className="py-4"
              />
              <div className="flex justify-between text-[11px] text-gray-400 font-medium uppercase tracking-wider">
                <span>민감하게 (알림 많아짐)</span>
                <span>보수적으로 (알림 적어짐)</span>
              </div>
            </div>
          </div>

          <div className="card p-6">
            <h3 className="text-lg font-bold flex items-center gap-2 mb-2">
              <Clock className="h-5 w-5 text-blue-600" /> 시스템 성능
            </h3>
            <div className="mt-4 flex items-center gap-6">
              <div className="flex-1">
                <label className="text-sm font-medium text-gray-700 block mb-1">설정 반영 주기(초)</label>
                <input 
                  type="number" 
                  value={settings.routing_cache_ttl}
                  onChange={(e) => setSettings({...settings, routing_cache_ttl: parseInt(e.target.value)})}
                  className="input max-w-[120px]"
                />
              </div>
              <p className="flex-[2] text-xs text-gray-500 bg-blue-50 p-3 rounded-lg border border-blue-100">
                설정 반영 주기입니다. 값이 클수록 서버 비용이 줄지만 반영이 느려집니다.
              </p>
            </div>
          </div>
        </div>
      )}

      {activeTab === 'keywords' && (
        <div className="space-y-6">
          <div className="card p-6 border-t-4 border-t-green-500">
            <h3 className="text-lg font-bold flex items-center gap-2 text-green-700 mb-1">
              <ShieldCheck className="h-5 w-5" /> 무조건 알림 키워드
            </h3>
            <p className="text-sm text-gray-500 mb-4">제목에 이 키워드가 있으면 AI 판단 없이 알림을 보냅니다. 자정~오전 9시 30분에 온 메일은 보안 경고·결제 문제·인증번호·긴급 메일만 바로 가고, 나머지는 9시 30분에 한 통으로 갑니다. 단, ‘(광고)’ 표시나 아래 차단 키워드가 있는 메일, 블랙리스트 도메인의 메일, 직원이 직접 차단한 메일은 보내지 않습니다.</p>
            <div className="flex gap-2 mb-4">
              <input 
                placeholder="새 키워드 추가..." 
                className="input flex-1"
                value={newUrgent} 
                onChange={(e) => setNewUrgent(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addChip('urgent_keywords', newUrgent, setNewUrgent)}
              />
              <button className="btn btn-primary px-3" onClick={() => addChip('urgent_keywords', newUrgent, setNewUrgent)}>
                <Plus className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              {settings.urgent_keywords.map(kw => (
                <span key={kw} className="badge bg-green-50 text-green-700 border border-green-200">
                  {kw} <X className="ml-1.5 h-3 w-3 cursor-pointer hover:text-red-500" onClick={() => removeChip('urgent_keywords', kw)} />
                </span>
              ))}
            </div>
          </div>

          <div className="card p-6 border-t-4 border-t-red-500">
            <h3 className="text-lg font-bold flex items-center gap-2 text-red-700 mb-1">
              <AlertTriangle className="h-5 w-5" /> 무조건 차단 키워드
            </h3>
            <p className="text-sm text-gray-500 mb-4">제목에 이 키워드가 있으면 바로 차단합니다. ‘광고’는 ‘(광고)’처럼 광고 표시가 있을 때만 차단하고, ‘광고계정 안내’ 같은 업무 메일은 AI가 판단합니다. 메일 모니터링에서 [알림 전송]으로 계속 받기로 한 종류는 예외입니다.</p>
            <div className="flex gap-2 mb-4">
              <input 
                placeholder="새 스팸 키워드 추가..." 
                className="input flex-1"
                value={newSpam} 
                onChange={(e) => setNewSpam(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addChip('spam_keywords', newSpam, setNewSpam)}
              />
              <button className="btn btn-danger px-3 text-white" onClick={() => addChip('spam_keywords', newSpam, setNewSpam)}>
                <Plus className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              {settings.spam_keywords.map(kw => (
                <span key={kw} className="badge bg-red-50 text-red-700 border border-red-200">
                  {kw} <X className="ml-1.5 h-3 w-3 cursor-pointer hover:text-red-500" onClick={() => removeChip('spam_keywords', kw)} />
                </span>
              ))}
            </div>
          </div>
        </div>
      )}

      {activeTab === 'cost' && (
        <div className="space-y-6">
          <div className="card p-6">
            <h3 className="text-lg font-bold flex items-center gap-2 mb-2">
              비용 알림 설정
            </h3>
            <p className="text-sm text-gray-500 mb-6">일일 비용 한도 대비 임계값에 도달하면 지정된 Slack 채널에 경고 알림을 보냅니다.</p>

            <div className="space-y-6">
              <div className="space-y-3">
                <div className="flex justify-between items-center">
                  <label className="text-sm font-semibold text-gray-700">알림 임계값 (%)</label>
                  <span className="text-3xl font-bold text-blue-600">
                    {settings.cost_alert_threshold_percent ?? 80}%
                  </span>
                </div>
                <input
                  type="range"
                  min={10}
                  max={100}
                  step={5}
                  value={settings.cost_alert_threshold_percent ?? 80}
                  onChange={(e) => setSettings({ ...settings, cost_alert_threshold_percent: parseInt(e.target.value) })}
                  className="w-full accent-blue-600"
                />
                <div className="flex justify-between text-[11px] text-gray-400 font-medium uppercase tracking-wider">
                  <span>10% (민감)</span>
                  <span>100% (한도 초과 시에만)</span>
                </div>
                <p className="text-xs text-gray-500 bg-blue-50 p-3 rounded-lg border border-blue-100">
                  예: 80% 설정 시 — 일일 비용 한도의 80%에 도달하면 Slack 채널에 경고 메시지를 전송합니다.
                </p>
              </div>

              <div className="space-y-2">
                <label className="block text-sm font-semibold text-gray-700">관리자 알림을 받을 사람</label>
                <input
                  type="text"
                  placeholder="예: U0123456789"
                  className="input max-w-sm"
                  value={settings.cost_alert_slack_channel ?? ""}
                  onChange={(e) => setSettings({ ...settings, cost_alert_slack_channel: e.target.value })}
                />
                <p className="text-xs text-gray-400">Slack 사람 ID(U로 시작) 또는 채널 ID(C로 시작). 비워 두면 기본 담당자에게 갑니다. 메일 확인이 멈추거나 메일함을 읽지 못할 때도 여기로 알립니다.</p>
              </div>
            </div>
          </div>
        </div>
      )}

      {activeTab === 'domains' && (
        <div className="space-y-6">
          <div className="card p-6">
            <h3 className="text-lg font-bold mb-1">화이트리스트 도메인</h3>
            <p className="text-sm text-gray-500 mb-4">이 도메인에서 오는 모든 메일은 중요하게 취급됩니다.</p>
            <div className="flex gap-2 mb-4">
              <input 
                placeholder="example.com" 
                className="input flex-1"
                value={newWhitelist} 
                onChange={(e) => setNewWhitelist(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addChip('whitelist_domains', newWhitelist, setNewWhitelist)}
              />
              <button className="btn btn-primary px-3" onClick={() => addChip('whitelist_domains', newWhitelist, setNewWhitelist)}>
                <Plus className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              {settings.whitelist_domains.map(dom => (
                <span key={dom} className="badge badge-gray border border-gray-200">
                  {dom} <X className="ml-1.5 h-3 w-3 cursor-pointer hover:text-red-500" onClick={() => removeChip('whitelist_domains', dom)} />
                </span>
              ))}
            </div>
          </div>

          <div className="card p-6">
            <h3 className="text-lg font-bold mb-1">블랙리스트 도메인</h3>
            <p className="text-sm text-gray-500 mb-4">이 도메인에서 오는 메일은 AI 분석을 거치지 않고 차단합니다.</p>
            <div className="flex gap-2 mb-4">
              <input 
                placeholder="marketing.com" 
                className="input flex-1"
                value={newBlacklist} 
                onChange={(e) => setNewBlacklist(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && addChip('blacklist_domains', newBlacklist, setNewBlacklist)}
              />
              <button className="btn btn-primary px-3" onClick={() => addChip('blacklist_domains', newBlacklist, setNewBlacklist)}>
                <Plus className="h-4 w-4" />
              </button>
            </div>
            <div className="flex flex-wrap gap-2">
              {settings.blacklist_domains.map(dom => (
                <span key={dom} className="badge badge-gray border border-gray-200">
                  {dom} <X className="ml-1.5 h-3 w-3 cursor-pointer hover:text-red-500" onClick={() => removeChip('blacklist_domains', dom)} />
                </span>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

