/**
 * REST-клиент для /api/v1.
 * - access JWT в памяти (быстро);
 * - refresh JWT — только в httpOnly-cookie: JS его не видит и не хранит
 *   HttpOnly-cookie не доступен JavaScript при XSS;
 * - на 401 автоматически обновляет пару через /auth/refresh (cookie едет
 *   сама, `credentials: "include"`), повторяет запрос;
 * - на повторный 401 — редирект на /login.
 *
 * Cookie-эндпоинты требуют CSRF-заголовок `X-Requested-With` (см. сервер).
 */
import {
  getAccessToken, setAccessToken, clearAll, setMustChangePassword,
} from "./auth";

const BASE = "/api/v1";
const CSRF_HEADERS = { "X-Requested-With": "XMLHttpRequest" };

export class ApiError extends Error {
  status: number;
  payload: unknown;
  constructor(status: number, message: string, payload?: unknown) {
    super(message);
    this.status = status;
    this.payload = payload;
  }
}

/** Достать человекочитаемое сообщение из payload ошибки (FastAPI / pydantic). */
function extractErrorMessage(payload: unknown, status: number): string {
  if (!payload || typeof payload !== "object") return `HTTP ${status}`;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // Pydantic validation errors: [{loc:["body","field"], msg:"...", type:"...", ...}, ...]
    const parts = detail.map((item) => {
      if (item && typeof item === "object") {
        const obj = item as Record<string, unknown>;
        const msg = typeof obj.msg === "string" ? obj.msg : null;
        const loc = obj.loc;
        const path = Array.isArray(loc)
          ? loc.filter((p) => p !== "body").join(".")
          : "";
        if (msg && path) return `${path}: ${msg}`;
        if (msg) return msg;
        return JSON.stringify(obj);
      }
      return String(item);
    });
    return parts.join("; ");
  }
  if (detail && typeof detail === "object") {
    return JSON.stringify(detail);
  }
  return `HTTP ${status}`;
}

type RequestOptions = Omit<RequestInit, "headers" | "body"> & {
  body?: unknown;
  headers?: Record<string, string>;
  raw?: boolean;
  _retry?: boolean;
};

async function doFetch(path: string, opts: RequestOptions): Promise<Response> {
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(opts.headers || {}),
  };
  const tok = getAccessToken();
  if (tok) headers["Authorization"] = `Bearer ${tok}`;

  let body: BodyInit | undefined;
  if (opts.body !== undefined) {
    if (opts.body instanceof FormData) {
      body = opts.body;
    } else {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(opts.body);
    }
  }

  return fetch(`${BASE}${path}`, { ...opts, headers, body });
}

let _refreshInFlight: Promise<boolean> | null = null;

async function requestRefresh(): Promise<boolean> {
  try {
    // Refresh читается сервером из httpOnly-cookie; тело пустое. Новый
    // refresh сервер кладёт в Set-Cookie, JS его не видит.
    const res = await fetch(`${BASE}/auth/refresh`, {
      method: "POST",
      headers: { ...CSRF_HEADERS },
      credentials: "include",
    });
    if (!res.ok) return false;
    const data = await res.json();
    setAccessToken(data.access, data.access_expires_in);
    if (typeof data.must_change_password === "boolean") {
      setMustChangePassword(data.must_change_password);
    }
    return true;
  } catch {
    return false;
  }
}

/**
 * Single-flight: при пачке параллельных 401 refresh предъявляется один раз.
 * Второе предъявление того же токена сервер считает кражей и гасит все сессии.
 */
function tryRefresh(): Promise<boolean> {
  if (!_refreshInFlight) {
    _refreshInFlight = requestRefresh().finally(() => {
      _refreshInFlight = null;
    });
  }
  return _refreshInFlight;
}

/**
 * Восстановить сессию при загрузке приложения: access живёт только в памяти,
 * поэтому после перезагрузки страницы его нет — пробуем refresh по cookie.
 * Возвращает false, если cookie нет/протухла (тогда — экран логина).
 */
export function ensureSession(): Promise<boolean> {
  return tryRefresh();
}

export async function apiFetch<T = unknown>(
  path: string,
  opts: RequestOptions = {},
): Promise<T> {
  let res = await doFetch(path, opts);

  if (res.status === 401 && !opts._retry) {
    const ok = await tryRefresh();
    if (ok) {
      res = await doFetch(path, { ...opts, _retry: true });
    } else {
      clearAll();
      if (!window.location.pathname.startsWith("/login")) {
        window.location.assign("/login");
      }
      throw new ApiError(401, "Unauthorized");
    }
    if (res.status === 401) {
      clearAll();
      if (!window.location.pathname.startsWith("/login")) {
        window.location.assign("/login");
      }
      throw new ApiError(401, "Unauthorized");
    }
  }

  if (opts.raw) return res as unknown as T;

  if (!res.ok) {
    let payload: unknown;
    try { payload = await res.json(); } catch { /* noop */ }
    throw new ApiError(res.status, extractErrorMessage(payload, res.status), payload);
  }

  if (res.status === 204) return undefined as T;
  const ct = res.headers.get("content-type") || "";
  if (ct.includes("application/json")) return res.json();
  return (await res.text()) as unknown as T;
}

/* ── Auth ─────────────────────────────────────────────────────────────── */

export interface LoginResponse {
  access: string;
  access_expires_in: number;
  role: string;
  email: string;
  tenant_slug: string;
  must_change_password: boolean;
}

export async function login(email: string, password: string, totp?: string): Promise<LoginResponse> {
  const res = await fetch(`${BASE}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...CSRF_HEADERS },
    credentials: "include",
    body: JSON.stringify({ email, password, totp: totp || undefined }),
  });
  if (!res.ok) {
    let detail = "Не удалось войти";
    try {
      const j = await res.json();
      detail = j.detail || detail;
    } catch { /* noop */ }
    throw new ApiError(res.status, detail);
  }
  const data = await res.json();
  setAccessToken(data.access, data.access_expires_in);
  setMustChangePassword(!!data.must_change_password);
  return data;
}

export function logout(): void {
  // Сервер погасит refresh из cookie и удалит её; ответ не ждём — уходим
  // со страницы сразу. keepalive — чтобы запрос ушёл при уходе со страницы.
  fetch(`${BASE}/auth/logout`, {
    method: "POST",
    headers: { ...CSRF_HEADERS },
    credentials: "include",
    keepalive: true,
  }).catch(() => { /* noop */ });
  clearAll();
}

/* ── DTOs ─────────────────────────────────────────────────────────────── */

export interface MeResponse {
  role: string;
  tenant_slug: string;
  tenant_name: string;
  tenant_timezone: string;
  email: string | null;
  is_admin_token: boolean;
  totp_enabled: boolean;
}

export interface UserOut {
  id: string; email: string;
  role: "viewer" | "operator" | "tenant_admin" | "superadmin";
  is_active: boolean; totp_enabled: boolean;
  last_login_at: string | null; created_at: string; tenant_id: string;
}
export interface CreatedUserResponse { user: UserOut; temporary_password: string; }
export interface ResetPasswordResponse { user_id: string; temporary_password: string; }

export interface DictItem { id: string; word: string; severity: number; created_at: string; }
export interface DictListResponse { items: DictItem[]; total: number; limit: number; offset: number; }
export interface ImportReport { imported: number; skipped: number; errors: string[]; }
export interface PolicyResponse {
  id: string; scope: string; chat_id: string | null;
  period: "lifetime" | "month" | "week";
  mute_scale: Record<string, { action: string; duration_minutes?: number | null }>;
  shadow_mode: boolean; active: boolean; updated_at: string;
}
export interface ViolationOut {
  id: string; chat_id: string; external_user_id: number; external_message_id: string;
  matched: string[]; kind: "profanity" | "phishing" | "mixed";
  level: number | null; action_taken: string | null; whitelisted: boolean;
  message_text: string | null; author_name: string | null; author_username: string | null;
  ts: string;
}
export interface MuteOut {
  id: string; chat_id: string; external_user_id: number; level: number;
  mute_until: string | null; lifetime_count: number; month_count: number; last_violation_at: string | null;
}
export interface UnblockRequestOut {
  id: string; tenant_id: string; mute_state_id: string;
  external_user_id: number; external_chat_id_dm: number;
  requester_name: string | null; requester_username: string | null;
  message_text: string | null;
  status: "pending" | "approved" | "rejected";
  decided_by_user_id: string | null; decided_at: string | null;
  decision_note: string | null; created_at: string;
  chat_id: string | null; chat_title: string | null; external_chat_id: number | null;
  level: number | null; mute_until: string | null;
  last_violation_matched: string[] | null; last_violation_message: string | null;
}
export interface DashboardResponse {
  tenant_slug: string; tenant_name: string; bots: number; chats: number;
  counters: {
    period: string; violations_total: number; violations_deleted: number;
    mutes_active: number; emergency_triggers: number;
    broadcasts_sent: number; broadcasts_scheduled: number;
  };
  alerts: { kind: string; severity: string; message: string }[];
}
export interface StatsCard {
  metric: string;
  label: string;
  aggregation: "last" | "sum";
  value: number;
  prev: number;
  delta: number;
  delta_pct: number | null;
}
export interface StatsSeriesPoint {
  date: string;
  values: Record<string, number>;
}
export interface StatsSeries {
  key: string;
  metrics: string[];
  points: StatsSeriesPoint[];
}
export interface StatsOverviewResponse {
  tenant: { id: string; slug: string; name: string };
  period: { days: number; date_from: string; date_to: string; timezone: string };
  cards: StatsCard[];
  series: StatsSeries[];
}
export interface ContactOut {
  id: string; code: string; name: string; phone: string;
  service_type: string; priority: number; active: boolean;
  // null — контакт общий для всех ботов кабинета; иначе — только для этого бота
  // (перекрывает общий с тем же code).
  bot_id: string | null;
}
export interface TopicListItem {
  id: string; name: string; priority: number; cooldown_seconds: number;
  time_window_start: string | null; time_window_end: string | null;
  active: boolean; triggers_count: number;
}
export interface TriggerOut {
  id: string; phrase: string; match_mode: string;
  min_similarity: number | null; active: boolean;
}
export interface TopicDetail {
  id: string; name: string; response_template: string; priority: number;
  cooldown_seconds: number; time_window_start: string | null;
  time_window_end: string | null; active: boolean; triggers: TriggerOut[];
}
export interface ContactCreateIn {
  name: string; phone?: string; service_type?: string;
  priority?: number; active?: boolean; code?: string;
  // Не указан — общий контакт кабинета; иначе — только для этого бота.
  bot_id?: string | null;
}
export interface TopicCreateIn {
  name: string; response_template: string; priority?: number;
  cooldown_seconds?: number;
  time_window_start?: string | null; time_window_end?: string | null;
  active?: boolean;
}
export type TopicUpdateIn = Partial<TopicCreateIn>;
export interface BroadcastListItem {
  id: string; kind: "single_chat" | "multi_chat" | "all_chats"; status: string;
  text_preview: string; targets_total: number;
  // >0 — fan-out родитель: столько дочерних рассылок (по одной на бота).
  children_total: number;
  scheduled_at: string | null; sent_at: string | null; created_at: string;
}
export interface BroadcastJobStarted {
  job_id: string; action: "edit" | "revoke"; broadcast_id: string;
  broadcasts_total: number; deliveries_total: number;
}
export interface BroadcastJob {
  job_id: string; action: "edit" | "revoke"; broadcast_id: string;
  status: "running" | "done" | "failed";
  broadcasts_total: number; deliveries_total: number;
  processed: number; edited: number; deleted: number; failed: number;
  errors: { chat?: number; broadcast?: string; error: string }[];
  error?: string; created_at: string; finished_at?: string;
  reused?: boolean;
}
export interface BroadcastDetailOut {
  id: string; status: string; text: string;
  parent_id: string | null; children_total: number;
  deliveries: { id: string; external_chat_id: number; status: string; error: string | null }[];
}
export interface ChatOut {
  id: string; bot_id: string; external_chat_id: number; chat_type: string;
  title: string | null; is_active: boolean;
  status: "pending" | "active" | "disabled";
  approved_by_user_id: string | null;
  approved_at: string | null;
  joined_at: string | null;
  bot_has_admin_rights: boolean | null;
  bot_rights_checked_at: string | null;
  // Гео-привязка (трек «Служба ЖКХ ИО»): null = не размечено
  geo_city: string | null;
  geo_municipality: string | null;
  geo_district: string | null;
  geo_address: string | null;
  geo_uk_name: string | null;
  group_ids: string[];
}
export interface ChatBotRightsOut {
  chat_id: string;
  external_chat_id: number;
  bot_has_admin_rights: boolean;
  bot_rights_checked_at: string;
}
export interface ChatMemberOut {
  user_id: number; name: string | null; username: string | null;
  is_admin: boolean; is_bot: boolean;
}
export interface AuditOut {
  id: string; actor_user_id: string | null; action: string;
  target_type: string | null; target_id: string | null;
  payload: unknown; ip: string | null; ts: string;
}
export interface BotOut {
  id: string; name: string; username: string | null; bot_external_id: number | null;
  messenger: string; type: "moderation" | "emergency" | "broadcast" | "multipurpose";
  status: "active" | "paused" | "disabled"; created_at: string;
  token_present?: boolean;
  // Личность бота (null = наследовать от кабинета). name — админ-ярлык,
  // display_name — имя УК, которое видит житель.
  display_name?: string | null;
  description?: string | null;
  welcome_intro?: string | null;
  help_text?: string | null;
}
export interface BotPersonalityPatch {
  display_name?: string | null;
  description?: string | null;
  welcome_intro?: string | null;
  help_text?: string | null;
}
export interface BotSubscriptionOut {
  url: string;
  time: number | null;
}
export interface BotSubscriptionsOut {
  bot_id: string;
  bot_external_id: number | null;
  subscriptions: BotSubscriptionOut[];
  polling_conflict: boolean;
}
export type PhishingKind = "exact" | "domain" | "regex";
export interface PhishingOut {
  id: string; pattern: string; kind: PhishingKind;
  note: string | null; active: boolean; created_at: string;
}
export interface PhishingTestResponse {
  matched: boolean; pattern_id?: string | null; pattern?: string | null; kind?: PhishingKind | null;
}
export interface WhitelistOut {
  id: string; scope: "tenant" | "chat"; chat_id: string | null;
  external_user_id: number; note: string | null; created_at: string;
}

// ── Трек «Служба ЖКХ ИО»: гео-реестр, whitelist, blacklist, антискам ──

export interface GroupOut { id: string; name: string; }

export interface GeoFacetsOut {
  cities: string[]; municipalities: string[]; districts: string[];
  uk_names: string[]; groups: GroupOut[];
}

export interface RegistryImportOut {
  matched: number; unmatched: string[]; errors: string[];
}

export interface WhitelistMemberOut {
  id: string; external_user_id: number; full_name: string | null;
  phone: string | null; role_title: string | null; note: string | null;
  created_at: string;
}

export interface BlacklistEntryOut {
  id: string; external_user_id: number; user_name: string | null;
  reason: string | null; created_at: string;
}

export interface JoinSpamIncidentOut {
  id: string; external_user_id: number; user_name: string | null;
  subject_kind: "added_user" | "inviter"; inviter_id: number | null;
  chat_ids: { external_chat_id: number; title: string | null }[];
  chats_count: number; window_minutes: number;
  status: "open" | "resolved" | "dismissed";
  action_taken: string | null; resolved_at: string | null; created_at: string;
}

export interface SegmentChatOut {
  id: string; external_chat_id: number; title: string | null;
  geo_city: string | null; geo_municipality: string | null;
  geo_district: string | null; geo_uk_name: string | null;
}

export interface SegmentFilter {
  geo_city?: string | null;
  geo_municipality?: string | null;
  geo_district?: string | null;
  geo_uk_name?: string | null;
  title_query?: string | null;
  group_ids?: string[];
}
export interface MembersTarget {
  kind: "all_active" | "segment" | "chat_ids";
  segment?: SegmentFilter;
  chat_ids?: string[];
}
export interface MembersRemoveJob {
  status: "running" | "done" | "failed";
  user_ids: number[]; block: boolean;
  chats_total: number; total_pairs: number;
  processed: number; kicked: number; failed: number;
  errors: { chat: number; user?: number; error: string }[];
  error?: string; created_at: string; finished_at?: string;
}

export interface KickResultOut {
  incident_id: string; kicked_from: number; failed: number[];
}

/* ── P2: представители УК, админы по сегменту, заявки жителей ────────── */

export interface UkRepOut {
  id: string; uk_name: string; external_user_id: number;
  full_name: string | null; make_admin: boolean; is_active: boolean;
  note: string | null; created_at: string;
}

export interface UkRepImportOut {
  created: number; updated: number; deactivated: number; errors: string[];
}

export interface UkRepSyncJob {
  status: "running" | "done" | "failed";
  uk_names: string[]; reps_total: number; chats_total: number;
  processed: number; added: number; promoted: number; already: number;
  removed: number; failed: number;
  errors: { chat: number; user?: number; error: string }[];
  error?: string; created_at: string; finished_at?: string;
}

export interface AdminsPermissionsOut {
  permissions: Record<string, string>;
  presets: Record<string, { label: string; permissions: string[] }>;
}

export interface AdminsJob {
  status: "running" | "done" | "failed";
  action: "promote" | "revoke";
  user_ids: number[]; permissions: string[];
  chats_total: number; total_pairs: number;
  processed: number; done: number; failed: number;
  errors: { chat: number; user?: number; error: string }[];
  error?: string; created_at: string; finished_at?: string;
}

export interface JoinRequestOut {
  id: string; external_user_id: number; account_name: string | null;
  full_name: string; reason: string; address: string;
  matched_chat_id: string | null; matched_chat_title: string | null;
  status: "pending" | "approved" | "rejected";
  decision_note: string | null; decided_at: string | null; created_at: string;
}

/* ── Endpoints ────────────────────────────────────────────────────────── */

export const Api = {
  me: () => apiFetch<MeResponse>("/me"),
  dashboard: (period: string = "today") =>
    apiFetch<DashboardResponse>(`/dashboard?period=${encodeURIComponent(period)}`),
  statsOverview: (days: number) =>
    apiFetch<StatsOverviewResponse>(`/stats/overview?days=${days}`),
  chats: (status?: "pending" | "active" | "disabled") =>
    apiFetch<ChatOut[]>(`/chats${status ? `?status=${status}` : ""}`),
  chatApprove: (id: string) =>
    apiFetch<ChatOut>(`/chats/${id}/approve`, { method: "POST" }),
  chatDisable: (id: string) =>
    apiFetch<ChatOut>(`/chats/${id}/disable`, { method: "POST" }),
  chatCheckBotRights: (id: string) =>
    apiFetch<ChatBotRightsOut>(`/chats/${id}/check-bot-rights`, { method: "POST" }),
  chatMembers: (chatId: string, q?: string) =>
    apiFetch<{ items: ChatMemberOut[]; total: number }>(
      `/moderation/chats/${chatId}/members${q ? `?q=${encodeURIComponent(q)}` : ""}`,
    ),
  bots: () => apiFetch<BotOut[]>("/bots"),
  botCreate: (payload: { name: string; type: BotOut["type"]; token: string }) =>
    apiFetch<BotOut>("/bots", { method: "POST", body: payload }),
  botUpdate: (
    id: string,
    patch: { name?: string; status?: BotOut["status"] } & BotPersonalityPatch,
  ) =>
    apiFetch<BotOut>(`/bots/${id}`, { method: "PUT", body: patch }),
  botRotateToken: (id: string, token: string) =>
    apiFetch<BotOut>(`/bots/${id}/rotate-token`, { method: "POST", body: { token } }),
  botDelete: (id: string, hard = false) =>
    apiFetch<BotOut>(`/bots/${id}${hard ? "?hard=true" : ""}`, { method: "DELETE" }),
  botSubscriptions: (id: string) =>
    apiFetch<BotSubscriptionsOut>(`/bots/${id}/subscriptions`),
  botUnsubscribeWebhook: (id: string, url: string) =>
    apiFetch<BotSubscriptionsOut>(`/bots/${id}/unsubscribe-webhook`, {
      method: "POST", body: { url },
    }),

  auth: {
    changePassword: (current_password: string, new_password: string) =>
      apiFetch<void>("/auth/change-password", {
        method: "POST", body: { current_password, new_password },
      }),
    setup2FA: (totp?: string) =>
      apiFetch<{ secret: string; provisioning_uri: string; qr_text: string }>(
        "/auth/2fa/setup", { method: "POST", body: totp ? { totp } : undefined },
      ),
    enable2FA: (totp: string) =>
      apiFetch<void>("/auth/2fa/enable", { method: "POST", body: { totp } }),
    disable2FA: (totp: string) =>
      apiFetch<void>("/auth/2fa/disable", { method: "POST", body: { totp } }),
  },

  phishing: {
    list: () => apiFetch<PhishingOut[]>("/moderation/phishing"),
    create: (payload: { pattern: string; kind: PhishingKind; note?: string; active?: boolean }) =>
      apiFetch<PhishingOut>("/moderation/phishing", { method: "POST", body: payload }),
    update: (id: string, patch: Partial<{ pattern: string; kind: PhishingKind; note: string; active: boolean }>) =>
      apiFetch<PhishingOut>(`/moderation/phishing/${id}`, { method: "PUT", body: patch }),
    remove: (id: string) =>
      apiFetch<void>(`/moderation/phishing/${id}`, { method: "DELETE" }),
    test: (url: string) =>
      apiFetch<PhishingTestResponse>("/moderation/phishing/test", { method: "POST", body: { url } }),
  },

  whitelist: {
    list: () => apiFetch<WhitelistOut[]>("/moderation/whitelist"),
    create: (payload: { external_user_id: number; scope?: "tenant" | "chat"; chat_id?: string; note?: string }) =>
      apiFetch<WhitelistOut>("/moderation/whitelist", { method: "POST", body: payload }),
    remove: (id: string) =>
      apiFetch<void>(`/moderation/whitelist/${id}`, { method: "DELETE" }),
  },

  policy: {
    get: () => apiFetch<PolicyResponse>("/moderation/policy"),
    update: (patch: Partial<Pick<PolicyResponse, "period" | "mute_scale" | "shadow_mode" | "active">>) =>
      apiFetch<PolicyResponse>("/moderation/policy", { method: "PUT", body: patch }),
  },

  violations: {
    list: (params: { limit?: number; offset?: number; chat_id?: string; user_id?: number; kind?: string }) => {
      const qs = new URLSearchParams();
      if (params.limit !== undefined) qs.set("limit", String(params.limit));
      if (params.offset !== undefined) qs.set("offset", String(params.offset));
      if (params.chat_id) qs.set("chat_id", params.chat_id);
      if (params.user_id !== undefined) qs.set("user_id", String(params.user_id));
      if (params.kind) qs.set("kind", params.kind);
      return apiFetch<{ items: ViolationOut[]; total: number; limit: number; offset: number }>(
        `/moderation/violations?${qs}`,
      );
    },
  },

  mutes: {
    list: (activeOnly = true) =>
      apiFetch<MuteOut[]>(`/moderation/mutes?active_only=${activeOnly}`),
    release: (chat_id: string, external_user_id: number, reason?: string) =>
      apiFetch<void>("/moderation/mutes/release", {
        method: "POST", body: { chat_id, external_user_id, reason },
      }),
    apply: (chat_id: string, external_user_id: number, duration_minutes: number | null, reason?: string) =>
      apiFetch<MuteOut>("/moderation/mutes/apply", {
        method: "POST", body: { chat_id, external_user_id, duration_minutes, reason: reason || null },
      }),
    kick: (chat_id: string, external_user_id: number, reason?: string) =>
      apiFetch<MuteOut>("/moderation/mutes/kick", {
        method: "POST", body: { chat_id, external_user_id, reason: reason || null },
      }),
  },

  unblock: {
    list: (status: "pending" | "approved" | "rejected" | "all" = "pending") =>
      apiFetch<UnblockRequestOut[]>(`/unblock-requests?status=${status}`),
    approve: (id: string, note?: string) =>
      apiFetch<UnblockRequestOut>(`/unblock-requests/${id}/approve`, {
        method: "POST", body: { note: note || null },
      }),
    reject: (id: string, note?: string) =>
      apiFetch<UnblockRequestOut>(`/unblock-requests/${id}/reject`, {
        method: "POST", body: { note: note || null },
      }),
  },

  emergency: {
    topics: () => apiFetch<TopicListItem[]>("/emergency/topics"),
    getTopic: (id: string) => apiFetch<TopicDetail>(`/emergency/topics/${id}`),
    createTopic: (body: TopicCreateIn) =>
      apiFetch<TopicDetail>("/emergency/topics", { method: "POST", body }),
    updateTopic: (id: string, body: TopicUpdateIn) =>
      apiFetch<TopicDetail>(`/emergency/topics/${id}`, { method: "PUT", body }),
    deleteTopic: (id: string) =>
      apiFetch<void>(`/emergency/topics/${id}`, { method: "DELETE" }),
    addTrigger: (topicId: string, body: { phrase: string; active?: boolean; match_mode?: string }) =>
      apiFetch<TriggerOut>(`/emergency/topics/${topicId}/triggers`, { method: "POST", body }),
    updateTrigger: (id: string, body: { phrase?: string; active?: boolean; match_mode?: string }) =>
      apiFetch<TriggerOut>(`/emergency/triggers/${id}`, { method: "PUT", body }),
    deleteTrigger: (id: string) =>
      apiFetch<void>(`/emergency/triggers/${id}`, { method: "DELETE" }),
    contacts: () => apiFetch<ContactOut[]>("/emergency/contacts"),
    createContact: (body: ContactCreateIn) =>
      apiFetch<ContactOut>("/emergency/contacts", { method: "POST", body }),
    updateContact: (id: string, patch: Partial<Pick<ContactOut, "name" | "phone" | "service_type" | "priority" | "active">>) =>
      apiFetch<ContactOut>(`/emergency/contacts/${id}`, { method: "PUT", body: patch }),
    deleteContact: (id: string, force = false) =>
      apiFetch<void>(`/emergency/contacts/${id}${force ? "?force=true" : ""}`, { method: "DELETE" }),
    testMatch: (text: string) =>
      apiFetch<{ matched: { topic_id: string; topic_name: string; matched_phrase: string; priority: number }[] }>(
        "/emergency/test/match",
        { method: "POST", body: { text } },
      ),
  },

  broadcasts: {
    list: (params: { limit?: number; offset?: number; status?: string }) => {
      const qs = new URLSearchParams();
      if (params.limit !== undefined) qs.set("limit", String(params.limit));
      if (params.offset !== undefined) qs.set("offset", String(params.offset));
      if (params.status) qs.set("status", params.status);
      return apiFetch<{ items: BroadcastListItem[]; total: number; limit: number; offset: number }>(
        `/broadcasts?${qs}`,
      );
    },
    create: (payload: {
      kind: "single_chat" | "multi_chat" | "all_chats";
      text: string; format?: "markdown" | "plain";
      target_chat_ids?: string[]; scheduled_at?: string | null;
      idempotency_key?: string;
      // Обязателен, если у тенанта больше одного активного бота.
      bot_id?: string;
      // Сегментный таргетинг (geo/название/группы) — приоритет над target_chat_ids.
      segment?: SegmentFilter;
    }) => apiFetch("/broadcasts", { method: "POST", body: payload }),
    cancel: (id: string) =>
      apiFetch<void>(`/broadcasts/${id}/cancel`, { method: "POST" }),
    get: (id: string) =>
      apiFetch<BroadcastDetailOut>(`/broadcasts/${id}`),
    // Правка/отзыв — фоновый job (обходит все доставки, может идти минутами):
    // возвращает job_id, статус — через jobStatus().
    edit: (id: string, text: string) =>
      apiFetch<BroadcastJobStarted>(`/broadcasts/${id}/edit`, { method: "POST", body: { text } }),
    revoke: (id: string) =>
      apiFetch<BroadcastJobStarted>(`/broadcasts/${id}/revoke`, { method: "POST" }),
    jobStatus: (jobId: string) =>
      apiFetch<BroadcastJob>(`/broadcasts/jobs/${jobId}`),
    segmentPreview: (payload: SegmentFilter, botId?: string) =>
      apiFetch<SegmentChatOut[]>(
        `/broadcasts/segment/preview${botId ? `?bot_id=${botId}` : ""}`,
        { method: "POST", body: payload },
      ),
  },

  region: {
    geoFacets: () => apiFetch<GeoFacetsOut>("/region/geo-facets"),
    updateChatGeo: (chatId: string, payload: {
      geo_city?: string | null; geo_municipality?: string | null;
      geo_district?: string | null; geo_address?: string | null;
      geo_uk_name?: string | null; groups?: string[];
    }) => apiFetch<{ ok: boolean; chat_id: string }>(`/region/chats/${chatId}/geo`, { method: "PUT", body: payload }),
    importRegistry: (csvText: string) =>
      apiFetch<RegistryImportOut>("/region/registry/import", { method: "POST", body: { csv_text: csvText } }),
    whitelist: {
      list: () => apiFetch<WhitelistMemberOut[]>("/region/whitelist"),
      create: (payload: {
        external_user_id: number; full_name?: string | null;
        phone?: string | null; role_title?: string | null; note?: string | null;
      }) => apiFetch<WhitelistMemberOut>("/region/whitelist", { method: "POST", body: payload }),
      remove: (id: string) =>
        apiFetch<void>(`/region/whitelist/${id}`, { method: "DELETE" }),
    },
    blacklist: {
      list: () => apiFetch<BlacklistEntryOut[]>("/region/blacklist"),
      create: (payload: {
        external_user_id: number; user_name?: string | null; reason?: string | null;
      }) => apiFetch<BlacklistEntryOut>("/region/blacklist", { method: "POST", body: payload }),
      remove: (id: string) =>
        apiFetch<void>(`/region/blacklist/${id}`, { method: "DELETE" }),
    },
    joinspam: {
      incidents: (status?: "open" | "resolved" | "dismissed") =>
        apiFetch<JoinSpamIncidentOut[]>(`/region/joinspam/incidents${status ? `?status=${status}` : ""}`),
      resolve: (id: string, action: "kicked" | "blacklisted" | "dismissed", note?: string) =>
        apiFetch<JoinSpamIncidentOut>(`/region/joinspam/incidents/${id}/resolve`, { method: "POST", body: { action, note } }),
      kick: (id: string) =>
        apiFetch<KickResultOut>(`/region/joinspam/incidents/${id}/kick`, { method: "POST" }),
    },
    members: {
      preview: (payload: { user_ids: number[]; target: MembersTarget }) =>
        apiFetch<{ chats_total: number; pairs: number; max_pairs: number }>(
          `/region/members/remove/preview`, { method: "POST", body: payload },
        ),
      start: (payload: { user_ids: number[]; block: boolean; target: MembersTarget }) =>
        apiFetch<{ job_id: string; total_pairs: number; chats_total: number }>(
          `/region/members/remove`, { method: "POST", body: payload },
        ),
      status: (jobId: string) =>
        apiFetch<MembersRemoveJob>(`/region/members/remove/${jobId}`),
    },
    ukReps: {
      list: (params?: { uk_name?: string; active?: boolean }) => {
        const qs = new URLSearchParams();
        if (params?.uk_name) qs.set("uk_name", params.uk_name);
        if (params?.active !== undefined) qs.set("active", String(params.active));
        const suffix = qs.toString() ? `?${qs}` : "";
        return apiFetch<UkRepOut[]>(`/region/uk-representatives${suffix}`);
      },
      create: (payload: {
        uk_name: string; external_user_id: number;
        full_name?: string | null; make_admin?: boolean; note?: string | null;
      }) => apiFetch<UkRepOut>("/region/uk-representatives", { method: "POST", body: payload }),
      update: (id: string, patch: Partial<{
        uk_name: string; full_name: string | null; make_admin: boolean; is_active: boolean; note: string | null;
      }>) => apiFetch<UkRepOut>(`/region/uk-representatives/${id}`, { method: "PATCH", body: patch }),
      remove: (id: string) =>
        apiFetch<void>(`/region/uk-representatives/${id}`, { method: "DELETE" }),
      importCsv: (csvText: string, mode: "merge" | "replace" = "merge") =>
        apiFetch<UkRepImportOut>("/region/uk-representatives/import", {
          method: "POST", body: { csv_text: csvText, mode },
        }),
      sync: (payload: { uk_names?: string[]; remove_deactivated?: boolean }) =>
        apiFetch<{ job_id: string; reps_total: number; chats_total: number }>(
          "/region/uk-representatives/sync", { method: "POST", body: payload },
        ),
      syncStatus: (jobId: string) =>
        apiFetch<UkRepSyncJob>(`/region/uk-representatives/sync/${jobId}`),
    },
    admins: {
      permissions: () => apiFetch<AdminsPermissionsOut>("/region/admins/permissions"),
      promote: (payload: {
        user_ids: number[]; preset?: string; permissions?: string[];
        revoke?: boolean; target: MembersTarget;
      }) => apiFetch<{ job_id: string; total_pairs: number; chats_total: number }>(
        "/region/admins/promote", { method: "POST", body: payload },
      ),
      jobStatus: (jobId: string) =>
        apiFetch<AdminsJob>(`/region/admins/jobs/${jobId}`),
    },
    joinRequests: {
      list: (status: "pending" | "approved" | "rejected" | "all" = "pending") =>
        apiFetch<JoinRequestOut[]>(`/region/join-requests?status=${status}`),
      approve: (id: string, payload: { chat_id?: string; note?: string }) =>
        apiFetch<JoinRequestOut>(`/region/join-requests/${id}/approve`, {
          method: "POST", body: payload,
        }),
      reject: (id: string, note?: string) =>
        apiFetch<JoinRequestOut>(`/region/join-requests/${id}/reject`, {
          method: "POST", body: { note: note || null },
        }),
    },
  },

  users: {
    list: () => apiFetch<UserOut[]>("/users"),
    create: (payload: { email: string; role: string; tenant_id?: string }) =>
      apiFetch<CreatedUserResponse>("/users", { method: "POST", body: payload }),
    update: (id: string, patch: { role?: string; is_active?: boolean }) =>
      apiFetch<UserOut>(`/users/${id}`, { method: "PUT", body: patch }),
    resetPassword: (id: string) =>
      apiFetch<ResetPasswordResponse>(`/users/${id}/reset-password`, { method: "POST" }),
  },

  tenants: {
    list: () => apiFetch<TenantOut[]>("/tenants"),
    create: (payload: TenantCreateIn) =>
      apiFetch<TenantOnboardResult>("/tenants", { method: "POST", body: payload }),
  },
  tenantMe: () => apiFetch<TenantProfileOut>("/tenants/me"),
  tenantPatchMe: (payload: TenantProfilePatch) =>
    apiFetch<TenantProfileOut>("/tenants/me", { method: "PATCH", body: payload }),

  audit: (params: { limit?: number; offset?: number; action?: string }) => {
    const qs = new URLSearchParams();
    if (params.limit !== undefined) qs.set("limit", String(params.limit));
    if (params.offset !== undefined) qs.set("offset", String(params.offset));
    if (params.action) qs.set("action", params.action);
    return apiFetch<{ items: AuditOut[]; total: number; limit: number; offset: number }>(
      `/audit?${qs}`,
    );
  },

  dictionary: {
    list: (params: { q?: string; limit?: number; offset?: number }) => {
      const qs = new URLSearchParams();
      if (params.q) qs.set("q", params.q);
      if (params.limit !== undefined) qs.set("limit", String(params.limit));
      if (params.offset !== undefined) qs.set("offset", String(params.offset));
      const s = qs.toString();
      return apiFetch<DictListResponse>(`/moderation/dictionary${s ? `?${s}` : ""}`);
    },
    add: (words: { word: string; severity: number }[]) =>
      apiFetch<ImportReport>("/moderation/dictionary", { method: "POST", body: { words } }),
    remove: (id: string) =>
      apiFetch<void>(`/moderation/dictionary/${id}`, { method: "DELETE" }),
    importCsv: (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return apiFetch<ImportReport>("/moderation/dictionary/import", { method: "POST", body: fd });
    },
    exportDownload: async () => {
      const res = (await apiFetch<Response>("/moderation/dictionary/export", { raw: true })) as Response;
      if (!res.ok) throw new ApiError(res.status, `Export failed: HTTP ${res.status}`);
      const blob = await res.blob();
      const cd = res.headers.get("content-disposition") || "";
      const m = cd.match(/filename="?([^"]+)"?/i);
      const filename = m?.[1] ?? `profanity_${new Date().toISOString().slice(0, 10)}.csv`;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url; a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      URL.revokeObjectURL(url);
    },
  },

  ai: {
    status: () => apiFetch<AiStatusOut>("/ai/status"),
    models: () => apiFetch<AiModelsOut>("/ai/models"),
    patchSettings: (payload: { enabled?: boolean; model?: string | null }) =>
      apiFetch<AiStatusOut>("/ai/settings", { method: "PATCH", body: payload }),
    metrics: (hours = 24) =>
      apiFetch<AiMetricsOut>(`/ai/metrics?period_hours=${hours}`),
    log: (limit = 20) =>
      apiFetch<AiLogOut>(`/ai/log?limit=${limit}`),
    faqList: () => apiFetch<FaqEntryOut[]>("/ai/faq"),
    faqCreate: (payload: FaqEntryIn) =>
      apiFetch<FaqEntryOut>("/ai/faq", { method: "POST", body: payload }),
    faqUpdate: (id: string, payload: FaqEntryIn) =>
      apiFetch<FaqEntryOut>(`/ai/faq/${id}`, { method: "PUT", body: payload }),
    faqDelete: (id: string) =>
      apiFetch<void>(`/ai/faq/${id}`, { method: "DELETE" }),
  },
};

// ── ИИ ────────────────────────────────────────────────────────────────────
export interface AiStatusOut {
  ollama_available: boolean;
  ollama_base_url: string;
  ollama_version: string | null;
  ollama_error: string | null;
  default_model: string;
  ai_enabled: boolean;
  tenant_model: string | null;
}

export interface AiModelOut {
  name: string;
  size_gb: number | null;
  family: string | null;
}

export interface AiModelsOut {
  available: boolean;
  error: string | null;
  models: AiModelOut[];
}

export interface AiMetricsOut {
  period_hours: number;
  total: number;
  fallback_count: number;
  avg_latency_ms: number | null;
  p95_latency_ms: number | null;
}

export interface AiLogItemOut {
  id: string;
  ts: string;
  source: string;
  external_user_id: number | null;
  question_text: string;
  answer_text: string;
  latency_ms: number;
  model: string;
  fallback: boolean;
}

export interface AiLogOut {
  items: AiLogItemOut[];
}

export interface FaqEntryOut {
  id: string;
  question: string;
  answer: string;
  tags: string[];
  // null = общая запись кабинета; иначе — своя у бота (юрлица).
  bot_id?: string | null;
  created_at: string;
  updated_at: string;
}

export interface FaqEntryIn {
  question: string;
  answer: string;
  tags: string[];
  bot_id?: string | null;
}

// ── Тенанты (онбординг УК) ────────────────────────────────────────────────
export interface TenantCounters {
  users: number;
  bots_active: number;
  chats: number;
}

export interface TenantOut {
  id: string;
  slug: string;
  name: string;
  timezone: string;
  description: string | null;
  created_at: string;
  counters: TenantCounters;
}

export interface TenantProfileOut {
  id: string;
  slug: string;
  name: string;
  timezone: string;
  description: string | null;
  welcome_intro: string | null;
  welcome_intro_effective: string;
  help_text: string | null;
  help_text_effective: string;
}

export interface TenantProfilePatch {
  description?: string | null;
  welcome_intro?: string | null;
  help_text?: string | null;
}

export interface TenantCreateIn {
  slug: string;
  name: string;
  timezone: string;
  description?: string | null;
  seed_moderation: boolean;
  seed_emergency: boolean;
  create_admin?: { email: string; role: "tenant_admin" | "operator" | "viewer" } | null;
}

export interface TenantOnboardResult {
  tenant: TenantOut;
  admin_user_id: string | null;
  admin_email: string | null;
  admin_temporary_password: string | null;
  seed_report: Record<string, number | boolean>;
}
