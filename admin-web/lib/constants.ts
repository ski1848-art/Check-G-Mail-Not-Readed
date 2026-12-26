// Firestore 컬렉션/문서 상수
export const SETTINGS_COLLECTION = "system_settings";
export const SETTINGS_DOC = "general";
export const SYSTEM_CONTROL_COLLECTION = "system_control";
export const SYSTEM_CONTROL_DOC = "status";
export const OPS_ALERTS_DOC = "ops_alerts"; // 한도 초과로 건너뛴 기록 (백엔드 app/services/ops_monitor.py가 씀)
export const MAILBOX_HEALTH_DOC = "mailbox_health"; // 못 읽는 메일함 목록 (백엔드가 씀)
export const DAILY_USAGE_COLLECTION = "daily_usage";

// Flask 백엔드 URL (환경변수에서 로드)
export const FLASK_SERVICE_URL = process.env.FLASK_SERVICE_URL || process.env.BACKEND_URL || "";
export const BACKEND_URL = process.env.BACKEND_URL || process.env.FLASK_SERVICE_URL || "";
