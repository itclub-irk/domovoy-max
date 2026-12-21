import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, ApiError, type BotOut, type ContactOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

const SERVICE_TYPES: { value: string; label: string }[] = [
  { value: "utility", label: "коммунальная / АДС" },
  { value: "police", label: "полиция" },
  { value: "gas", label: "газовая" },
  { value: "ambulance", label: "скорая" },
  { value: "fire", label: "пожарная" },
  { value: "edds", label: "ЕДДС" },
  { value: "emergency_united", label: "112" },
  { value: "other", label: "другое" },
];

const GRID = "grid grid-cols-[120px_minmax(160px,1.2fr)_minmax(130px,1fr)_150px_80px_80px_70px] gap-4 items-center";
// Та же сетка + колонка «область» — показывается, когда ботов в кабинете больше одного.
const GRID_SCOPED = "grid grid-cols-[120px_minmax(160px,1.2fr)_minmax(130px,1fr)_150px_130px_80px_80px_70px] gap-4 items-center";

export default function Contacts() {
  const q = useQuery({ queryKey: ["emergency-contacts"], queryFn: Api.emergency.contacts });
  const bots = useQuery({ queryKey: ["bots"], queryFn: () => Api.bots() });
  const [adding, setAdding] = useState(false);

  const activeBots = (bots.data ?? []).filter((b) => b.status === "active");
  // Разделение контактов по ботам имеет смысл только при нескольких юрлицах
  // (= нескольких ботах). При одном боте не усложняем экран.
  const multiBot = activeBots.length > 1;
  const botName = (id: string | null) =>
    id === null ? "все боты" : activeBots.find((b) => b.id === id)?.name ?? "— бот удалён —";

  return (
    <>
      <Topbar crumbs={["Экстренные", "Контакты"]} />
      <Page>
        <PageHeading
          kicker="Экстренные · Справочник служб"
          title="Контакты служб"
          tagline={
            multiBot
              ? "Телефоны, которые бот подставляет в шаблоны при срабатывании триггеров. Контакт с phone=pending показывается как [не задано]. Контакт «все боты» действует во всём кабинете; контакт, заведённый для конкретного бота, перекрывает общий с тем же кодом — так у второго юрлица может быть своя АДС."
              : "Телефоны, которые бот подставляет в шаблоны при срабатывании триггеров. Контакт с phone=pending показывается как [не задано] — обновите номер, чтобы шаблон стал полным."
          }
        />

        <Restrict min="tenant_admin">
          <div className="mb-4 flex justify-end">
            <Button variant="primary" onClick={() => setAdding((v) => !v)}>
              {adding ? "× Отмена" : "+ Добавить контакт"}
            </Button>
          </div>
        </Restrict>

        {adding && (
          <AddContactForm
            onDone={() => setAdding(false)}
            bots={multiBot ? activeBots : []}
          />
        )}

        <div className="anim-fade-up d-1">
          <div className={cn(multiBot ? GRID_SCOPED : GRID, "px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium")}>
            <span>код</span>
            <span>название</span>
            <span>телефон</span>
            <span>тип службы</span>
            {multiBot && <span>область</span>}
            <span className="text-center">приоритет</span>
            <span className="text-center">статус</span>
            <span className="text-center">·</span>
          </div>
          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.length === 0 ? (
            <Empty />
          ) : (
            q.data!.map((c) => (
              <ContactRow key={c.id} c={c} multiBot={multiBot} botLabel={botName(c.bot_id)} />
            ))
          )}
        </div>
      </Page>
    </>
  );
}

function AddContactForm({ onDone, bots }: { onDone: () => void; bots: BotOut[] }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [serviceType, setServiceType] = useState("other");
  const [priority, setPriority] = useState(100);
  // "" — общий контакт кабинета (bot_id=null). Селектор есть только при >1 боте.
  const [botId, setBotId] = useState("");

  const mut = useMutation({
    mutationFn: () =>
      Api.emergency.createContact({
        name: name.trim(),
        phone: phone.trim() || "pending",
        service_type: serviceType,
        priority,
        bot_id: botId || null,
      }),
    onSuccess: () => {
      toast({ title: "Контакт добавлен", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["emergency-contacts"] });
      onDone();
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить", body: e.message, kind: "danger" }),
  });

  return (
    <div className="anim-fade-up mb-5 p-4 border border-line bg-surface rounded-sm space-y-3 max-w-[700px]">
      <div className="font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3">новый контакт</div>
      <div className="grid grid-cols-2 gap-3">
        <label className="block">
          <span className="font-mono text-11 text-ink-3">название*</span>
          <input
            autoFocus
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="напр. Аварийная служба УК"
            className="w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 text-ink-1 focus:border-accent focus:outline-none"
          />
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">телефон</span>
          <input
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            placeholder="оставьте пустым — будет [не задано]"
            className="w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 font-mono text-ink-1 focus:border-accent focus:outline-none"
          />
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">тип службы</span>
          <select
            value={serviceType}
            onChange={(e) => setServiceType(e.target.value)}
            className="w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 text-ink-1 focus:border-accent focus:outline-none"
          >
            {SERVICE_TYPES.map((s) => (
              <option key={s.value} value={s.value}>{s.label}</option>
            ))}
          </select>
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">приоритет</span>
          <input
            type="number"
            value={priority}
            onChange={(e) => setPriority(Number(e.target.value))}
            className="w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 font-mono text-ink-1 focus:border-accent focus:outline-none"
          />
        </label>
        {bots.length > 1 && (
          <label className="block col-span-2">
            <span className="font-mono text-11 text-ink-3">область действия</span>
            <select
              value={botId}
              onChange={(e) => setBotId(e.target.value)}
              className="w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 text-ink-1 focus:border-accent focus:outline-none"
            >
              <option value="">Все боты кабинета (общий)</option>
              {bots.map((b) => (
                <option key={b.id} value={b.id}>Только бот «{b.name}»</option>
              ))}
            </select>
            <span className="block mt-1 font-mono text-11 text-ink-3">
              Контакт для конкретного бота перекрывает общий с тем же кодом — так у
              каждого юрлица может быть своя АДС.
            </span>
          </label>
        )}
      </div>
      <div className="flex justify-end gap-2">
        <Button onClick={onDone} disabled={mut.isPending}>Отмена</Button>
        <Button variant="primary" disabled={!name.trim() || mut.isPending} onClick={() => mut.mutate()}>
          {mut.isPending ? "Сохраняю…" : "Создать"}
        </Button>
      </div>
    </div>
  );
}

function ContactRow({
  c, multiBot, botLabel,
}: { c: ContactOut; multiBot: boolean; botLabel: string }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(c.name);
  const [phone, setPhone] = useState(c.phone);
  const [serviceType, setServiceType] = useState(c.service_type);
  const [priority, setPriority] = useState(c.priority);

  const invalidate = () => qc.invalidateQueries({ queryKey: ["emergency-contacts"] });

  const save = useMutation({
    mutationFn: () =>
      Api.emergency.updateContact(c.id, {
        name: name.trim() || c.name,
        phone: phone.trim() || "pending",
        service_type: serviceType,
        priority,
        active: !!phone.trim() && phone.trim() !== "pending",
      }),
    onSuccess: () => {
      toast({ title: "Контакт обновлён", kind: "ok" });
      invalidate();
      setEditing(false);
    },
    onError: (e: Error) => toast({ title: "Не удалось обновить", body: e.message, kind: "danger" }),
  });

  const del = useMutation({
    mutationFn: (force: boolean) => Api.emergency.deleteContact(c.id, force),
    onSuccess: () => {
      toast({ title: "Контакт удалён", kind: "ok" });
      invalidate();
    },
    onError: async (e: Error) => {
      // 409 — контакт упомянут в шаблонах тем: спросить и удалить принудительно
      const detail = e instanceof ApiError
        ? (e.payload as { detail?: { topics?: string[] } } | undefined)?.detail
        : undefined;
      if (e instanceof ApiError && e.status === 409 && detail?.topics) {
        const list = detail.topics.join(", ");
        const ok = window.confirm(
          `Контакт используется в темах: ${list}.\nУдалить всё равно? В этих темах подстановка станет «[не задано]».`,
        );
        if (ok) {
          try {
            await Api.emergency.deleteContact(c.id, true);
            toast({ title: "Контакт удалён", kind: "ok" });
            invalidate();
          } catch (err) {
            toast({ title: "Не удалось удалить", body: (err as Error).message, kind: "danger" });
          }
        }
        return;
      }
      toast({ title: "Не удалось удалить", body: e.message, kind: "danger" });
    },
  });

  const isPending = c.phone === "pending" || !c.active;

  const onCancel = () => {
    setEditing(false);
    setName(c.name); setPhone(c.phone); setServiceType(c.service_type); setPriority(c.priority);
  };

  if (editing) {
    return (
      <div className={cn(multiBot ? GRID_SCOPED : GRID, "px-1 py-3 border-b border-line-soft bg-surface2")}>
        <span className="font-mono text-12 text-ink-2 font-medium">{c.code}</span>
        <input value={name} onChange={(e) => setName(e.target.value)}
          className="border border-accent bg-surface px-2 py-1 text-13 text-ink-1 focus:outline-none" />
        <input value={phone} onChange={(e) => setPhone(e.target.value)}
          className="border border-accent bg-surface px-2 py-1 text-13 font-mono text-ink-1 focus:outline-none" />
        <select value={serviceType} onChange={(e) => setServiceType(e.target.value)}
          className="border border-accent bg-surface px-1.5 py-1 text-12 text-ink-1 focus:outline-none">
          {SERVICE_TYPES.map((s) => <option key={s.value} value={s.value}>{s.label}</option>)}
        </select>
        {/* Область не редактируем: смена владельца ломала бы уникальность кода.
            Нужен другой охват — завести отдельный контакт. */}
        {multiBot && <span className="font-mono text-11 text-ink-3">{botLabel}</span>}
        <input type="number" value={priority} onChange={(e) => setPriority(Number(e.target.value))}
          className="border border-accent bg-surface px-2 py-1 text-12 font-mono text-ink-1 text-center focus:outline-none" />
        <span className="text-center font-mono text-11 text-accent" title="ok">
          <button onClick={() => save.mutate()} disabled={save.isPending} className="hover:text-accent-2 disabled:opacity-50">
            {save.isPending ? "…" : "✓ сохр"}
          </button>
        </span>
        <span className="text-center">
          <button onClick={onCancel} className="font-mono text-11 text-ink-3 hover:text-danger">×</button>
        </span>
      </div>
    );
  }

  return (
    <div className={cn(multiBot ? GRID_SCOPED : GRID, "px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors group")}>
      <span className="font-mono text-12 text-ink-2 font-medium">{c.code}</span>
      <span className="text-14 text-ink-1">{c.name}</span>
      <span className={cn("font-mono text-13", isPending ? "text-warning" : "text-ink-1")}>
        {c.phone === "pending" ? "⚠ не задан" : c.phone}
      </span>
      <span className="font-mono text-12 text-ink-3">{c.service_type}</span>
      {multiBot && (
        <span className={cn("font-mono text-11", c.bot_id ? "text-accent" : "text-ink-3")}>
          {botLabel}
        </span>
      )}
      <span className="text-center font-mono text-12 text-ink-2 num">{c.priority}</span>
      <span className="text-center">
        {c.active
          ? <span className="font-mono text-11 text-accent">● актив</span>
          : <span className="font-mono text-11 text-ink-4">○ выкл</span>}
      </span>
      <span className="text-center">
        <Restrict min="tenant_admin">
          <span className="opacity-0 group-hover:opacity-100 transition-opacity inline-flex gap-2">
            <button onClick={() => setEditing(true)} className="font-mono text-11 text-ink-3 hover:text-ink-1" title="редактировать">ред.</button>
            <button onClick={() => del.mutate(false)} disabled={del.isPending} className="font-mono text-11 text-ink-3 hover:text-danger" title="удалить">✕</button>
          </span>
        </Restrict>
      </span>
    </div>
  );
}

function Empty() {
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">Контактов нет</h3>
    </div>
  );
}
