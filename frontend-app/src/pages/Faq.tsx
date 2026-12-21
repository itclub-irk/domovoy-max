import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Topbar, Page } from "@/components/Layout";
import { Modal, ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { Api, type FaqEntryIn, type FaqEntryOut } from "@/lib/api";
import { cn } from "@/lib/cn";

export default function FaqPage() {
  const qc = useQueryClient();
  const toast = useToast();
  const list = useQuery({ queryKey: ["ai", "faq"], queryFn: Api.ai.faqList });
  const bots = useQuery({ queryKey: ["bots"], queryFn: () => Api.bots() });
  const [editing, setEditing] = useState<FaqEntryOut | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [deleting, setDeleting] = useState<FaqEntryOut | null>(null);
  const [tagFilter, setTagFilter] = useState<string | null>(null);

  const activeBots = (bots.data ?? []).filter((b) => b.status === "active");
  // Разделение FAQ по ботам имеет смысл только при нескольких юрлицах
  // (= нескольких ботах). При одном боте не усложняем экран.
  const multiBot = activeBots.length > 1;
  const botName = (id: string | null | undefined) =>
    !id ? "все боты" : activeBots.find((b) => b.id === id)?.name ?? "— бот удалён —";

  const delMut = useMutation({
    mutationFn: (id: string) => Api.ai.faqDelete(id),
    onSuccess: () => {
      toast({ title: "Запись удалена", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["ai", "faq"] });
      setDeleting(null);
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось удалить", body: e.message, kind: "danger" }),
  });

  const tags = useMemo(() => {
    const s = new Set<string>();
    list.data?.forEach((f) => f.tags.forEach((t) => s.add(t)));
    return Array.from(s).sort();
  }, [list.data]);

  const filtered = useMemo(() => {
    if (!tagFilter) return list.data ?? [];
    return (list.data ?? []).filter((f) => f.tags.includes(tagFilter));
  }, [list.data, tagFilter]);

  return (
    <>
      <Topbar crumbs={["ИИ", "Инструкции по использованию бота"]} />
      <Page>
        <div className="anim-fade-up flex justify-between items-start mb-6">
          <div>
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
              ИИ · База знаний бота
            </div>
            <h1 className="font-semibold text-44 text-ink-1 mb-3">
              Инструкции по использованию бота
            </h1>
            <p className="max-w-[68ch] text-14.5 text-ink-2 leading-[1.6]">
              Пары «вопрос — ответ», которые ИИ-помощник учитывает при ответах
              участникам в ЛС и по @упоминанию. Изменения подхватываются в
              течение минуты.
            </p>
          </div>
          <Restrict min="operator">
            <button
              onClick={() => setCreateOpen(true)}
              className="font-mono text-12 px-3 py-1.5 border border-accent text-accent hover:bg-accent hover:text-ink-on-accent transition-colors rounded-sm"
            >
              + Добавить
            </button>
          </Restrict>
        </div>

        {tags.length > 0 && (
          <div className="flex flex-wrap items-center gap-2 py-3 border-b border-line anim-fade-up d-1 mb-3">
            <span className="font-mono text-11.5 text-ink-3 mr-2">теги:</span>
            <button
              onClick={() => setTagFilter(null)}
              className={cn(
                "font-mono text-11 px-2 py-1 border rounded-sm transition-colors",
                tagFilter === null
                  ? "bg-accent border-accent text-paper"
                  : "bg-surface border-line text-ink-2 hover:bg-surface2",
              )}
            >
              все ({list.data?.length ?? 0})
            </button>
            {tags.map((t) => (
              <button
                key={t}
                onClick={() => setTagFilter(t)}
                className={cn(
                  "font-mono text-11 px-2 py-1 border rounded-sm transition-colors",
                  tagFilter === t
                    ? "bg-accent border-accent text-paper"
                    : "bg-surface border-line text-ink-2 hover:bg-surface2",
                )}
              >
                #{t}
              </button>
            ))}
          </div>
        )}

        <div className="anim-fade-up d-2">
          {list.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : filtered.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">
                {tagFilter ? `Нет записей с тегом #${tagFilter}` : "Записей пока нет"}
              </h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                {tagFilter
                  ? "Снимите фильтр или добавьте новую запись."
                  : "Добавьте первую запись, чтобы ИИ начал её использовать в ответах."}
              </p>
            </div>
          ) : (
            <div className="divide-y divide-line-soft">
              {filtered.map((f) => (
                <FaqRow
                  key={f.id}
                  entry={f}
                  multiBot={multiBot}
                  botLabel={botName(f.bot_id)}
                  onEdit={() => setEditing(f)}
                  onDelete={() => setDeleting(f)}
                />
              ))}
            </div>
          )}
        </div>
      </Page>

      {createOpen && (
        <FaqModal
          open={createOpen}
          onClose={() => setCreateOpen(false)}
          mode="create"
          bots={multiBot ? activeBots : []}
        />
      )}
      {editing && (
        <FaqModal
          open={!!editing}
          onClose={() => setEditing(null)}
          mode="edit"
          initial={editing}
          bots={multiBot ? activeBots : []}
        />
      )}

      <ConfirmDialog
        open={!!deleting}
        onClose={() => setDeleting(null)}
        onConfirm={() => deleting && delMut.mutate(deleting.id)}
        title="Удалить запись?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Запись <b>«{deleting?.question.slice(0, 80)}{(deleting?.question.length ?? 0) > 80 ? "…" : ""}»</b>{" "}
            будет помечена как удалённая. ИИ перестанет её использовать в течение минуты.
          </>
        }
      />
    </>
  );
}

function FaqRow({
  entry,
  multiBot,
  botLabel,
  onEdit,
  onDelete,
}: {
  entry: FaqEntryOut;
  multiBot: boolean;
  botLabel: string;
  onEdit: () => void;
  onDelete: () => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <div className="py-4 group">
      <div className="flex items-start gap-3">
        <button
          onClick={() => setOpen((v) => !v)}
          className="flex-1 text-left hover:bg-surface2 transition-colors px-2 py-1.5"
        >
          {multiBot && (
            <div
              className={cn(
                "font-mono text-10 mb-1",
                entry.bot_id ? "text-accent" : "text-ink-3",
              )}
            >
              {entry.bot_id ? `▸ ${botLabel}` : "▸ все боты"}
            </div>
          )}
          <div className="text-14.5 font-medium text-ink-1 leading-[1.45]">
            {entry.question}
          </div>
          <div className="text-13 text-ink-2 leading-[1.55] mt-1 line-clamp-2">
            {entry.answer}
          </div>
          {entry.tags.length > 0 && (
            <div className="flex flex-wrap gap-1.5 mt-2">
              {entry.tags.map((t) => (
                <span key={t} className="font-mono text-10 px-1.5 py-0.5 bg-surface2 text-ink-3 rounded-sm">
                  #{t}
                </span>
              ))}
            </div>
          )}
          {open && (
            <div className="mt-3 pt-3 border-t border-line-soft text-13 text-ink-1 whitespace-pre-wrap">
              {entry.answer}
            </div>
          )}
        </button>
        <Restrict min="operator">
          <div className="flex flex-col gap-1 opacity-0 group-hover:opacity-100 transition-opacity">
            <button
              onClick={onEdit}
              className="font-mono text-10 px-2 py-1 border border-line text-ink-2 hover:border-accent hover:text-accent"
            >
              изменить
            </button>
            <button
              onClick={onDelete}
              className="font-mono text-10 px-2 py-1 border border-line text-ink-3 hover:border-danger hover:text-danger"
            >
              удалить
            </button>
          </div>
        </Restrict>
      </div>
    </div>
  );
}

function FaqModal({
  open,
  onClose,
  mode,
  initial,
  bots,
}: {
  open: boolean;
  onClose: () => void;
  mode: "create" | "edit";
  initial?: FaqEntryOut;
  bots: { id: string; name: string }[];
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const [question, setQuestion] = useState(initial?.question ?? "");
  const [answer, setAnswer] = useState(initial?.answer ?? "");
  const [tagsInput, setTagsInput] = useState((initial?.tags ?? []).join(", "));
  // "" — общая запись кабинета (bot_id=null). Селектор есть только при >1 боте.
  const [botId, setBotId] = useState<string>(initial?.bot_id ?? "");

  const tags = useMemo(
    () =>
      tagsInput
        .split(",")
        .map((t) => t.trim().toLowerCase())
        .filter(Boolean),
    [tagsInput],
  );

  const valid = question.trim().length >= 3 && answer.trim().length >= 3;

  const mut = useMutation({
    mutationFn: (payload: FaqEntryIn) =>
      mode === "create" ? Api.ai.faqCreate(payload) : Api.ai.faqUpdate(initial!.id, payload),
    onSuccess: () => {
      toast({
        title: mode === "create" ? "Запись добавлена" : "Запись обновлена",
        kind: "ok",
      });
      qc.invalidateQueries({ queryKey: ["ai", "faq"] });
      onClose();
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose} className="w-[640px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-1">
        {mode === "create" ? "Новая запись" : "Изменить запись"}
      </h2>
      <div className="font-mono text-11.5 text-ink-3 mb-6">
        ИИ-бот ссылается на эту пару при ответе участникам
      </div>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
        Вопрос
      </label>
      <input
        autoFocus
        value={question}
        onChange={(e) => setQuestion(e.target.value)}
        placeholder="Например: Куда обращаться по поводу квитанций?"
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
      />

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
        Ответ
      </label>
      <textarea
        value={answer}
        onChange={(e) => setAnswer(e.target.value)}
        placeholder="По вопросам начислений — в бухгалтерию УК, пн-пт 9:00-17:00…"
        rows={6}
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none resize-y leading-[1.55]"
      />

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
        Теги (через запятую)
      </label>
      <input
        value={tagsInput}
        onChange={(e) => setTagsInput(e.target.value)}
        placeholder="оплата, квитанции, начисления"
        className="w-full mb-2 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-mono focus:border-accent focus:outline-none"
      />
      {tags.length > 0 && (
        <div className="flex flex-wrap gap-1.5 mb-6">
          {tags.map((t) => (
            <span key={t} className="font-mono text-10 px-1.5 py-0.5 bg-surface2 text-ink-3 rounded-sm">
              #{t}
            </span>
          ))}
        </div>
      )}

      {bots.length > 0 && (
        <>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
            Область действия
          </label>
          <select
            value={botId}
            onChange={(e) => setBotId(e.target.value)}
            className="w-full mb-2 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
          >
            <option value="">Все боты кабинета (общая запись)</option>
            {bots.map((b) => (
              <option key={b.id} value={b.id}>
                Только бот «{b.name}»
              </option>
            ))}
          </select>
          <p className="text-12 text-ink-3 mb-6 leading-[1.5]">
            Общая запись доступна всем ботам кабинета. Привязанная к боту — только его
            ИИ-помощнику (у второго юрлица своя база знаний).
          </p>
        </>
      )}

      <div className="flex justify-end">
        <div className="flex">
          <button
            onClick={onClose}
            className="font-mono text-12 px-3 py-2 border border-line text-ink-2 hover:bg-surface2"
          >
            Отмена
          </button>
          <button
            disabled={!valid || mut.isPending}
            onClick={() =>
              mut.mutate({
                question: question.trim(),
                answer: answer.trim(),
                tags,
                bot_id: botId || null,
              })
            }
            className={cn(
              "font-mono text-12 px-3 py-2 border border-l-0 transition-colors",
              !valid || mut.isPending
                ? "border-line bg-surface text-ink-3 cursor-not-allowed"
                : "border-accent bg-accent text-paper hover:opacity-90",
            )}
          >
            {mut.isPending ? "…" : mode === "create" ? "Добавить" : "Сохранить"}
          </button>
        </div>
      </div>
    </Modal>
  );
}
