import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type ChatMemberOut, type ChatOut, type MuteOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { BlockUserDialog } from "@/components/BlockUserDialog";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

export default function Mutes() {
  const qc = useQueryClient();
  const toast = useToast();
  const [activeOnly, setActiveOnly] = useState(true);
  const [pending, setPending] = useState<MuteOut | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [blockTarget, setBlockTarget] = useState<MuteOut | null>(null);

  const q = useQuery({
    queryKey: ["mutes", activeOnly],
    queryFn: () => Api.mutes.list(activeOnly),
  });

  const pendingUnblock = useQuery({
    queryKey: ["unblock", "pending"],
    queryFn: () => Api.unblock.list("pending"),
    refetchInterval: 30_000,
  });
  const pendingMuteIds = useMemo(
    () => new Set(pendingUnblock.data?.map((u) => u.mute_state_id) ?? []),
    [pendingUnblock.data],
  );

  const releaseMut = useMutation({
    mutationFn: (m: MuteOut) => Api.mutes.release(m.chat_id, m.external_user_id, "Снят вручную через админ-консоль"),
    onSuccess: () => {
      toast({ title: "Блокировка снята", kind: "ok" });
      setPending(null);
      qc.invalidateQueries({ queryKey: ["mutes"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось снять", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <Topbar crumbs={["Модерация", "Блокировки"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Активные санкции"
          title="Блокировки"
          tagline="Участники чатов, которым временно запрещено писать. Сообщения от них автоматически удаляются ботом до окончания срока блокировки."
        />

        <div className="flex items-center gap-4 py-4 border-b border-line anim-fade-up d-1">
          <span className="font-mono text-11.5 text-ink-3">фильтр</span>
          <div className="flex">
            <button
              onClick={() => setActiveOnly(true)}
              className={cn("px-3 py-1.5 border border-line border-r-0 font-medium text-12.5 transition-colors",
                activeOnly ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
            >Только активные</button>
            <button
              onClick={() => setActiveOnly(false)}
              className={cn("px-3 py-1.5 border border-line font-medium text-12.5 transition-colors",
                !activeOnly ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
            >Все</button>
          </div>
          <span className="ml-auto font-mono text-11.5 text-ink-3">
            всего: <b className="text-ink-1 num">{q.data?.length ?? 0}</b>
          </span>
          <Restrict min="operator">
            <button
              onClick={() => setAddOpen(true)}
              className="px-3 py-1.5 border border-accent bg-accent text-paper font-medium text-12.5 hover:opacity-90"
            >
              + Заблокировать участника
            </button>
          </Restrict>
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[140px_70px_minmax(220px,1.5fr)_120px_120px_100px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>user_id</span>
            <span className="text-center">level</span>
            <span>истекает</span>
            <span className="text-center">всего нар.</span>
            <span className="text-center">за месяц</span>
            <span className="text-right" />
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Активных блокировок нет</h3>
              <p className="text-13.5 text-ink-3">Все участники пишут вежливо.</p>
            </div>
          ) : (
            q.data!.map((m) => (
              <MuteRow
                key={m.id}
                m={m}
                hasUnblockRequest={pendingMuteIds.has(m.id)}
                onRelease={() => setPending(m)}
                onKick={() => setBlockTarget(m)}
              />
            ))
          )}
        </div>
      </Page>

      <ConfirmDialog
        open={!!pending}
        onClose={() => setPending(null)}
        onConfirm={() => pending && releaseMut.mutate(pending)}
        title="Снять блокировку?"
        confirmLabel={releaseMut.isPending ? "Снимаю…" : "Снять"}
        body={
          <>
            Блокировка пользователя <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{pending?.external_user_id}</code>{" "}
            будет снята немедленно. Действие записывается в audit-лог.
          </>
        }
      />

      <ManualAddModal open={addOpen} onClose={() => setAddOpen(false)} />

      {blockTarget && (
        <BlockUserDialog
          open
          kickOnly
          onClose={() => setBlockTarget(null)}
          chatId={blockTarget.chat_id}
          userId={blockTarget.external_user_id}
        />
      )}
    </>
  );
}

const DURATIONS: { value: number | null; label: string }[] = [
  { value: 60, label: "1 час" },
  { value: 720, label: "12 часов" },
  { value: 10080, label: "7 суток" },
  { value: null, label: "Бессрочно" },
];

function ManualAddModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [chatId, setChatId] = useState("");
  const [userId, setUserId] = useState("");
  const [selected, setSelected] = useState<ChatMemberOut | null>(null);
  const [search, setSearch] = useState("");
  const [manualMode, setManualMode] = useState(false);
  const [duration, setDuration] = useState<number | null>(720);
  const [reason, setReason] = useState("");

  const chatsQ = useQuery({
    queryKey: ["chats", "active"],
    queryFn: () => Api.chats("active"),
    enabled: open,
  });
  const groupChats = (chatsQ.data ?? []).filter((c: ChatOut) => c.chat_type === "chat");

  // Состав выбранного чата из MAX — интерактивный подбор вместо ввода user_id вслепую
  const membersQ = useQuery({
    queryKey: ["chat-members", chatId],
    queryFn: () => Api.chatMembers(chatId),
    enabled: open && !!chatId && chatId !== "",
    staleTime: 60_000,
  });

  const filteredMembers = useMemo(() => {
    const items = membersQ.data?.items ?? [];
    const s = search.trim().toLowerCase();
    const list = !s
      ? items
      : items.filter((m) =>
          (m.name ?? "").toLowerCase().includes(s)
          || (m.username ?? "").toLowerCase().includes(s)
          || String(m.user_id).includes(s),
        );
    return list.slice(0, 30);
  }, [membersQ.data, search]);

  const membersFailed = membersQ.isError;
  const effectiveUserId = manualMode || membersFailed
    ? (/^\d+$/.test(userId.trim()) ? Number(userId.trim()) : null)
    : selected?.user_id ?? null;

  const applyMut = useMutation({
    mutationFn: () => Api.mutes.apply(chatId, effectiveUserId!, duration, reason || undefined),
    onSuccess: () => {
      toast({ title: "Участник заблокирован", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["mutes"] });
      setChatId(""); setUserId(""); setSelected(null); setSearch(""); setReason(""); setDuration(720);
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось заблокировать", body: e.message, kind: "danger" }),
  });

  const valid = !!chatId && effectiveUserId !== null;

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-1.5">
        Заблокировать участника вручную
      </h3>
      <p className="text-13.5 text-ink-2 leading-[1.55] mb-4">
        Для спама и рекламы, которые не ловятся словарём. Все сообщения участника
        в выбранном чате бот будет удалять автоматически, пока блокировка активна.
      </p>

      <div className="mb-4">
        <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">чат</span>
        <select
          value={chatId}
          onChange={(e) => { setChatId(e.target.value); setSelected(null); setSearch(""); }}
          className="mt-2 w-full h-[42px] px-3 border border-line bg-surface text-13.5 text-ink-1 focus:outline-none focus:border-accent"
        >
          <option value="">— выберите чат —</option>
          {groupChats.map((c) => (
            <option key={c.id} value={c.id}>
              {c.title || `чат ${c.external_chat_id}`}
            </option>
          ))}
        </select>
      </div>

      <div className="mb-4">
        <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">участник</span>

        {!chatId ? (
          <p className="mt-2 font-mono text-11.5 text-ink-4">сначала выберите чат</p>
        ) : membersFailed || manualMode ? (
          <>
            {membersFailed && (
              <p className="mt-2 text-12.5 text-warning">
                Не удалось загрузить состав чата (проверьте права бота) — введите user_id вручную.
              </p>
            )}
            <input
              value={userId}
              onChange={(e) => setUserId(e.target.value)}
              placeholder="user_id в MAX, например: 12345678 (виден в журнале «Нарушения»)"
              className="mt-2 w-full h-[42px] px-3 border border-line bg-surface text-13.5 text-ink-1 placeholder:text-ink-4 focus:outline-none focus:border-accent"
            />
            {!membersFailed && (
              <button
                onClick={() => setManualMode(false)}
                className="mt-1.5 font-mono text-11.5 text-ink-3 hover:text-accent"
              >
                ← вернуться к списку участников
              </button>
            )}
          </>
        ) : selected ? (
          <div className="mt-2 flex items-center gap-2 border border-accent bg-accent-soft px-3 py-2">
            <span className="text-13.5 text-ink-1">
              {selected.name || `user ${selected.user_id}`}
              {selected.username && <span className="font-mono text-11.5 text-ink-3"> @{selected.username}</span>}
              <span className="font-mono text-11.5 text-ink-3"> · id {selected.user_id}</span>
            </span>
            <button
              onClick={() => setSelected(null)}
              className="ml-auto font-mono text-13 text-ink-3 hover:text-danger"
              title="Сбросить выбор"
            >
              ✕
            </button>
          </div>
        ) : (
          <>
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={membersQ.isLoading ? "загружаю состав чата…" : "поиск: имя, @username или user_id"}
              disabled={membersQ.isLoading}
              className="mt-2 w-full h-[42px] px-3 border border-line bg-surface text-13.5 text-ink-1 placeholder:text-ink-4 focus:outline-none focus:border-accent disabled:opacity-50"
            />
            {membersQ.isLoading ? (
              <div className="py-6 text-center font-mono text-12 text-ink-3">загрузка…</div>
            ) : (
              <div className="mt-1 max-h-[220px] overflow-y-auto border border-line">
                {filteredMembers.length === 0 ? (
                  <div className="px-3 py-4 text-center font-mono text-12 text-ink-3">
                    никого не найдено{search ? ` по «${search}»` : ""}
                  </div>
                ) : (
                  filteredMembers.map((m) => (
                    <button
                      key={m.user_id}
                      onClick={() => setSelected(m)}
                      className="w-full flex items-center gap-2 px-3 py-2 text-left border-b border-line-soft last:border-b-0 hover:bg-surface2 transition-colors"
                    >
                      <span className="text-13 text-ink-1 truncate">{m.name || `user ${m.user_id}`}</span>
                      {m.username && <span className="font-mono text-11 text-ink-3 truncate">@{m.username}</span>}
                      {m.is_admin && <span className="font-mono text-10 px-1.5 py-px bg-accent-soft text-accent">админ</span>}
                      {m.is_bot && <span className="font-mono text-10 px-1.5 py-px bg-warning/20 text-warning">бот</span>}
                      <span className="ml-auto font-mono text-11 text-ink-3 num">{m.user_id}</span>
                    </button>
                  ))
                )}
              </div>
            )}
            <div className="mt-1.5 flex justify-between items-center">
              <span className="font-mono text-11 text-ink-4">
                {membersQ.data ? `участников: ${membersQ.data.total}` : ""}
              </span>
              <button
                onClick={() => setManualMode(true)}
                className="font-mono text-11.5 text-ink-3 hover:text-accent"
              >
                ввести user_id вручную →
              </button>
            </div>
          </>
        )}
      </div>

      <div className="mb-4">
        <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">срок блокировки</span>
        <div className="flex mt-2">
          {DURATIONS.map((d) => (
            <button
              key={d.label}
              onClick={() => setDuration(d.value)}
              className={cn(
                "px-3 py-1.5 border border-line border-r-0 last:border-r font-medium text-12.5 transition-colors",
                duration === d.value
                  ? "bg-accent border-accent text-paper"
                  : "bg-surface text-ink-2 hover:bg-surface2",
              )}
            >
              {d.label}
            </button>
          ))}
        </div>
        {duration === null && (
          <p className="mt-2 font-mono text-11.5 text-ink-3">
            бессрочная блокировка видна в списке как «∞ бессрочно»
          </p>
        )}
      </div>

      <div className="mb-5">
        <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">причина (необязательно)</span>
        <input
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="например: рекламная рассылка"
          className="mt-2 w-full h-[42px] px-3 border border-line bg-surface text-13.5 text-ink-1 placeholder:text-ink-4 focus:outline-none focus:border-accent"
        />
      </div>

      <div className="flex justify-end">
        <button
          onClick={onClose}
          className="px-4 h-[42px] border border-line bg-surface text-ink-2 font-medium text-13 hover:bg-surface2 hover:text-ink-1 hover:border-line-strong"
        >
          Отмена
        </button>
        <button
          onClick={() => applyMut.mutate()}
          disabled={!valid || applyMut.isPending}
          className="px-4 h-[42px] border border-accent bg-accent text-paper font-medium text-13 hover:opacity-90 disabled:opacity-50"
        >
          {applyMut.isPending ? "Блокирую…" : "Заблокировать"}
        </button>
      </div>
    </Modal>
  );
}

function MuteRow({
  m,
  hasUnblockRequest,
  onRelease,
  onKick,
}: {
  m: MuteOut;
  hasUnblockRequest: boolean;
  onRelease: () => void;
  onKick: () => void;
}) {
  const until = m.mute_until ? new Date(m.mute_until) : null;
  const now = Date.now();
  const remainingMs = until ? until.getTime() - now : 0;
  // Снятый мут: mute_until = null и level = 0; бессрочный — null + level > 0.
  const active = until ? remainingMs > 0 : m.level > 0;

  return (
    <div className="group grid grid-cols-[140px_70px_minmax(220px,1.5fr)_120px_120px_100px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="font-mono text-12.5 text-ink-1 num flex items-center gap-1.5">
        {m.external_user_id}
        {hasUnblockRequest && (
          <Link
            to="/moderation/unblock-requests"
            title="По этой блокировке есть заявка на разблокировку"
            className="inline-flex items-center font-mono text-10 px-1.5 py-0.5 bg-warn/10 text-warn rounded-sm hover:bg-warn/20"
          >
            ◐ заявка
          </Link>
        )}
      </span>
      <span className="text-center">
        <span className={cn(
          "inline-block font-mono text-11 font-medium px-2 py-px",
          m.level === 1 && "bg-accent-soft text-accent",
          m.level === 2 && "bg-warning/20 text-warning",
          m.level === 3 && "bg-danger-soft text-danger",
          m.level === 4 && "bg-danger text-paper",
        )}>{m.level}</span>
      </span>
      <span className="font-mono text-12.5 text-ink-2 num">
        {until ? (
          remainingMs > 0
            ? <>через <b className="text-ink-1">{humanMs(remainingMs)}</b> <span className="text-ink-3">· {until.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })}</span></>
            : <span className="text-ink-3">истёк</span>
        ) : m.level > 0 ? (
          <span className="text-danger">∞ бессрочно</span>
        ) : (
          <span className="text-ink-3">снято</span>
        )}
      </span>
      <span className="text-center font-mono text-12 text-ink-2 num">{m.lifetime_count}</span>
      <span className="text-center font-mono text-12 text-ink-2 num">{m.month_count}</span>
      <span className="text-right">
        {active && (
          <>
            <Restrict min="tenant_admin">
              <button
                onClick={onKick}
                className="opacity-0 group-hover:opacity-100 transition-opacity px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger"
                title="Полное исключение из чата через MAX (без права вернуться)"
              >
                исключить
              </button>
            </Restrict>
            <Restrict min="operator">
              <button
                onClick={onRelease}
                className="opacity-0 group-hover:opacity-100 transition-opacity px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger"
              >
                снять
              </button>
            </Restrict>
          </>
        )}
      </span>
    </div>
  );
}

function humanMs(ms: number): string {
  const min = Math.round(ms / 60_000);
  if (min < 60) return `${min} мин`;
  if (min < 1440) return `${Math.round((min / 60) * 10) / 10} ч`;
  return `${Math.round((min / 1440) * 10) / 10} сут`;
}
