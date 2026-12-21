import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Api, type ViolationOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Restrict } from "@/components/Restrict";
import { BlockUserDialog } from "@/components/BlockUserDialog";
import { cn } from "@/lib/cn";

const PAGE_SIZE = 30;

export default function Violations() {
  const [page, setPage] = useState(1);
  const [kind, setKind] = useState<string | undefined>(undefined);
  const [blockTarget, setBlockTarget] = useState<ViolationOut | null>(null);

  const q = useQuery({
    queryKey: ["violations", kind, page],
    queryFn: () =>
      Api.violations.list({
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
        kind,
      }),
    placeholderData: (p) => p,
  });

  const total = q.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <>
      <Topbar crumbs={["Модерация", "Нарушения"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Журнал"
          title="Нарушения"
          tagline="История срабатываний модератора. Каждая запись — одно сообщение с матом или фишингом, прошедшее через бота. Идемпотентность гарантирована: повторная доставка webhook не создаёт дубликат."
        />

        {/* Фильтры */}
        <div className="flex items-center gap-4 py-4 border-b border-line mb-0 anim-fade-up d-1">
          <span className="font-mono text-11.5 text-ink-3">тип</span>
          <div className="flex">
            {[
              { v: undefined, l: "Все" },
              { v: "profanity", l: "Мат" },
              { v: "phishing", l: "Фишинг" },
              { v: "mixed", l: "Смешан." },
            ].map((opt) => (
              <button
                key={opt.l}
                onClick={() => { setKind(opt.v); setPage(1); }}
                className={cn(
                  "px-3 py-1.5 border border-line border-r-0 last:border-r font-medium text-12.5 transition-colors",
                  kind === opt.v ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2 hover:text-ink-1",
                )}
              >
                {opt.l}
              </button>
            ))}
          </div>
          <span className="ml-auto font-mono text-11.5 text-ink-3">
            всего: <b className="text-ink-1 num">{total}</b>
          </span>
        </div>

        {/* Таблица */}
        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[140px_minmax(140px,1fr)_minmax(200px,2fr)_70px_minmax(150px,1.2fr)_110px_90px] gap-5 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>когда</span>
            <span>автор</span>
            <span>текст сообщения</span>
            <span className="text-center">level</span>
            <span>matched</span>
            <span>действие</span>
            <span />
          </div>

          {q.isLoading && !q.data ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.items.length === 0 ? (
            <Empty />
          ) : (
            q.data!.items.map((v) => <Row key={v.id} v={v} onBlock={() => setBlockTarget(v)} />)
          )}
        </div>

        <Pagination page={page} pages={pages} total={total} pageSize={PAGE_SIZE} onChange={setPage} />
      </Page>

      {blockTarget && (
        <BlockUserDialog
          open
          onClose={() => setBlockTarget(null)}
          chatId={blockTarget.chat_id}
          userId={blockTarget.external_user_id}
          userLabel={
            blockTarget.author_name ??
            (blockTarget.author_username ? `@${blockTarget.author_username}` : null)
          }
        />
      )}
    </>
  );
}

const TEXT_TRUNCATE = 110;

function Row({ v, onBlock }: { v: ViolationOut; onBlock: () => void }) {
  const d = new Date(v.ts);
  const [expanded, setExpanded] = useState(false);
  const text = v.message_text ?? "";
  const isLong = text.length > TEXT_TRUNCATE;
  const matchedLower = (v.matched || []).map((m) => m.toLowerCase());
  const colorClass =
    v.kind === "phishing" ? "bg-danger-soft text-danger" : "bg-warning/25 text-ink-1";
  return (
    <div
      className={cn(
        "group grid grid-cols-[140px_minmax(140px,1fr)_minmax(200px,2fr)_70px_minmax(150px,1.2fr)_110px_90px] gap-5 items-start px-1 py-3 border-b border-line-soft hover:bg-surface2 transition-colors",
        isLong ? "cursor-pointer" : "",
      )}
      onClick={isLong ? () => setExpanded((e) => !e) : undefined}
    >
      <span className="font-mono text-12 text-ink-2 num leading-[1.5]">
        {d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })}
      </span>
      <AuthorCell name={v.author_name} username={v.author_username} userId={v.external_user_id} />
      <MessageCell text={text} matched={matchedLower} expanded={expanded} isLong={isLong} highlight={colorClass} />
      <span className="text-center pt-0.5">
        <LevelBadge level={v.level} />
      </span>
      <span className="flex flex-wrap gap-1.5 pt-0.5">
        {v.matched.map((w, i) => (
          <span key={i} className="font-mono text-11.5 text-ink-2 bg-surface2 px-2 py-px">{w}</span>
        ))}
      </span>
      <span className="font-mono text-12 text-ink-2 pt-0.5">{actionLabel(v.action_taken)}</span>
      <span className="text-right pt-0.5">
        <Restrict min="operator">
          <button
            onClick={(e) => { e.stopPropagation(); onBlock(); }}
            className="opacity-0 group-hover:opacity-100 transition-opacity px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger"
          >
            блокировать
          </button>
        </Restrict>
      </span>
    </div>
  );
}

function AuthorCell({ name, username, userId }: { name: string | null; username: string | null; userId: number }) {
  if (!name && !username) {
    return (
      <span className="font-mono text-12 text-ink-3 num" title={`user_id: ${userId}`}>
        user {userId}
      </span>
    );
  }
  return (
    <div className="flex flex-col gap-0 min-w-0" title={`user_id: ${userId}`}>
      <span className="text-13 text-ink-1 truncate">{name || `user ${userId}`}</span>
      {username && <span className="font-mono text-10.5 text-ink-3 truncate">@{username}</span>}
    </div>
  );
}

function MessageCell({
  text, matched, expanded, isLong, highlight,
}: { text: string; matched: string[]; expanded: boolean; isLong: boolean; highlight: string }) {
  if (!text) {
    return <span className="font-mono text-11 text-ink-4 italic">(текст не сохранён)</span>;
  }
  const visible = isLong && !expanded ? text.slice(0, TEXT_TRUNCATE) + "…" : text;
  return (
    <div className="flex flex-col gap-0.5 min-w-0">
      <div className={cn("text-13 text-ink-1 leading-[1.45]", expanded ? "whitespace-pre-wrap" : "")}>
        {renderHighlighted(visible, matched, highlight)}
      </div>
      {isLong && (
        <span className="font-mono text-10.5 text-ink-3 hover:text-ink-1 transition-colors">
          {expanded ? "▴ свернуть" : "▾ раскрыть полностью"}
        </span>
      )}
    </div>
  );
}

function renderHighlighted(text: string, matched: string[], highlight: string) {
  if (!matched.length) return text;
  const re = new RegExp("(" + matched.map(escapeRegex).join("|") + ")", "ig");
  const parts = text.split(re);
  return parts.map((part, i) =>
    matched.includes(part.toLowerCase())
      ? <mark key={i} className={cn("px-0.5 rounded-sm", highlight)}>{part}</mark>
      : <span key={i}>{part}</span>,
  );
}

function escapeRegex(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function LevelBadge({ level }: { level: number | null }) {
  if (level == null) return <span className="font-mono text-11 text-ink-4">—</span>;
  const colors: Record<number, string> = {
    1: "bg-accent-soft text-accent",
    2: "bg-warning/20 text-warning",
    3: "bg-danger-soft text-danger",
    4: "bg-danger text-paper",
  };
  return (
    <span className={cn("inline-block font-mono text-11 font-medium px-2 py-px", colors[level] ?? "bg-line text-ink-2")}>
      {level}
    </span>
  );
}

function actionLabel(a: string | null): string {
  if (!a) return "—";
  if (a === "warn") return "предупреждение";
  if (a === "whitelisted") return "пропущено (в белом списке)";
  if (a === "shadow") return "режим наблюдения";
  if (a === "mute_inf") return "блокировка без срока";
  const m = a.match(/^mute_(\d+)m$/);
  if (m) {
    const min = Number(m[1]);
    if (min < 60) return `блокировка ${min} мин`;
    if (min < 1440) return `блокировка ${Math.round(min / 60)} ч`;
    return `блокировка ${Math.round(min / 1440)} сут`;
  }
  return a;
}

function Empty() {
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5 tracking-[0.04em]">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">Нарушений нет</h3>
      <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
        Это хорошо. Организация ведёт себя цивилизованно — или бот ещё не подключён к чату.
      </p>
    </div>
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
