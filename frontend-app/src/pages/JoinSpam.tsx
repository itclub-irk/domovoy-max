import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type JoinSpamIncidentOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

type StatusTab = "open" | "resolved" | "dismissed";

const TABS: { key: StatusTab; label: string }[] = [
  { key: "open", label: "Открытые" },
  { key: "resolved", label: "Решённые" },
  { key: "dismissed", label: "Отклонённые" },
];

export default function JoinSpam() {
  const [tab, setTab] = useState<StatusTab>("open");
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({
    queryKey: ["joinspam", "incidents", tab],
    queryFn: () => Api.region.joinspam.incidents(tab),
    // Открытые инциденты — горячие: обновляем чаще, как заявки на разблок.
    refetchInterval: tab === "open" ? 30000 : false,
  });

  const resolveMut = useMutation({
    mutationFn: ({ id, action, note }: {
      id: string; action: "kicked" | "blacklisted" | "dismissed"; note?: string;
    }) => Api.region.joinspam.resolve(id, action, note),
    onSuccess: (_d, vars) => {
      toast({
        title: vars.action === "blacklisted"
          ? "Занесён в blacklist"
          : vars.action === "dismissed" ? "Инцидент отклонён" : "Инцидент закрыт",
        kind: "ok",
      });
      qc.invalidateQueries({ queryKey: ["joinspam"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  const [kickTarget, setKickTarget] = useState<JoinSpamIncidentOut | null>(null);
  const kickMut = useMutation({
    mutationFn: (id: string) => Api.region.joinspam.kick(id),
    onSuccess: (r) => {
      toast({
        title: "Участник удалён",
        body: r.failed.length
          ? `Удалён из ${r.kicked_from} чатов, ошибок: ${r.failed.length} — см. аудит`
          : `Удалён из ${r.kicked_from} чатов`,
        kind: "ok",
      });
      setKickTarget(null);
      qc.invalidateQueries({ queryKey: ["joinspam"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось удалить", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <Topbar crumbs={["Служба ЖКХ", "Антискам-инциденты"]} />
      <Page>
        <PageHeading
          kicker="Антискам · Массовые добавления"
          title="Антискам-инциденты"
          tagline={
            <>
              Детектор следит за событиями <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">user_added</code>:
              считает окно и по добавляемому пользователю («один человек во много чатов»), и по
              приглашающему (<code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">inviter_id</code> — скамер массово добавляет жертв/ботов).
              Доверенные лица из регионального whitelist исключаются. По умолчанию действие ручное:
              оператор решает — удалить из чатов, занести в blacklist или отклонить.
            </>
          }
        />

        <div className="anim-fade-up d-1 flex gap-1 border-b border-line mb-2">
          {TABS.map((t) => (
            <button
              key={t.key}
              onClick={() => setTab(t.key)}
              className={cn(
                "px-3 py-2 text-13 font-mono tracking-[0.02em] border-b-2 -mb-px transition-colors",
                tab === t.key
                  ? "border-accent text-ink-1"
                  : "border-transparent text-ink-3 hover:text-ink-2",
              )}
            >
              {t.label}
            </button>
          ))}
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[140px_minmax(160px,1.2fr)_90px_minmax(200px,2fr)_minmax(180px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>создан</span>
            <span>пользователь</span>
            <span>чатов</span>
            <span>снимок чатов</span>
            <span className="text-right">действия</span>
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : (q.data?.length ?? 0) === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">
                {tab === "open" ? "Инцидентов нет" : "Записей нет"}
              </h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                Детектор массовых добавлений работает в фоне и создаёт инцидент при аномалии.
              </p>
            </div>
          ) : (
            q.data!.map((i) => (
              <Row
                key={i.id}
                i={i}
                onKick={() => setKickTarget(i)}
                onAction={(action) => resolveMut.mutate({ id: i.id, action })}
                actionBusy={resolveMut.isPending}
              />
            ))
          )}
        </div>
      </Page>

      <ConfirmDialog
        open={!!kickTarget}
        onClose={() => setKickTarget(null)}
        onConfirm={() => kickTarget && kickMut.mutate(kickTarget.id)}
        title="Удалить участника из чатов?"
        confirmLabel={kickMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Пользователь <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{kickTarget?.external_user_id}</code>{" "}
            будет удалён из {kickTarget?.chats_count} чатов снимка (kick без бана).
            Инцидент закроется действием «kicked».
          </>
        }
      />
    </>
  );
}

function Row({
  i,
  onKick,
  onAction,
  actionBusy,
}: {
  i: JoinSpamIncidentOut;
  onKick: () => void;
  onAction: (action: "kicked" | "blacklisted" | "dismissed") => void;
  actionBusy: boolean;
}) {
  const d = new Date(i.created_at);
  const chatsPreview = (i.chat_ids || [])
    .map((c) => c.title || String(c.external_chat_id))
    .slice(0, 4)
    .join(" · ");
  const rest = Math.max(0, (i.chat_ids || []).length - 4);
  const open = i.status === "open";

  return (
    <div className="group grid grid-cols-[140px_minmax(160px,1.2fr)_90px_minmax(200px,2fr)_minmax(180px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="font-mono text-12 text-ink-2 num">
        {d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })}
      </span>
      <span>
        <span className="text-13 text-ink-1">{i.user_name || "—"}</span>
        <span className="block font-mono text-11 text-ink-3 num">{i.external_user_id}</span>
        <span className={cn(
          "inline-block mt-0.5 font-mono text-10 px-1.5 py-px rounded-sm",
          i.subject_kind === "inviter" ? "bg-danger/10 text-danger" : "bg-surface2 text-ink-3",
        )}>
          {i.subject_kind === "inviter" ? "приглашающий" : "добавлен"}
        </span>
        {i.subject_kind === "added_user" && i.inviter_id && (
          <span className="block font-mono text-10 text-ink-4">добавил: {i.inviter_id}</span>
        )}
      </span>
      <span className="font-mono text-12 text-danger num">{i.chats_count}</span>
      <span className="text-12 text-ink-3 truncate" title={(i.chat_ids || []).map((c) => c.title || String(c.external_chat_id)).join(", ")}>
        {chatsPreview}{rest > 0 ? ` · +${rest}` : ""}
        <span className="block font-mono text-10 text-ink-4">окно {i.window_minutes} мин</span>
        {!open && (
          <span className="block font-mono text-10 text-ink-4">
            {i.action_taken === "blacklisted" ? "→ blacklist" : i.action_taken === "kicked" ? "→ удалён из чатов" : "→ отклонён"}
          </span>
        )}
      </span>
      <span className="flex items-center justify-end gap-2">
        {open && (
          <Restrict min="operator">
            <button
              onClick={onKick}
              disabled={actionBusy}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-danger hover:text-paper hover:border-danger disabled:opacity-40 transition-colors"
              title="Удалить из всех чатов снимка (kick без бана)"
            >
              удалить
            </button>
            <button
              onClick={() => onAction("blacklisted")}
              disabled={actionBusy}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-accent hover:text-paper hover:border-accent disabled:opacity-40 transition-colors"
              title="Занести в blacklist — при повторном добавлении будет алерт"
            >
              blacklist
            </button>
            <button
              onClick={() => onAction("dismissed")}
              disabled={actionBusy}
              className="font-mono text-11 px-2.5 py-1 border border-line rounded-sm hover:bg-surface2 disabled:opacity-40 transition-colors"
              title="Отклонить — законное добавление"
            >
              отклонить
            </button>
          </Restrict>
        )}
      </span>
    </div>
  );
}
