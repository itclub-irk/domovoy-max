import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type BroadcastJob, type BroadcastJobStarted, type BroadcastListItem, type SegmentChatOut, type SegmentFilter } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Modal, ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

// Статусы, где рассылка уже разослана и её можно править/отозвать постфактум
const EDITABLE_STATUSES = ["sent", "edited", "partially_failed"];

export default function Broadcasts() {
  const qc = useQueryClient();
  const toast = useToast();
  const [addOpen, setAddOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<BroadcastListItem | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<BroadcastListItem | null>(null);
  // Активный фоновый job правки/отзыва: править/отзывать тысячу чатов
  // синхронно нельзя — бэкенд отдаёт job_id, страница поллит прогресс.
  const [job, setJob] = useState<{ id: string; action: "edit" | "revoke" } | null>(null);

  const q = useQuery({
    queryKey: ["broadcasts"],
    queryFn: () => Api.broadcasts.list({ limit: 50, offset: 0 }),
  });

  const cancelMut = useMutation({
    mutationFn: (id: string) => Api.broadcasts.cancel(id),
    onSuccess: () => {
      toast({ title: "Отменено", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["broadcasts"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось отменить", body: e.message, kind: "danger" }),
  });

  const startJob = (meta: BroadcastJobStarted) => {
    setJob({ id: meta.job_id, action: meta.action });
    toast({
      title: meta.action === "edit" ? "Правка запущена" : "Отзыв запущен",
      body: meta.deliveries_total
        ? `доставок: ${meta.deliveries_total}, рассылок: ${meta.broadcasts_total}`
        : "правок нет — задача завершится сразу",
      kind: "ok",
    });
  };

  const finishJob = (j: BroadcastJob) => {
    qc.invalidateQueries({ queryKey: ["broadcasts"] });
    const action = j.action === "edit" ? "Правка" : "Отзыв";
    if (j.status === "failed") {
      toast({ title: `${action}: задача не выполнена`, body: j.error ?? "см. аудит", kind: "danger" });
      return;
    }
    toast({
      title: j.action === "edit" ? "Текст обновлён" : "Рассылка отозвана",
      body: j.failed
        ? `обработано ${j.processed}, ошибок ${j.failed}`
        : `обработано ${j.processed} из ${j.deliveries_total}`,
      kind: j.failed ? "info" : "ok",
    });
  };

  const revokeMut = useMutation({
    mutationFn: (id: string) => Api.broadcasts.revoke(id),
    onSuccess: (meta) => {
      setRevokeTarget(null);
      startJob(meta);
    },
    onError: (e: Error) => toast({ title: "Не удалось отозвать", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <Topbar crumbs={["Рассылки"]} />
      <Page>
        <PageHeading
          kicker="Коммуникация · Участники"
          title="Рассылки"
          tagline="Отправка информационных сообщений в чаты, где состоит бот. Поддерживаются мгновенные, в один чат и во все чаты бота. Отложенные — указываете дату/время в часовом поясе организации. Разосланную рассылку можно отредактировать или отозвать — сообщения обновятся/удалятся во всех чатах."
          aside={
            <Restrict min="operator">
              <Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>Новая рассылка</Button>
            </Restrict>
          }
        />

        {job && (
          <BroadcastJobProgress
            key={job.id}
            job={job}
            onFinished={finishJob}
            onClose={() => setJob(null)}
          />
        )}

        <div className="anim-fade-up d-1">
          <div className="grid grid-cols-[140px_120px_minmax(200px,2.5fr)_100px_120px_150px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>создана</span>
            <span>тип</span>
            <span>текст</span>
            <span className="text-center">чатов</span>
            <span>статус</span>
            <span />
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.items.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Рассылок ещё нет</h3>
              <p className="text-13.5 text-ink-3">Создайте первую через кнопку <em>Новая рассылка</em>.</p>
            </div>
          ) : (
            q.data!.items.map((b) => (
              <Row
                key={b.id}
                b={b}
                onCancel={() => cancelMut.mutate(b.id)}
                canCancel={b.status === "queued" && !!b.scheduled_at}
                onEdit={() => setEditTarget(b)}
                onRevoke={() => setRevokeTarget(b)}
              />
            ))
          )}
        </div>
      </Page>

      <NewBroadcastModal open={addOpen} onClose={() => setAddOpen(false)} />
      <EditBroadcastModal target={editTarget} onClose={() => setEditTarget(null)} onStarted={startJob} />

      <ConfirmDialog
        open={!!revokeTarget}
        onClose={() => setRevokeTarget(null)}
        onConfirm={() => revokeTarget && revokeMut.mutate(revokeTarget.id)}
        title="Отозвать рассылку?"
        confirmLabel={revokeMut.isPending ? "Удаляю…" : "Отозвать"}
        body={
          <>
            Сообщение «<span className="text-ink-1">{revokeTarget?.text_preview}</span>»
            будет удалено во всех {revokeTarget?.targets_total} чатах, куда дошло.
            Действие необратимо.
          </>
        }
      />
    </>
  );
}

function Row({ b, onCancel, canCancel, onEdit, onRevoke }: {
  b: BroadcastListItem; onCancel: () => void; canCancel: boolean;
  onEdit: () => void; onRevoke: () => void;
}) {
  const d = new Date(b.created_at);
  const sched = b.scheduled_at ? new Date(b.scheduled_at) : null;
  const editable = EDITABLE_STATUSES.includes(b.status);
  return (
    <div className="group grid grid-cols-[140px_120px_minmax(200px,2.5fr)_100px_120px_150px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="font-mono text-12 text-ink-2 num">
        {d.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })}
      </span>
      <span className="font-mono text-12 text-ink-2">
        {b.kind === "all_chats" ? "во все" : b.kind === "multi_chat" ? "несколько" : "один чат"}
        {b.children_total > 0 && (
          <span className="text-ink-3" title="Fan-out: по рассылке на каждого бота">
            {" "}· {b.children_total} бот{b.children_total > 1 ? "а" : ""}
          </span>
        )}
      </span>
      <span className="text-13 text-ink-1 truncate" title={b.text_preview}>
        {sched && <span className="font-mono text-11 text-warning mr-2">⏰ {sched.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })}</span>}
        {b.text_preview}
      </span>
      <span className="text-center font-mono text-12 text-ink-2 num">{b.targets_total}</span>
      <span><StatusBadge status={b.status} /></span>
      <span className="text-right whitespace-nowrap">
        <Restrict min="operator">
          {canCancel && (
            <button onClick={onCancel} className="opacity-0 group-hover:opacity-100 transition-opacity font-mono text-12 text-ink-3 hover:text-danger px-2 py-1">
              отменить
            </button>
          )}
          {editable && (
            <>
              <button onClick={onEdit} className="opacity-0 group-hover:opacity-100 transition-opacity font-mono text-12 text-ink-3 hover:text-accent px-2 py-1" title="Заменить текст во всех чатах">
                править
              </button>
              <button onClick={onRevoke} className="opacity-0 group-hover:opacity-100 transition-opacity font-mono text-12 text-ink-3 hover:text-danger px-2 py-1" title="Удалить сообщение во всех чатах">
                отозвать
              </button>
            </>
          )}
        </Restrict>
      </span>
    </div>
  );
}

function StatusBadge({ status }: { status: string }) {
  const map: Record<string, [string, string]> = {
    sent:               ["bg-accent-soft", "text-accent"],
    sending:            ["bg-warning/20", "text-warning"],
    queued:             ["bg-surface2",    "text-ink-2"],
    cancelled:          ["bg-line",        "text-ink-3"],
    failed:             ["bg-danger-soft", "text-danger"],
    partially_failed:   ["bg-warning/20",  "text-warning"],
    edited:             ["bg-accent-soft", "text-accent"],
    deleted:            ["bg-line",        "text-ink-3"],
    draft:              ["bg-surface2",    "text-ink-3"],
  };
  const [bg, fg] = map[status] ?? ["bg-line", "text-ink-2"];
  return (
    <span className={cn("inline-block font-mono text-11 font-medium px-2 py-px", bg, fg)}>
      {status}
    </span>
  );
}

/* ─── Modal: править разосланную рассылку ──────────────────────────── */

function EditBroadcastModal({ target, onClose, onStarted }: {
  target: BroadcastListItem | null; onClose: () => void;
  onStarted: (meta: BroadcastJobStarted) => void;
}) {
  const toast = useToast();
  const [text, setText] = useState("");

  // Полный текст — preview в списке может быть урезан, тянем деталь рассылки.
  const detail = useQuery({
    queryKey: ["broadcasts", "detail", target?.id],
    queryFn: () => Api.broadcasts.get(target!.id),
    enabled: !!target,
  });

  const currentText = detail.data?.text ?? "";
  useEffect(() => {
    if (currentText && !text) setText(currentText);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentText]);

  const editMut = useMutation({
    mutationFn: () => Api.broadcasts.edit(target!.id, text.trim()),
    onSuccess: (meta) => {
      setText("");
      onStarted(meta);
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось обновить", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={!!target} onClose={() => { setText(""); onClose(); }} className="w-[560px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-2">Править рассылку</h2>
      <p className="text-13 text-ink-3 mb-5">
        Новый текст заменит сообщение во всех чатах, куда оно дошло
        ({detail.data ? detail.data.deliveries.filter((d) => d.status === "sent" || d.status === "edited").length : "…"} доставок).
      </p>
      <textarea
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={6}
        placeholder={detail.isLoading ? "загрузка текста…" : "Новый текст сообщения…"}
        className="w-full mb-6 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-sans focus:border-accent focus:outline-none resize-none"
      />
      <div className="flex justify-end">
        <Button onClick={() => { setText(""); onClose(); }}>Отмена</Button>
        <Button
          variant="primary"
          className="border-l-0"
          disabled={!text.trim() || editMut.isPending || detail.isLoading}
          onClick={() => editMut.mutate()}
        >
          {editMut.isPending ? "…" : "Обновить везде"}
        </Button>
      </div>
    </Modal>
  );
}

/* ─── Прогресс фонового job'а правки/отзыва ───────────────────────── */

function BroadcastJobProgress({ job, onFinished, onClose }: {
  job: { id: string; action: "edit" | "revoke" };
  onFinished: (j: BroadcastJob) => void;
  onClose: () => void;
}) {
  const reported = useRef(false);
  const q = useQuery({
    queryKey: ["broadcasts", "job", job.id],
    queryFn: () => Api.broadcasts.jobStatus(job.id),
    refetchInterval: (q) => (q.state.data?.status === "running" ? 1500 : false),
  });
  const j = q.data;
  const pct = j && j.deliveries_total
    ? Math.round((j.processed / j.deliveries_total) * 100)
    : j && j.status !== "running" ? 100 : 0;
  const stateLabel = j?.status === "running"
    ? "выполняется"
    : j?.status === "done"
    ? "завершена"
    : q.isError
    ? "статус недоступен"
    : "ошибка";

  useEffect(() => {
    if (j && j.status !== "running" && !reported.current) {
      reported.current = true;
      onFinished(j);
    }
  }, [j, onFinished]);

  return (
    <div className="anim-fade-up border border-line p-4 mb-4">
      <div className="flex items-center justify-between mb-2">
        <span className="font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3">
          задача {job.id.slice(0, 8)}… · {job.action === "edit" ? "правка" : "отзыв"} · {stateLabel}
        </span>
        <span className="flex items-center gap-3">
          <span className="font-mono text-11.5 text-ink-2 num">
            {j ? `${j.processed}/${j.deliveries_total} (${pct}%)` : "…"}
          </span>
          {j && j.status !== "running" && (
            <button onClick={onClose} className="font-mono text-11 text-ink-3 hover:text-ink-1 px-1">скрыть</button>
          )}
        </span>
      </div>
      <div className="h-2 bg-surface2 mb-3">
        <div
          className={cn("h-2 transition-all", j?.status === "failed" ? "bg-danger" : "bg-accent")}
          style={{ width: `${pct}%` }}
        />
      </div>
      {j && (
        <div className="font-mono text-12 text-ink-2 num mb-2">
          рассылок: {j.broadcasts_total} ·{" "}
          {j.action === "edit" ? "обновлено" : "удалено"}:{" "}
          <span className="text-accent">{j.action === "edit" ? j.edited : j.deleted}</span> · ошибок:{" "}
          <span className={j.failed ? "text-danger" : ""}>{j.failed}</span>
        </div>
      )}
      {j?.error && <div className="text-12.5 text-danger mb-2">{j.error}</div>}
      {j && j.errors.length > 0 && (
        <div className="max-h-[140px] overflow-y-auto border-t border-line-soft pt-2">
          {j.errors.slice(0, 10).map((e, idx) => (
            <div key={idx} className="font-mono text-11.5 text-ink-3">
              {e.chat ? `чат ${e.chat}` : e.broadcast ? `рассылка ${e.broadcast.slice(0, 8)}` : "—"} — {e.error}
            </div>
          ))}
          {j.errors.length > 10 && (
            <div className="font-mono text-10 text-ink-4 mt-1">…и ещё {j.errors.length - 10} ошибок (см. аудит)</div>
          )}
        </div>
      )}
    </div>
  );
}

/* ─── Modal: создать рассылку ─────────────────────────────────────── */

function NewBroadcastModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const chats = useQuery({ queryKey: ["chats"], queryFn: () => Api.chats(), enabled: open });
  const bots = useQuery({ queryKey: ["bots"], queryFn: () => Api.bots(), enabled: open });
  const facets = useQuery({ queryKey: ["region", "geo-facets"], queryFn: Api.region.geoFacets, enabled: open });
  const [kind, setKind] = useState<"single_chat" | "all_chats" | "segment">("all_chats");
  const [chat, setChat] = useState<string>("");
  const [botId, setBotId] = useState<string>("");
  const [text, setText] = useState("");
  const [scheduledLocal, setScheduledLocal] = useState(""); // ISO local string
  const [segCity, setSegCity] = useState("");
  const [segMunicipality, setSegMunicipality] = useState("");
  const [segDistrict, setSegDistrict] = useState("");
  const [segUk, setSegUk] = useState("");
  const [segTitle, setSegTitle] = useState("");
  const [segGroups, setSegGroups] = useState<string[]>([]);
  const [preview, setPreview] = useState<SegmentChatOut[] | null>(null);

  const segmentPayload = (): SegmentFilter => ({
    geo_city: segCity || undefined,
    geo_municipality: segMunicipality || undefined,
    geo_district: segDistrict || undefined,
    geo_uk_name: segUk || undefined,
    title_query: segTitle.trim() || undefined,
    group_ids: segGroups.length ? segGroups : undefined,
  });

  const previewMut = useMutation({
    mutationFn: () => Api.broadcasts.segmentPreview(
      segmentPayload(), botId || undefined,
    ),
    onSuccess: (rows) => setPreview(rows),
    onError: (e: Error) => { setPreview(null); toast({ title: "Не удалось построить предпросмотр", body: e.message, kind: "danger" }); },
  });

  const activeBots = (bots.data ?? []).filter((b) => b.status === "active");
  // Бота выбираем только когда их несколько — иначе бэкенд выведет его сам.
  const needsBotPick = activeBots.length > 1;
  const effectiveBotId = needsBotPick ? botId : activeBots[0]?.id ?? "";

  // Слать можно только в одобренные групповые чаты выбранного бота: чат жёстко
  // привязан к боту, а личные диалоги жителей — не цель массовой рассылки.
  const targetableChats = (chats.data ?? []).filter(
    (c) =>
      c.is_active &&
      c.status === "active" &&
      c.chat_type !== "dialog" &&
      (!effectiveBotId || c.bot_id === effectiveBotId),
  );

  const create = useMutation({
    mutationFn: () => {
      const scheduled_at = scheduledLocal ? new Date(scheduledLocal).toISOString() : null;
      return Api.broadcasts.create({
        kind: kind === "segment" ? "multi_chat" : kind,
        text: text.trim(),
        format: "markdown",
        target_chat_ids: kind === "single_chat" && chat ? [chat] : [],
        scheduled_at,
        idempotency_key: crypto.randomUUID(),
        ...(effectiveBotId ? { bot_id: effectiveBotId } : {}),
        ...(kind === "segment" ? { segment: segmentPayload() } : {}),
      });
    },
    onSuccess: () => {
      toast({
        title: scheduledLocal ? "Запланировано" : "Отправлено / в очереди",
        body: kind === "all_chats"
          ? "Рассылка во все одобренные чаты бота"
          : kind === "segment"
          ? `Рассылка по сегменту (${preview?.length ?? "?"} чатов${needsBotPick && !botId ? ", по всем активным ботам" : ""})`
          : "Рассылка в выбранный чат",
        kind: "ok",
      });
      qc.invalidateQueries({ queryKey: ["broadcasts"] });
      setText(""); setScheduledLocal(""); setKind("all_chats"); setChat(""); setBotId("");
      setSegCity(""); setSegMunicipality(""); setSegDistrict(""); setSegUk(""); setSegTitle("");
      setSegGroups([]); setPreview(null);
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось создать", body: e.message, kind: "danger" }),
  });

  const facetSelect = "w-full px-2 py-2 border border-line bg-surface text-12.5 text-ink-2";
  const segSelect = (value: string, setValue: (v: string) => void, placeholder: string, options: string[]) => (
    <select value={value} onChange={(e) => { setValue(e.target.value); setPreview(null); }} className={facetSelect}>
      <option value="">{placeholder}</option>
      {options.map((v) => <option key={v} value={v}>{v}</option>)}
    </select>
  );

  return (
    <Modal open={open} onClose={onClose} className="w-[560px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-6">Новая рассылка</h2>

      {needsBotPick && (
        <>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
            бот-отправитель{kind === "segment" ? " (необязательно)" : ""}
          </label>
          <select
            value={botId}
            onChange={(e) => { setBotId(e.target.value); setChat(""); }}
            className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-13 text-ink-1"
          >
            <option value="">
              {kind === "segment" ? "— все активные боты (fan-out по сегменту) —" : "— выбрать —"}
            </option>
            {activeBots.map((b) => (
              <option key={b.id} value={b.id}>{b.name}{b.username ? ` · @${b.username}` : ""}</option>
            ))}
          </select>
        </>
      )}

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">кому</label>
      <div className="flex mb-5">
        <button
          type="button"
          onClick={() => setKind("all_chats")}
          className={cn("flex-1 px-3 py-2.5 border border-line text-13 text-center transition-colors",
            kind === "all_chats" ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
        >Во все чаты бота</button>
        <button
          type="button"
          onClick={() => setKind("segment")}
          className={cn("flex-1 px-3 py-2.5 border border-line border-l-0 text-13 text-center transition-colors",
            kind === "segment" ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
        >По сегменту</button>
        <button
          type="button"
          onClick={() => setKind("single_chat")}
          className={cn("flex-1 px-3 py-2.5 border border-line border-l-0 text-13 text-center transition-colors",
            kind === "single_chat" ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
        >В один чат</button>
      </div>

      {kind === "segment" && (
        <div className="mb-5 border border-line p-3">
          <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">сегмент (гео / название / группы)</div>
          <div className="grid grid-cols-2 gap-2 mb-2">
            {segSelect(segCity, setSegCity, "город — любой", facets.data?.cities || [])}
            {segSelect(segMunicipality, setSegMunicipality, "муниципалитет — любой", facets.data?.municipalities || [])}
            {segSelect(segDistrict, setSegDistrict, "район — любой", facets.data?.districts || [])}
            {segSelect(segUk, setSegUk, "УК — любая", facets.data?.uk_names || [])}
          </div>
          <input
            value={segTitle}
            onChange={(e) => { setSegTitle(e.target.value); setPreview(null); }}
            placeholder="подстрока в названии чата (необязательно)"
            className="w-full mb-2 px-2 py-2 border border-line bg-surface text-12.5 text-ink-1 focus:border-accent focus:outline-none"
          />
          <div className="flex flex-wrap gap-1.5 mb-3">
            {(facets.data?.groups || []).map((g) => {
              const on = segGroups.includes(g.id);
              return (
                <button
                  key={g.id}
                  type="button"
                  onClick={() => { setPreview(null); setSegGroups(on ? segGroups.filter((x) => x !== g.id) : [...segGroups, g.id]); }}
                  className={cn(
                    "px-2 py-1 font-mono text-11 border transition-colors",
                    on ? "bg-accent border-accent text-paper" : "bg-surface border-line text-ink-2 hover:bg-surface2",
                  )}
                >
                  {g.name}
                </button>
              );
            })}
          </div>
          <div className="flex items-center justify-between gap-3">
            <button
              type="button"
              onClick={() => previewMut.mutate()}
              disabled={previewMut.isPending}
              className="font-mono text-11 px-2.5 py-1.5 border border-line rounded-sm hover:bg-surface2 disabled:opacity-40 transition-colors"
            >
              {previewMut.isPending ? "…" : "предпросмотр"}
            </button>
            {preview !== null && (
              <span className="font-mono text-11 text-ink-2 num">
                чатов: {preview.length}
                {preview.length === 0 && <span className="text-warning"> — отправка будет отклонена</span>}
              </span>
            )}
          </div>
          {preview && preview.length > 0 && (
            <div className="mt-2 max-h-[120px] overflow-y-auto border-t border-line-soft pt-2">
              {preview.slice(0, 10).map((c) => (
                <div key={c.id} className="text-11.5 text-ink-3 truncate">
                  {c.title || "(без названия)"} {c.geo_city ? `· ${c.geo_city}` : ""}
                </div>
              ))}
              {preview.length > 10 && (
                <div className="font-mono text-10 text-ink-4 mt-1">…и ещё {preview.length - 10}</div>
              )}
            </div>
          )}
        </div>
      )}

      {kind === "single_chat" && (
        <>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">чат</label>
          <select
            value={chat}
            onChange={(e) => setChat(e.target.value)}
            disabled={needsBotPick && !botId}
            className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-13 text-ink-1 disabled:opacity-50"
          >
            <option value="">
              {needsBotPick && !botId ? "— сначала выберите бота —" : "— выбрать —"}
            </option>
            {targetableChats.map((c) => (
              <option key={c.id} value={c.id}>{c.title || "(без названия)"} · {c.external_chat_id}</option>
            ))}
          </select>
        </>
      )}

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">текст</label>
      <textarea
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={5}
        placeholder="Уважаемые жильцы..."
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-sans focus:border-accent focus:outline-none resize-none"
      />

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
        отправить
      </label>
      <div className="flex gap-3 mb-6">
        <button
          type="button"
          onClick={() => setScheduledLocal("")}
          className={cn("flex-1 px-3 py-2.5 border text-13 text-center transition-colors",
            !scheduledLocal ? "bg-accent border-accent text-paper" : "bg-surface border-line text-ink-2 hover:bg-surface2")}
        >
          Сейчас
        </button>
        <input
          type="datetime-local"
          value={scheduledLocal}
          onChange={(e) => setScheduledLocal(e.target.value)}
          className="flex-1 px-3 py-2.5 border border-line bg-surface text-13 font-mono text-ink-1"
        />
      </div>

      <div className="flex justify-between items-center">
        <span className="font-mono text-11 text-ink-3">
          {scheduledLocal ? "TZ организации → Europe/Moscow" : "rate-limit 25 rps"}
        </span>
        <div className="flex">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            sign={scheduledLocal ? "⏰" : "→"}
            className="border-l-0"
            disabled={
              !text.trim() ||
              (kind === "single_chat" && !chat) ||
              (kind === "segment" && preview !== null && preview.length === 0) ||
              // Для сегмента бот не обязателен: без него бэкенд делает fan-out
              // по всем активным ботам тенанта.
              (kind !== "segment" && needsBotPick && !botId) ||
              create.isPending
            }
            onClick={() => create.mutate()}
          >
            {create.isPending ? "…" : scheduledLocal ? "Запланировать" : "Отправить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
