import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type TopicListItem, type TopicDetail, type TopicCreateIn } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

const GRID = "grid grid-cols-[minmax(240px,2fr)_90px_130px_110px_80px_90px] gap-4 items-center";

export default function Topics() {
  const qc = useQueryClient();
  const topicsQ = useQuery({ queryKey: ["emergency-topics"], queryFn: Api.emergency.topics });
  const contactsQ = useQuery({ queryKey: ["emergency-contacts"], queryFn: Api.emergency.contacts });
  const [adding, setAdding] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);

  const [testText, setTestText] = useState("");
  const testMut = useMutation({ mutationFn: (t: string) => Api.emergency.testMatch(t) });

  const contactCodes = (contactsQ.data ?? []).map((c) => c.code);
  const refresh = () => qc.invalidateQueries({ queryKey: ["emergency-topics"] });

  return (
    <>
      <Topbar crumbs={["Экстренные", "Темы"]} />
      <Page>
        <PageHeading
          kicker="Экстренные · Триггеры"
          title="Темы и шаблоны"
          tagline="Когда в чате появляется триггерное слово темы, бот в ответ присылает шаблон с контактами служб. Темы упорядочены по приоритету — при коллизии триггеров побеждает старший. Триггеры ищутся как подстрока без учёта регистра."
        />

        <Restrict min="tenant_admin">
          <div className="mb-4 flex justify-end">
            <Button variant="primary" onClick={() => { setAdding((v) => !v); setEditingId(null); }}>
              {adding ? "× Отмена" : "+ Добавить тему"}
            </Button>
          </div>
        </Restrict>

        {adding && (
          <TopicEditor
            mode="create"
            contactCodes={contactCodes}
            onDone={() => { setAdding(false); refresh(); }}
          />
        )}

        {/* Список тем */}
        <div className="anim-fade-up d-1 mb-12">
          <div className={cn(GRID, "px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium")}>
            <span>тема</span>
            <span className="text-center">приоритет</span>
            <span>окно работы</span>
            <span className="text-center">cooldown</span>
            <span className="text-center">статус</span>
            <span className="text-center">·</span>
          </div>
          {topicsQ.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : topicsQ.data?.length === 0 ? (
            <Empty />
          ) : (
            topicsQ.data!.map((t) => (
              <div key={t.id}>
                <TopicRow
                  t={t}
                  isEditing={editingId === t.id}
                  onToggle={() => { setEditingId(editingId === t.id ? null : t.id); setAdding(false); }}
                />
                {editingId === t.id && (
                  <TopicEditor
                    mode="edit"
                    topicId={t.id}
                    contactCodes={contactCodes}
                    onDone={() => { setEditingId(null); refresh(); }}
                  />
                )}
              </div>
            ))
          )}
        </div>

        {/* Тест */}
        <div className="anim-fade-up d-2 max-w-[700px]">
          <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">Прогон триггеров</div>
          <p className="text-13.5 text-ink-2 leading-[1.55] mb-5">
            Введите фразу — увидите, на какие темы она сработает. Сообщение в чат не отправится.
          </p>
          <div className="flex">
            <input
              type="text"
              value={testText}
              onChange={(e) => setTestText(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && testText.trim() && testMut.mutate(testText)}
              placeholder="например: соседи опять орут на лестнице"
              className="flex-1 h-[42px] px-3.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
            />
            <Button
              variant="primary"
              className="border-l-0"
              disabled={!testText.trim() || testMut.isPending}
              onClick={() => testMut.mutate(testText)}
            >
              {testMut.isPending ? "Проверка…" : "Проверить"}
            </Button>
          </div>

          {testMut.data && (
            <div className="mt-5 border border-line p-5 bg-surface">
              {testMut.data.matched.length === 0 ? (
                <div className="font-mono text-13 text-ink-3">Совпадений нет — бот промолчит.</div>
              ) : (
                <>
                  <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">сработает</div>
                  <div className="space-y-2">
                    {testMut.data.matched.map((m, i) => (
                      <div key={i} className="flex items-center gap-4">
                        <span className="font-mono text-11 text-ink-3 num w-8">{String(i + 1).padStart(2, "0")}</span>
                        <span className="font-medium text-ink-1 text-14">{m.topic_name}</span>
                        <span className="font-mono text-12 text-ink-3 bg-paper px-2 py-px">priority {m.priority}</span>
                        <span className="ml-auto font-mono text-12 text-ink-2">
                          совпало по <code className="bg-surface2 px-1.5 py-px">{m.matched_phrase}</code>
                        </span>
                      </div>
                    ))}
                  </div>
                  {testMut.data.matched.length > 1 && (
                    <div className="font-mono text-11 text-ink-4 mt-4 pt-3 border-t border-line-soft">
                      → ответит только <b className="text-ink-2">{testMut.data.matched[0].topic_name}</b> (старший priority).
                    </div>
                  )}
                </>
              )}
            </div>
          )}
        </div>
      </Page>
    </>
  );
}

function TopicRow({ t, isEditing, onToggle }: { t: TopicListItem; isEditing: boolean; onToggle: () => void }) {
  const window =
    t.time_window_start && t.time_window_end
      ? `${t.time_window_start.slice(0, 5)} – ${t.time_window_end.slice(0, 5)}`
      : "круглосуточно";
  return (
    <div className={cn(GRID, "px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors group", isEditing && "bg-surface2")}>
      <span>
        <span className="block font-medium text-14 text-ink-1">{t.name}</span>
        <span className="font-mono text-11 text-ink-3 num">{t.triggers_count} триггеров</span>
      </span>
      <span className="text-center font-mono text-12 text-ink-2 num">{t.priority}</span>
      <span className="font-mono text-12 text-ink-2">{window}</span>
      <span className="text-center font-mono text-12 text-ink-2 num">
        {t.cooldown_seconds < 60 ? `${t.cooldown_seconds} с` : `${Math.round(t.cooldown_seconds / 60)} мин`}
      </span>
      <span className="text-center">
        {t.active
          ? <span className="font-mono text-11 text-accent">● активна</span>
          : <span className="font-mono text-11 text-ink-4">○ выкл</span>}
      </span>
      <span className="text-center">
        <Restrict min="tenant_admin">
          <button onClick={onToggle} className="font-mono text-11 text-ink-3 hover:text-ink-1">
            {isEditing ? "свернуть" : "ред."}
          </button>
        </Restrict>
      </span>
    </div>
  );
}

interface TopicEditorProps {
  mode: "create" | "edit";
  topicId?: string;
  contactCodes: string[];
  onDone: () => void;
}

function TopicEditor({ mode, topicId, contactCodes, onDone }: TopicEditorProps) {
  const qc = useQueryClient();
  const toast = useToast();

  const detailQ = useQuery({
    queryKey: ["emergency-topic", topicId],
    queryFn: () => Api.emergency.getTopic(topicId!),
    enabled: mode === "edit" && !!topicId,
  });

  if (mode === "edit" && detailQ.isLoading) {
    return <div className="py-6 px-3 font-mono text-12 text-ink-3 border-b border-line-soft bg-surface">загрузка темы…</div>;
  }

  return (
    <TopicForm
      mode={mode}
      detail={detailQ.data}
      contactCodes={contactCodes}
      onDone={onDone}
      onTriggersChanged={() => {
        qc.invalidateQueries({ queryKey: ["emergency-topic", topicId] });
        qc.invalidateQueries({ queryKey: ["emergency-topics"] });
      }}
      toast={toast}
    />
  );
}

function TopicForm({
  mode, detail, contactCodes, onDone, onTriggersChanged, toast,
}: {
  mode: "create" | "edit";
  detail?: TopicDetail;
  contactCodes: string[];
  onDone: () => void;
  onTriggersChanged: () => void;
  toast: ReturnType<typeof useToast>;
}) {
  const [name, setName] = useState(detail?.name ?? "");
  const [template, setTemplate] = useState(detail?.response_template ?? "");
  const [priority, setPriority] = useState(detail?.priority ?? 100);
  const [cooldownMin, setCooldownMin] = useState(Math.round((detail?.cooldown_seconds ?? 600) / 60));
  const [winStart, setWinStart] = useState((detail?.time_window_start ?? "").slice(0, 5));
  const [winEnd, setWinEnd] = useState((detail?.time_window_end ?? "").slice(0, 5));
  const [active, setActive] = useState(detail?.active ?? true);
  const [newPhrase, setNewPhrase] = useState("");

  const buildPayload = (): TopicCreateIn => ({
    name: name.trim(),
    response_template: template,
    priority,
    cooldown_seconds: Math.max(0, cooldownMin) * 60,
    time_window_start: winStart || null,
    time_window_end: winEnd || null,
    active,
  });

  const save = useMutation({
    mutationFn: () =>
      mode === "create"
        ? Api.emergency.createTopic(buildPayload())
        : Api.emergency.updateTopic(detail!.id, buildPayload()),
    onSuccess: () => {
      toast({ title: mode === "create" ? "Тема создана" : "Тема сохранена", kind: "ok" });
      onDone();
    },
    onError: (e: Error) => toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  const del = useMutation({
    mutationFn: () => Api.emergency.deleteTopic(detail!.id),
    onSuccess: () => { toast({ title: "Тема удалена", kind: "ok" }); onDone(); },
    onError: (e: Error) => toast({ title: "Не удалось удалить", body: e.message, kind: "danger" }),
  });

  const addTrigger = useMutation({
    mutationFn: () => Api.emergency.addTrigger(detail!.id, { phrase: newPhrase.trim() }),
    onSuccess: () => { setNewPhrase(""); onTriggersChanged(); },
    onError: (e: Error) => toast({ title: "Не удалось добавить фразу", body: e.message, kind: "danger" }),
  });

  const delTrigger = useMutation({
    mutationFn: (id: string) => Api.emergency.deleteTrigger(id),
    onSuccess: () => onTriggersChanged(),
    onError: (e: Error) => toast({ title: "Не удалось удалить фразу", body: e.message, kind: "danger" }),
  });

  const inputCls = "w-full mt-1 px-2.5 py-1.5 border border-line bg-paper text-13 text-ink-1 focus:border-accent focus:outline-none";

  return (
    <div className="anim-fade-up p-4 border-b border-line bg-surface space-y-4 max-w-[860px]">
      <div className="grid grid-cols-2 gap-3">
        <label className="block">
          <span className="font-mono text-11 text-ink-3">название темы*</span>
          <input value={name} onChange={(e) => setName(e.target.value)} className={inputCls} placeholder="напр. Аварийные ситуации" />
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">приоритет</span>
          <input type="number" value={priority} onChange={(e) => setPriority(Number(e.target.value))} className={cn(inputCls, "font-mono")} />
        </label>
      </div>

      <label className="block">
        <span className="font-mono text-11 text-ink-3">текст ответа (шаблон)*</span>
        <textarea
          value={template}
          onChange={(e) => setTemplate(e.target.value)}
          rows={5}
          className={cn(inputCls, "resize-y leading-[1.5]")}
          placeholder={"Текст, который бот пришлёт в чат. Подставить телефон контакта: {contact:КОД}"}
        />
      </label>
      <div className="text-11.5 text-ink-3">
        Подстановка телефона службы: <code className="font-mono bg-surface2 px-1">{"{contact:КОД}"}</code>.{" "}
        {contactCodes.length > 0 ? (
          <>Доступные коды:{" "}
            {contactCodes.map((code) => (
              <code key={code} className="font-mono bg-surface2 px-1 mr-1">{code}</code>
            ))}
          </>
        ) : (
          <span className="text-ink-4">контактов пока нет — добавьте их во вкладке «Контакты».</span>
        )}
      </div>

      <div className="grid grid-cols-4 gap-3 items-end">
        <label className="block">
          <span className="font-mono text-11 text-ink-3">cooldown, мин</span>
          <input type="number" value={cooldownMin} onChange={(e) => setCooldownMin(Number(e.target.value))} className={cn(inputCls, "font-mono")} />
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">окно с</span>
          <input type="time" value={winStart} onChange={(e) => setWinStart(e.target.value)} className={cn(inputCls, "font-mono")} />
        </label>
        <label className="block">
          <span className="font-mono text-11 text-ink-3">окно до</span>
          <input type="time" value={winEnd} onChange={(e) => setWinEnd(e.target.value)} className={cn(inputCls, "font-mono")} />
        </label>
        <label className="flex items-center gap-2 pb-2">
          <input type="checkbox" checked={active} onChange={(e) => setActive(e.target.checked)} />
          <span className="text-13 text-ink-1">активна</span>
        </label>
      </div>
      <div className="font-mono text-10.5 text-ink-4">
        Окно работы пустое = круглосуточно. Если «с» больше «до» — окно через полночь (напр. 22:00–06:00).
      </div>

      {/* Триггеры — только в режиме редактирования (нужен id темы) */}
      {mode === "edit" && detail && (
        <div className="pt-3 border-t border-line-soft space-y-2">
          <div className="font-mono text-11 tracking-[0.04em] uppercase text-ink-3">триггеры-фразы</div>
          {/* Движок исполняет только substring; lemma/fuzzy API отклоняет (400).
              Селектор заблокирован, чтобы оператор не выбрал неработающий режим. */}
          <label className="block max-w-[420px]">
            <span className="font-mono text-11 text-ink-3">режим сопоставления</span>
            <select
              disabled
              value="substring"
              title="Режимы «лемма» и «нечёткое» пока не поддерживаются движком — доступен только поиск подстроки."
              className="w-full mt-1 px-2.5 py-1.5 border border-line bg-surface2 font-mono text-12 text-ink-3"
            >
              <option value="substring">подстрока (без учёта регистра)</option>
              <option value="lemma" disabled>лемма — пока не поддерживается</option>
              <option value="fuzzy" disabled>нечёткое совпадение — пока не поддерживается</option>
            </select>
            <span className="block mt-1 font-mono text-10.5 text-ink-4">
              Другие режимы появятся позже: сейчас такой триггер не сработал бы, поэтому выбор заблокирован.
            </span>
          </label>
          <div className="flex flex-wrap gap-2">
            {detail.triggers.length === 0 && (
              <span className="font-mono text-12 text-ink-4">фраз нет — тема не сработает</span>
            )}
            {detail.triggers.map((tr) => (
              <span key={tr.id} className={cn("inline-flex items-center gap-1.5 px-2 py-1 border text-12 font-mono rounded-sm", tr.active ? "border-line text-ink-1 bg-paper" : "border-line-soft text-ink-4")}>
                {tr.phrase}
                <button onClick={() => delTrigger.mutate(tr.id)} disabled={delTrigger.isPending} className="text-ink-3 hover:text-danger">×</button>
              </span>
            ))}
          </div>
          <div className="flex gap-2 max-w-[420px]">
            <input
              value={newPhrase}
              onChange={(e) => setNewPhrase(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && newPhrase.trim() && addTrigger.mutate()}
              placeholder="новая фраза-триггер"
              className="flex-1 px-2.5 py-1.5 border border-line bg-paper text-13 text-ink-1 focus:border-accent focus:outline-none"
            />
            <Button disabled={!newPhrase.trim() || addTrigger.isPending} onClick={() => addTrigger.mutate()}>
              {addTrigger.isPending ? "…" : "+ добавить"}
            </Button>
          </div>
        </div>
      )}
      {mode === "create" && (
        <div className="font-mono text-11 text-ink-4 pt-2 border-t border-line-soft">
          Триггеры-фразы можно будет добавить после создания темы (кнопка «ред.»).
        </div>
      )}

      <div className="flex justify-between items-center pt-2">
        {mode === "edit" ? (
          <button onClick={() => { if (window.confirm("Удалить тему вместе с её триггерами?")) del.mutate(); }}
            disabled={del.isPending} className="font-mono text-11 text-ink-3 hover:text-danger">
            ✕ удалить тему
          </button>
        ) : <span />}
        <div className="flex gap-2">
          <Button onClick={onDone} disabled={save.isPending}>Отмена</Button>
          <Button variant="primary" disabled={!name.trim() || !template.trim() || save.isPending} onClick={() => save.mutate()}>
            {save.isPending ? "Сохраняю…" : mode === "create" ? "Создать" : "Сохранить"}
          </Button>
        </div>
      </div>
    </div>
  );
}

function Empty() {
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">Темы не настроены</h3>
      <p className="text-13.5 text-ink-3">Добавьте тему кнопкой выше или запустите <code className="font-mono bg-surface2 px-1.5 py-px">seed_emergency</code>.</p>
    </div>
  );
}
