import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, ApiError, type UnblockRequestOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Restrict } from "@/components/Restrict";
import { useCanOperate } from "@/lib/rbac";
import { cn } from "@/lib/cn";

type StatusFilter = "pending" | "approved" | "rejected" | "all";

const TABS: { key: StatusFilter; label: string }[] = [
  { key: "pending", label: "Ожидают" },
  { key: "approved", label: "Одобрены" },
  { key: "rejected", label: "Отклонены" },
  { key: "all", label: "Все" },
];

export default function UnblockRequests() {
  const [tab, setTab] = useState<StatusFilter>("pending");
  const q = useQuery({
    queryKey: ["unblock", tab],
    queryFn: () => Api.unblock.list(tab),
  });

  // На фоне грузим pending всегда — для счётчика в шапке
  const pending = useQuery({
    queryKey: ["unblock", "pending"],
    queryFn: () => Api.unblock.list("pending"),
    refetchInterval: 30_000,
  });

  return (
    <>
      <Topbar crumbs={["Модерация", "Заявки на разблокировку"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Запросы от участников через ЛС бота"
          title="Заявки на разблокировку"
          tagline="Заблокированные в чатах УК участники могут попросить разблокировку в личном диалоге с ботом фразой «разблок» / «сними блокировку». Заявка появляется здесь — администратор УК принимает решение. При одобрении блокировка снимается, при отказе — статус и причина уходят участнику в личку."
        />

        {/* Tabs */}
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
              {t.key === "pending" && pending.data && pending.data.length > 0 && (
                <span className="ml-1.5 text-warn num">{pending.data.length}</span>
              )}
            </button>
          ))}
        </div>

        <div className="anim-fade-up d-2 space-y-2">
          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : (q.data?.length ?? 0) === 0 ? (
            <Empty tab={tab} />
          ) : (
            q.data!.map((r) => <RequestCard key={r.id} r={r} />)
          )}
        </div>
      </Page>
    </>
  );
}

function RequestCard({ r }: { r: UnblockRequestOut }) {
  const qc = useQueryClient();
  const canOperate = useCanOperate();
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [showMessage, setShowMessage] = useState(false);

  const approve = useMutation({
    mutationFn: (note: string | undefined) => Api.unblock.approve(r.id, note),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["unblock"] }),
    onError: (e: unknown) =>
      setErr(e instanceof ApiError ? e.message : "Не удалось одобрить"),
    onSettled: () => setBusy(null),
  });
  const reject = useMutation({
    mutationFn: (note: string | undefined) => Api.unblock.reject(r.id, note),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["unblock"] }),
    onError: (e: unknown) =>
      setErr(e instanceof ApiError ? e.message : "Не удалось отклонить"),
    onSettled: () => setBusy(null),
  });

  const onApprove = () => {
    setErr(null);
    const note = prompt(
      "Комментарий для жильца (отправится в ЛС, можно пусто):",
      "",
    );
    if (note === null) return; // отмена
    setBusy("approve");
    approve.mutate(note.trim() || undefined);
  };
  const onReject = () => {
    setErr(null);
    const note = prompt("Причина отказа (отправится в ЛС, можно пусто):", "");
    if (note === null) return;
    setBusy("reject");
    reject.mutate(note.trim() || undefined);
  };

  const dt = new Date(r.created_at);
  const decidedDt = r.decided_at ? new Date(r.decided_at) : null;
  const muteUntilDt = r.mute_until ? new Date(r.mute_until) : null;

  const userLabel = r.requester_name
    ? r.requester_username
      ? `${r.requester_name} (@${r.requester_username})`
      : r.requester_name
    : r.requester_username
    ? `@${r.requester_username}`
    : `user #${r.external_user_id}`;

  return (
    <div className="border border-line-soft rounded bg-surface p-4 flex flex-col gap-3 hover:border-line transition-colors">
      <div className="flex items-baseline justify-between gap-3">
        <div className="flex items-baseline gap-2 flex-wrap">
          <span className="text-14 text-ink-1 font-medium">{userLabel}</span>
          <span className="font-mono text-11 text-ink-3 num">id {r.external_user_id}</span>
          <StatusBadge status={r.status} />
        </div>
        <span className="font-mono text-11 text-ink-3 whitespace-nowrap">
          {fmtDateTime(dt)}
        </span>
      </div>

      <div className="text-13 text-ink-2">
        Чат:{" "}
        <span className="text-ink-1">
          {r.chat_title || "(без названия)"}
          {r.external_chat_id !== null && (
            <span className="ml-1.5 font-mono text-11 text-ink-3 num">
              · {r.external_chat_id}
            </span>
          )}
        </span>
        <span className="mx-2 text-ink-4">·</span>
        Блокировка:{" "}
        <span className="text-ink-1">
          уровень {r.level ?? "?"}
          {muteUntilDt ? ` до ${fmtDateTime(muteUntilDt)}` : " (без срока)"}
        </span>
      </div>

      {r.last_violation_matched && r.last_violation_matched.length > 0 && (
        <div className="text-12 text-ink-3">
          Последнее нарушение:{" "}
          {r.last_violation_matched.map((w) => (
            <span
              key={w}
              className="inline-block ml-1 px-1.5 py-0.5 bg-warn/10 text-warn rounded-sm font-mono text-11"
            >
              {w}
            </span>
          ))}
        </div>
      )}

      {r.last_violation_message && (
        <details className="text-12">
          <summary className="cursor-pointer text-ink-3 hover:text-ink-2 select-none">
            текст удалённого сообщения
          </summary>
          <pre className="mt-1.5 p-2 bg-surface2 rounded-sm font-sans whitespace-pre-wrap text-ink-2">
            {r.last_violation_message}
          </pre>
        </details>
      )}

      {r.message_text && (
        <div className="text-13 text-ink-2">
          <span className="text-ink-3">Обращение жильца: </span>
          {showMessage || r.message_text.length <= 200 ? (
            <span>
              «{r.message_text}»
              {r.message_text.length > 200 && (
                <button
                  className="ml-1 text-ink-3 hover:text-ink-2 underline-offset-2 hover:underline"
                  onClick={() => setShowMessage(false)}
                >
                  свернуть
                </button>
              )}
            </span>
          ) : (
            <span>
              «{r.message_text.slice(0, 200)}…»
              <button
                className="ml-1 text-ink-3 hover:text-ink-2 underline-offset-2 hover:underline"
                onClick={() => setShowMessage(true)}
              >
                развернуть
              </button>
            </span>
          )}
        </div>
      )}

      {r.status !== "pending" && (
        <div className="text-12 text-ink-3 pt-2 border-t border-line-soft">
          Решение принято{decidedDt ? ` ${fmtDateTime(decidedDt)}` : ""}
          {r.decision_note && <>: «{r.decision_note}»</>}
        </div>
      )}

      {r.status === "pending" && (
        <div className="flex items-center justify-end gap-2 pt-1 border-t border-line-soft min-h-[36px]">
          {err && (
            <span className="text-11 text-danger truncate" title={err}>
              {err}
            </span>
          )}
          <Restrict min="operator">
            <button
              onClick={onApprove}
              disabled={busy !== null || !canOperate}
              className="font-mono text-11 px-3 py-1.5 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {busy === "approve" ? "…" : "✓ Одобрить"}
            </button>
            <button
              onClick={onReject}
              disabled={busy !== null || !canOperate}
              className="font-mono text-11 px-3 py-1.5 border border-line text-ink-2 rounded-sm hover:bg-surface2 hover:border-ink-3 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
            >
              {busy === "reject" ? "…" : "✕ Отклонить"}
            </button>
          </Restrict>
        </div>
      )}
    </div>
  );
}

function StatusBadge({ status }: { status: UnblockRequestOut["status"] }) {
  if (status === "pending") {
    return <span className="font-mono text-11 text-warn">◐ ждёт</span>;
  }
  if (status === "approved") {
    return <span className="font-mono text-11 text-accent">● одобрена</span>;
  }
  if (status === "rejected") {
    return <span className="font-mono text-11 text-ink-4">○ отклонена</span>;
  }
  return null;
}

function Empty({ tab }: { tab: StatusFilter }) {
  const msg =
    tab === "pending"
      ? "Нет заявок, ожидающих решения."
      : tab === "approved"
      ? "Нет одобренных заявок."
      : tab === "rejected"
      ? "Нет отклонённых заявок."
      : "Заявок пока нет.";
  return (
    <div className="py-16 text-center border border-dashed border-line-soft rounded">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">{msg}</h3>
      <p className="text-13.5 text-ink-3 max-w-[48ch] mx-auto">
        Заявки приходят, когда заблокированный участник пишет боту в личку
        «разблок» / «сними блокировку» / «unmute».
      </p>
    </div>
  );
}

function fmtDateTime(d: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(
    d.getMinutes(),
  )}`;
}
