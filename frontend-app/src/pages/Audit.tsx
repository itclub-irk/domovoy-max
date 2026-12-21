import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Api, type AuditOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { cn } from "@/lib/cn";

const PAGE_SIZE = 40;

export default function Audit() {
  const [page, setPage] = useState(1);
  const [actionFilter, setActionFilter] = useState("");
  const [debounced, setDebounced] = useState("");

  // Простой debounce
  useState(() => {
    const t = window.setTimeout(() => setDebounced(actionFilter), 250);
    return () => window.clearTimeout(t);
  });

  const q = useQuery({
    queryKey: ["audit", debounced, page],
    queryFn: () => Api.audit({
      limit: PAGE_SIZE,
      offset: (page - 1) * PAGE_SIZE,
      action: debounced || undefined,
    }),
    placeholderData: (p) => p,
  });

  const total = q.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const [expanded, setExpanded] = useState<string | null>(null);

  return (
    <>
      <Topbar crumbs={["Аудит-лог"]} />
      <Page>
        <PageHeading
          kicker="Платформа · Журнал действий"
          title="Аудит-лог"
          tagline="Каждое значимое действие в системе пишется сюда: сидинг, обновление политики, ручное снятие блокировки, отправка рассылки, импорт словаря. Используется для разбора инцидентов и compliance-отчётов."
        />

        <div className="flex items-center gap-4 py-4 border-b border-line anim-fade-up d-1">
          <span className="font-mono text-11.5 text-ink-3">action</span>
          <input
            value={actionFilter}
            onChange={(e) => { setActionFilter(e.target.value); setPage(1); setDebounced(e.target.value); }}
            placeholder="фильтр по точному action, напр. seed.moderation"
            className="flex-1 max-w-[320px] h-8 px-3 border border-line bg-surface text-13 text-ink-1 font-mono focus:border-accent focus:outline-none"
          />
          <span className="ml-auto font-mono text-11.5 text-ink-3">
            всего: <b className="text-ink-1 num">{total}</b>
          </span>
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[150px_minmax(220px,1.5fr)_minmax(120px,1fr)_120px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>когда</span>
            <span>action</span>
            <span>target</span>
            <span>actor</span>
          </div>

          {q.isLoading && !q.data ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.items.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Записей нет</h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                Сузьте фильтр или подождите — система пишет сюда при каждом значимом действии.
              </p>
            </div>
          ) : (
            q.data!.items.map((a) => (
              <Row key={a.id} a={a} expanded={expanded === a.id} onToggle={() => setExpanded(expanded === a.id ? null : a.id)} />
            ))
          )}
        </div>

        <Pagination page={page} pages={pages} total={total} pageSize={PAGE_SIZE} onChange={setPage} />
      </Page>
    </>
  );
}

const ACTION_LABELS: Record<string, { ru: string; color: string }> = {
  "mute.apply":             { ru: "автоблокировка",           color: "text-danger" },
  "mute.apply_manual":      { ru: "ручная блокировка",        color: "text-danger" },
  "member.kick":            { ru: "исключён из чата (MAX)",   color: "text-danger" },
  "mute.release":           { ru: "снятие блокировки",        color: "text-accent" },
  "violation.warn":         { ru: "предупреждение",           color: "text-warning" },
  "violation.recorded":     { ru: "нарушение зафиксировано",  color: "text-warning" },
  "broadcast.create":       { ru: "рассылка создана",         color: "text-ink-1" },
  "broadcast.cancel":       { ru: "рассылка отменена",        color: "text-ink-3" },
  "policy.update":          { ru: "политика изменена",        color: "text-ink-1" },
  "dictionary.add":         { ru: "словарь — добавление",     color: "text-ink-1" },
  "dictionary.remove":      { ru: "словарь — удаление",       color: "text-ink-3" },
  "dictionary.import":      { ru: "словарь — импорт CSV",     color: "text-ink-1" },
  "phishing.create":        { ru: "фишинг — добавлен",        color: "text-ink-1" },
  "phishing.update":        { ru: "фишинг — обновлён",        color: "text-ink-1" },
  "phishing.delete":        { ru: "фишинг — удалён",          color: "text-ink-3" },
  "whitelist.create":       { ru: "белый список — добавлен",  color: "text-accent" },
  "whitelist.delete":       { ru: "белый список — удалён",    color: "text-ink-3" },
  "user.create":            { ru: "пользователь создан",      color: "text-ink-1" },
  "user.update":            { ru: "пользователь изменён",     color: "text-ink-1" },
  "user.reset_password":    { ru: "сброс пароля",             color: "text-warning" },
  "tenant.create":          { ru: "тенант создан (УК подключена)", color: "text-accent" },
  "tenant.profile_update":  { ru: "профиль УК обновлён",          color: "text-ink-1" },
  "emergency.contact_update": { ru: "контакт служб обновлён", color: "text-ink-1" },
  "chat.approve":           { ru: "чат одобрен",               color: "text-accent" },
  "chat.disable":           { ru: "чат отключён",              color: "text-ink-3" },
  "unblock.request_create": { ru: "заявка на разблокировку",   color: "text-warning" },
  "unblock.approve":        { ru: "разблокировка одобрена",    color: "text-accent" },
  "unblock.reject":         { ru: "в разблокировке отказано",  color: "text-ink-3" },
  "bot.create":             { ru: "бот добавлен",               color: "text-accent" },
  "bot.update":             { ru: "бот изменён",                color: "text-ink-1" },
  "bot.token_rotate":       { ru: "смена токена бота",          color: "text-warning" },
  "bot.webhook_unsubscribe": { ru: "снята webhook-подписка бота", color: "text-warning" },
  "bot.disable":            { ru: "бот отключён",               color: "text-ink-3" },
  "bot.hard_delete":        { ru: "бот удалён НАВСЕГДА",       color: "text-danger" },
  "ai.query":               { ru: "запрос к ИИ",                color: "text-ink-3" },
  "ai.settings_update":     { ru: "настройки ИИ изменены",       color: "text-ink-1" },
  "faq.create":             { ru: "инструкция бота — добавлена",color: "text-accent" },
  "faq.update":             { ru: "инструкция бота — изменена", color: "text-ink-1" },
  "faq.delete":             { ru: "инструкция бота — удалена",  color: "text-ink-3" },
  "seed.moderation":        { ru: "сидинг модерации",         color: "text-ink-3" },
  "seed.emergency":         { ru: "сидинг экстренных",        color: "text-ink-3" },
  "seed.demo":             { ru: "сидинг организации",       color: "text-ink-3" },
  "chat.geo_update":        { ru: "гео-разметка чата изменена", color: "text-ink-1" },
  "geo.import":             { ru: "импорт реестра (гео)",      color: "text-accent" },
  "whitelist_member.create": { ru: "whitelist региона — добавлен", color: "text-accent" },
  "whitelist_member.delete": { ru: "whitelist региона — удалён", color: "text-ink-3" },
  "joinspam.incident_create": { ru: "антискам-инцидент",       color: "text-danger" },
  "joinspam.blacklist_join": { ru: "blacklist добавлен в чат", color: "text-danger" },
  "joinspam.blacklist_add": { ru: "blacklist — добавлен",      color: "text-danger" },
  "joinspam.blacklist_remove": { ru: "blacklist — удалён",     color: "text-ink-3" },
  "joinspam.incident_kicked": { ru: "инцидент — удалён из чатов", color: "text-danger" },
  "joinspam.incident_blacklisted": { ru: "инцидент — в blacklist", color: "text-danger" },
  "joinspam.incident_dismissed": { ru: "инцидент отклонён",    color: "text-ink-3" },
  "joinspam.kick_executed": { ru: "антискам — удаление выполнено", color: "text-danger" },
  "member.ban":             { ru: "бан за нарушения (авто)",   color: "text-danger" },
  "admins.promote":         { ru: "админ назначен",            color: "text-accent" },
  "admins.revoke":          { ru: "админ снят",                color: "text-ink-3" },
  "broadcast.edit":         { ru: "рассылка изменена",         color: "text-ink-1" },
  "broadcast.revoke":       { ru: "рассылка отозвана",         color: "text-warning" },
  "broadcast.reap":         { ru: "рассылка прервана (авто)",  color: "text-warning" },
  "members.remove":         { ru: "участники удалены из чатов", color: "text-danger" },
  "ukrep.create":           { ru: "представитель УК — добавлен", color: "text-accent" },
  "ukrep.update":           { ru: "представитель УК — изменён",  color: "text-ink-1" },
  "ukrep.delete":           { ru: "представитель УК — удалён",   color: "text-ink-3" },
  "ukrep.import":           { ru: "представитель УК — импорт CSV", color: "text-ink-1" },
  "ukrep.sync":             { ru: "представитель УК — синхронизация с чатами", color: "text-ink-1" },
  "joinreq.create":         { ru: "заявка на вступление — создана", color: "text-ink-1" },
  "joinreq.approve":        { ru: "заявка на вступление — одобрена", color: "text-accent" },
  "joinreq.reject":         { ru: "заявка на вступление — отклонена", color: "text-ink-3" },
  "emergency.contact_create": { ru: "контакт служб создан",    color: "text-accent" },
  "emergency.contact_delete": { ru: "контакт служб удалён",    color: "text-ink-3" },
  "emergency.topic_create": { ru: "тема экстренной связи создана", color: "text-accent" },
  "emergency.topic_update": { ru: "тема экстренной связи изменена", color: "text-ink-1" },
  "emergency.topic_delete": { ru: "тема экстренной связи удалена", color: "text-ink-3" },
  "emergency.trigger_create": { ru: "триггер экстренной связи создан", color: "text-accent" },
  "emergency.trigger_update": { ru: "триггер экстренной связи изменён", color: "text-ink-1" },
  "emergency.trigger_delete": { ru: "триггер экстренной связи удалён", color: "text-ink-3" },
  "phishing.violation":     { ru: "фишинг — нарушение удалено", color: "text-danger" },
};

function Row({ a, expanded, onToggle }: { a: AuditOut; expanded: boolean; onToggle: () => void }) {
  const d = new Date(a.ts);
  const payloadObj = (a.payload && typeof a.payload === "object" ? a.payload : null) as Record<string, unknown> | null;
  const hasPayload = payloadObj !== null && Object.keys(payloadObj).length > 0;
  const meta = ACTION_LABELS[a.action];
  const actorShort = a.actor_user_id ? a.actor_user_id.slice(0, 8) : "system";
  return (
    <>
      <div
        className={cn(
          "grid grid-cols-[150px_minmax(220px,1.5fr)_minmax(120px,1fr)_120px] gap-6 items-start px-1 py-3 border-b border-line-soft hover:bg-surface2 transition-colors",
          hasPayload ? "cursor-pointer" : "",
        )}
        onClick={hasPayload ? onToggle : undefined}
      >
        <span className="font-mono text-12 text-ink-2 num leading-[1.4]">
          {d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "medium" })}
        </span>
        <span className="flex flex-col gap-0.5 min-w-0">
          <span className="flex items-center gap-2">
            {hasPayload && <span className="text-ink-3 text-11">{expanded ? "▾" : "▸"}</span>}
            <span className={cn("text-13 font-medium", meta?.color ?? "text-ink-1")}>
              {meta?.ru ?? a.action}
            </span>
          </span>
          <span className="font-mono text-10.5 text-ink-3 pl-3.5">{a.action}</span>
        </span>
        <span className="font-mono text-12 text-ink-3 truncate">
          {a.target_type ? <span className="text-ink-4">{a.target_type}/</span> : null}
          {a.target_id ? <span title={a.target_id}>{a.target_id.slice(0, 12)}{a.target_id.length > 12 ? "…" : ""}</span> : "—"}
        </span>
        <span className="font-mono text-11 text-ink-3" title={a.actor_user_id ?? ""}>
          {a.actor_user_id
            ? <span><span className="text-ink-4">user </span>{actorShort}</span>
            : <span className="text-ink-4">system</span>}
        </span>
      </div>
      {expanded && hasPayload && (
        <pre className="bg-surface border-l-2 border-accent border-b border-line-soft px-4 py-3 text-11.5 font-mono text-ink-2 overflow-x-auto">
          {JSON.stringify(payloadObj, null, 2)}
        </pre>
      )}
    </>
  );
}

function Pagination({ page, pages, total, pageSize, onChange }: {
  page: number; pages: number; total: number; pageSize: number; onChange: (p: number) => void;
}) {
  const from = (page - 1) * pageSize + 1;
  const to = Math.min(page * pageSize, total);
  return (
    <div className="flex items-center justify-between mt-6 pt-4 font-mono text-12 text-ink-3">
      <div>
        показано <b className="text-ink-1 num">{String(from).padStart(3, "0")} — {String(to).padStart(3, "0")}</b>{" "}
        из <b className="text-ink-1 num">{total}</b>
      </div>
      <div className="flex items-center">
        <PagBtn disabled={page === 1} onClick={() => onChange(1)}>⟨⟨</PagBtn>
        <PagBtn disabled={page === 1} onClick={() => onChange(page - 1)} extra="border-l-0">⟨</PagBtn>
        <span className="px-4 font-medium text-ink-1 num">
          {String(page).padStart(2, "0")} / {String(pages).padStart(2, "0")}
        </span>
        <PagBtn disabled={page === pages} onClick={() => onChange(page + 1)}>⟩</PagBtn>
        <PagBtn disabled={page === pages} onClick={() => onChange(pages)} extra="border-l-0">⟩⟩</PagBtn>
      </div>
    </div>
  );
}

function PagBtn({ disabled, onClick, children, extra }: {
  disabled?: boolean; onClick: () => void; children: React.ReactNode; extra?: string;
}) {
  return (
    <button
      disabled={disabled}
      onClick={onClick}
      className={cn(
        "w-8 h-8 border border-line bg-surface grid place-items-center font-mono text-13 text-ink-2 transition-colors",
        "hover:bg-surface2 hover:text-ink-1 disabled:opacity-35 disabled:cursor-not-allowed disabled:hover:bg-surface disabled:hover:text-ink-2",
        extra,
      )}
    >
      {children}
    </button>
  );
}
