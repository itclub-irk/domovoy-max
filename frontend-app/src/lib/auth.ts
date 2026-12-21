/**
 * JWT-based авторизация для админ-панели.
 * - access (15 мин) — храним в памяти модуля (не в localStorage — XSS-protected);
 * - refresh (7 дней) — только в httpOnly-cookie, выставляется сервером;
 *   JS его не читает и не хранит. Восстановление сессии после перезагрузки —
 *   через POST /auth/refresh с cookie (см. ensureSession в api.ts).
 */

// Легаси-ключ из версии, где refresh лежал в localStorage. Чистим при
// загрузке: старый токен всё равно не будет принят новым клиентом (refresh
// идёт по cookie), а хранить его дальше — лишняя экспозиция при XSS.
const LEGACY_KEY_REFRESH = "chatbot_jkx_refresh";
const KEY_MUST_CHANGE = "chatbot_jkx_must_change_pw";
let _access: string | null = null;
let _accessExpiresAt: number = 0; // ms

try {
  localStorage.removeItem(LEGACY_KEY_REFRESH);
} catch {
  /* localStorage может быть недоступен (private mode) — не критично */
}

export function getAccessToken(): string | null {
  return _access;
}
export function setAccessToken(token: string, ttlSeconds: number): void {
  _access = token;
  _accessExpiresAt = Date.now() + ttlSeconds * 1000;
}
export function clearAccessToken(): void {
  _access = null;
  _accessExpiresAt = 0;
}
export function accessExpiresInMs(): number {
  return Math.max(0, _accessExpiresAt - Date.now());
}
export function hasAccessToken(): boolean {
  return !!_access;
}

export function getMustChangePassword(): boolean {
  return localStorage.getItem(KEY_MUST_CHANGE) === "1";
}
export function setMustChangePassword(v: boolean): void {
  if (v) localStorage.setItem(KEY_MUST_CHANGE, "1");
  else localStorage.removeItem(KEY_MUST_CHANGE);
}
export function clearMustChangePassword(): void {
  localStorage.removeItem(KEY_MUST_CHANGE);
}

export function clearAll(): void {
  clearAccessToken();
  clearMustChangePassword();
}
