import { useEffect, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Api, type DictItem } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

const PAGE_SIZE = 25;

export default function Dictionary() {
  const qc = useQueryClient();
  const toast = useToast();

  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [showRaw, setShowRaw] = useState(false);

  // Debounce поиск 250мс
  const [qDebounced, setQDebounced] = useState("");
  useEffect(() => {
    const t = window.setTimeout(() => setQDebounced(q), 250);
    return () => window.clearTimeout(t);
  }, [q]);
  useEffect(() => { setPage(1); }, [qDebounced]);

  const listQ = useQuery({
    queryKey: ["dict", qDebounced, page],
    queryFn: () =>
      Api.dictionary.list({
        q: qDebounced || undefined,
        limit: PAGE_SIZE,
        offset: (page - 1) * PAGE_SIZE,
      }),
    placeholderData: (prev) => prev,
  });

  const policy = useQuery({ queryKey: ["policy"], queryFn: Api.policy.get });
  const total = listQ.data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const fromIdx = (page - 1) * PAGE_SIZE + 1;
  const toIdx = Math.min(page * PAGE_SIZE, total);

  /* ── Add ── */
  const [addOpen, setAddOpen] = useState(false);
  const [addWord, setAddWord] = useState("");
  const [addSev, setAddSev] = useState(1);
  const addMut = useMutation({
    mutationFn: () => Api.dictionary.add([{ word: addWord.trim(), severity: addSev }]),
    onSuccess: (data) => {
      toast({
        title: "Корень добавлен",
        body: (
          <>
            imported <b className="text-ink-1">{data.imported}</b> ·
            skipped <b className="text-ink-1"> {data.skipped}</b>
          </>
        ),
        kind: "ok",
      });
      setAddWord("");
      setAddSev(1);
      setAddOpen(false);
      qc.invalidateQueries({ queryKey: ["dict"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить", body: e.message, kind: "danger" }),
  });

  /* ── Delete ── */
  const [delTarget, setDelTarget] = useState<DictItem | null>(null);
  const delMut = useMutation({
    mutationFn: (id: string) => Api.dictionary.remove(id),
    onSuccess: () => {
      toast({ title: "Запись удалена", kind: "ok" });
      setDelTarget(null);
      qc.invalidateQueries({ queryKey: ["dict"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось удалить", body: e.message, kind: "danger" }),
  });

  /* ── Import ── */
  const fileRef = useRef<HTMLInputElement>(null);
  const importMut = useMutation({
    mutationFn: (f: File) => Api.dictionary.importCsv(f),
    onSuccess: (data, file) => {
      toast({
        title: `Импорт завершён · ${file.name}`,
        body: (
          <>
            imported <b className="text-ink-1">{data.imported}</b> ·
            skipped <b className="text-ink-1"> {data.skipped}</b>
            {data.errors.length > 0 && <>
              {" · "}
              <span className="text-danger">errors {data.errors.length}</span>
            </>}
          </>
        ),
        kind: "ok",
      });
      qc.invalidateQueries({ queryKey: ["dict"] });
    },
    onError: (e: Error) => toast({ title: "Импорт не удался", body: e.message, kind: "danger" }),
  });

  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        (document.getElementById("dict-search") as HTMLInputElement | null)?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  return (
    <>
      <Topbar crumbs={["Модерация", "Словарь"]} />
      <Page>
        {/* Heading + stats */}
        <div className="grid grid-cols-[1fr_auto] gap-16 items-end mb-10 anim-fade-up">
          <div>
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
              Модерация / Нормативная база
            </div>
            <h1 className="font-semibold text-44 text-ink-1 mb-4">
              Словарь обсценной лексики
            </h1>
            <p className="max-w-[62ch] text-14.5 text-ink-2 leading-[1.6]">
              Нормализованные корни, по которым бот принимает решения о санкциях в общедомовых чатах.
              Слова проходят <strong className="text-ink-1 font-medium">fold-нормализацию</strong> (lowercase,
              NFD, leetspeak, удаление неалфавитных) — это ловит варианты{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">х*й</code>,{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">хyй</code>,{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">х-у-й</code> одной записью.
            </p>
          </div>

          <aside className="flex flex-col gap-4 min-w-[240px] pl-8 border-l border-line">
            <Stat label="всего записей" value={total.toLocaleString("ru")} large />
            <Stat
              label="политика"
              value={policy.data?.period === "month" ? "месяц" : policy.data?.period === "week" ? "7 дней" : policy.data?.period === "lifetime" ? "пожизненно" : "—"}
            />
            <Stat
              label="режим"
              value={policy.data?.shadow_mode ? "наблюдение" : policy.data?.active ? "активна" : "выключена"}
            />
            <Stat label="источник" value="bars38 + ручные" />
          </aside>
        </div>

        {/* Notice */}
        <div className="flex items-center gap-3.5 px-4 py-3 bg-surface border border-line mb-8 anim-fade-up d-1">
          <div className="text-13.5 text-ink-2 leading-[1.55] flex-1">
            <b className="text-ink-1 font-medium">Слова скрыты редактирующими полосами.</b>{" "}
            Бот видит исходные значения для матчинга, оператор работает с защищённой формой.
            Снять скрытие — переключателем справа (действие пишется в audit-лог).
          </div>
          <label className="font-mono text-11.5 text-ink-3 flex items-center gap-2.5 cursor-pointer">
            показать исходные
            <button
              type="button"
              onClick={() => setShowRaw((v) => !v)}
              className={cn(
                "relative w-[34px] h-[18px] border rounded-[9px] transition-colors",
                showRaw ? "bg-accent-soft border-accent" : "bg-surface2 border-line-strong",
              )}
            >
              <span
                className={cn(
                  "absolute top-px w-[14px] h-[14px] rounded-full transition-all",
                  showRaw ? "left-[17px] bg-accent" : "left-px bg-ink-3",
                )}
              />
            </button>
          </label>
        </div>

        {/* Toolbar */}
        <div className="grid grid-cols-[1fr_auto] gap-3.5 mb-5 anim-fade-up d-2">
          <div className="relative flex items-center border border-line bg-surface px-3.5 focus-within:border-ink-2 transition-colors">
            <span className="text-[14px] text-ink-3 mr-2.5">⌕</span>
            <input
              id="dict-search"
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Поиск по нормализованному корню"
              className="flex-1 h-[42px] text-14 text-ink-1 bg-transparent outline-none placeholder:text-ink-4"
              autoComplete="off"
            />
            <span className="font-mono text-11.5 text-ink-3 border-l border-line pl-3 ml-3 num">
              {total} / —
            </span>
          </div>
          <div className="flex">
            <Button sign="↑" onClick={() => fileRef.current?.click()}>Импорт CSV</Button>
            <Button
              sign="↓"
              onClick={async () => {
                try {
                  await Api.dictionary.exportDownload();
                } catch (e) {
                  toast({ title: "Экспорт не удался", body: (e as Error).message, kind: "danger" });
                }
              }}
              className="border-l-0"
            >
              Экспорт CSV
            </Button>
            <Button sign="+" variant="primary" onClick={() => setAddOpen(true)} className="border-l-0">Добавить</Button>
          </div>
          <input
            ref={fileRef}
            type="file"
            accept=".csv"
            hidden
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) importMut.mutate(f);
              e.target.value = "";
            }}
          />
        </div>

        {/* Filter row */}
        <div className="flex items-center gap-4.5 py-4 border-b border-line anim-fade-up d-3">
          <span className="mono-label">severity</span>
          <span className="font-mono text-12 text-ink-3">— фильтр в API ещё не подключён, скоро —</span>
          <div className="ml-auto font-mono text-11.5 text-ink-3">
            страница <b className="text-ink-1 num">{String(page).padStart(2, "0")}</b> / <b className="text-ink-1 num">{String(pages).padStart(2, "0")}</b>
          </div>
        </div>

        {/* Table */}
        <div className="anim-fade-up d-4">
          <div className="grid grid-cols-[56px_minmax(280px,1fr)_84px_140px_140px_70px] gap-6 items-center px-1 py-3.5 border-b border-line mono-cap">
            <span>№</span>
            <span>слово / запись</span>
            <span className="text-center">severity</span>
            <span>добавлено</span>
            <span>id</span>
            <span />
          </div>

          {listQ.isLoading && !listQ.data ? (
            <div className="py-12 text-center text-13.5 text-ink-3 font-mono">загрузка…</div>
          ) : listQ.error ? (
            <div className="py-10 text-13 text-danger font-mono">
              Ошибка: {(listQ.error as Error).message}
            </div>
          ) : listQ.data?.items.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5 tracking-[0.04em]">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Записей не найдено</h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                Сузьте поиск или добавьте первый корень через кнопку «Добавить».
              </p>
            </div>
          ) : (
            listQ.data!.items.map((e, i) => (
              <Row
                key={e.id}
                entry={e}
                rowIndex={(page - 1) * PAGE_SIZE + i + 1}
                showRaw={showRaw}
                onDelete={() => setDelTarget(e)}
              />
            ))
          )}
        </div>

        {/* Pagination */}
        <div className="flex items-center justify-between mt-6 pt-4 font-mono text-12 text-ink-3">
          <div>
            показано <b className="text-ink-1 num">{String(fromIdx).padStart(3, "0")} — {String(toIdx).padStart(3, "0")}</b>{" "}
            из <b className="text-ink-1 num">{total}</b>
          </div>
          <div className="flex items-center">
            <PagBtn disabled={page === 1} onClick={() => setPage(1)}>⟨⟨</PagBtn>
            <PagBtn disabled={page === 1} onClick={() => setPage((p) => p - 1)} className="border-l-0">⟨</PagBtn>
            <span className="px-4 font-medium text-ink-1 num">
              {String(page).padStart(2, "0")} / {String(pages).padStart(2, "0")}
            </span>
            <PagBtn disabled={page === pages} onClick={() => setPage((p) => p + 1)}>⟩</PagBtn>
            <PagBtn disabled={page === pages} onClick={() => setPage(pages)} className="border-l-0">⟩⟩</PagBtn>
          </div>
        </div>
      </Page>

      {/* Add modal */}
      <Modal open={addOpen} onClose={() => setAddOpen(false)}>
        <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-1">Добавить корень</h2>
        <div className="font-mono text-11.5 text-ink-3 mb-6">нормативная база · demo</div>
        <label className="mono-label block mb-1.5">Слово</label>
        <input
          type="text"
          value={addWord}
          onChange={(e) => setAddWord(e.target.value)}
          placeholder="например: новыйкорень"
          autoFocus
          autoComplete="off"
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && addWord.trim() && !addMut.isPending) {
              addMut.mutate();
            }
          }}
          className="w-full px-3.5 py-3 border border-line bg-surface text-ink-1 font-mono text-14 focus:border-accent focus:outline-none mb-5 transition-colors"
        />

        <label className="mono-label block mb-1.5">Тяжесть</label>
        <div className="flex mb-6">
          {[1, 2, 3].map((s) => (
            <button
              key={s}
              type="button"
              onClick={() => setAddSev(s)}
              className={cn(
                "flex-1 px-3 py-3 border border-line text-center transition-colors",
                s > 1 && "border-l-0",
                addSev === s ? "bg-accent border-accent" : "bg-surface hover:bg-surface2",
              )}
            >
              <div className="flex gap-0.5 justify-center mb-1.5">
                {[1, 2, 3].map((d) => (
                  <span
                    key={d}
                    className={cn(
                      "w-1.5 h-1.5",
                      addSev === s
                        ? d <= s ? "bg-paper" : "bg-paper/40"
                        : d <= s
                          ? (s === 1 ? "bg-accent" : s === 2 ? "bg-warning" : "bg-danger")
                          : "bg-line-strong",
                    )}
                  />
                ))}
              </div>
              <div className={cn("font-mono text-11 tracking-[0.04em]", addSev === s ? "text-paper opacity-90" : "text-ink-3")}>
                {s === 1 ? "1 · базовая" : s === 2 ? "2 · усиленная" : "3 · критическая"}
              </div>
            </button>
          ))}
        </div>

        <div className="flex justify-between items-center pt-2">
          <span className="font-mono text-11 text-ink-3">⌘ enter — добавить · esc — отмена</span>
          <div className="flex">
            <Button onClick={() => setAddOpen(false)}>Отмена</Button>
            <Button
              variant="primary"
              sign="+"
              className="border-l-0"
              disabled={!addWord.trim() || addMut.isPending}
              onClick={() => addMut.mutate()}
            >
              {addMut.isPending ? "Добавляю…" : "Добавить"}
            </Button>
          </div>
        </div>
      </Modal>

      {/* Confirm delete */}
      <ConfirmDialog
        open={!!delTarget}
        onClose={() => setDelTarget(null)}
        onConfirm={() => delTarget && delMut.mutate(delTarget.id)}
        title="Удалить запись?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Запись <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">
              len {delTarget?.word.length} / sev {delTarget?.severity}
            </code> будет удалена из словаря организации{" "}
            <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">demo</code>.
            Действие необратимо и записывается в audit-лог.
          </>
        }
      />
    </>
  );
}

/* ─── Helpers ─────────────────────────────────────────────────────── */

function Stat({ label, value, large }: { label: string; value: string; large?: boolean }) {
  return (
    <div>
      <div className="mono-label mb-1.5">{label}</div>
      <div className={cn("font-medium text-ink-1 num -tracking-[0.015em]", large ? "text-22" : "text-14.5")}>
        {value}
      </div>
    </div>
  );
}

function Row({ entry, rowIndex, showRaw, onDelete }: {
  entry: DictItem; rowIndex: number; showRaw: boolean; onDelete: () => void;
}) {
  const d = new Date(entry.created_at);
  const date = `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()}`;
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const idShort = entry.id.split("-")[0];
  const barWidth = Math.min(220, 10 + entry.word.length * 8.5);

  return (
    <div className="group grid grid-cols-[56px_minmax(280px,1fr)_84px_140px_140px_70px] gap-6 items-center px-1 py-3.5 border-b border-line-soft transition-colors hover:bg-surface2">
      <span className="font-mono text-12 text-ink-3 num">{String(rowIndex).padStart(4, "0")}</span>

      <span className="flex items-center gap-3.5 min-w-0">
        {showRaw ? (
          <span className="font-mono text-13.5 text-ink-1">{entry.word}</span>
        ) : (
          <span className="censor-bar" style={{ width: `${barWidth}px` }} aria-label={`censored, len ${entry.word.length}`} />
        )}
        <span className="font-mono text-11.5 text-ink-3">len {entry.word.length}</span>
      </span>

      <span className="flex gap-0.5 justify-center">
        {[1, 2, 3].map((d) => (
          <span
            key={d}
            className={cn(
              "w-1.5 h-1.5",
              d > entry.severity
                ? "bg-line-strong"
                : entry.severity === 1 ? "bg-accent"
                : entry.severity === 2 ? "bg-warning"
                : "bg-danger",
            )}
          />
        ))}
      </span>

      <span className="font-mono text-12 text-ink-2 num">
        {date} <span className="text-ink-3">{time}</span>
      </span>

      <span className="font-mono text-11.5 text-ink-3">{idShort}</span>

      <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
        <button onClick={onDelete} className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger transition-colors">
          удалить
        </button>
      </span>
    </div>
  );
}

function PagBtn({ disabled, onClick, children, className }: {
  disabled?: boolean; onClick: () => void; children: React.ReactNode; className?: string;
}) {
  return (
    <button
      disabled={disabled}
      onClick={onClick}
      className={cn(
        "w-8 h-8 border border-line bg-surface grid place-items-center font-mono text-13 text-ink-2 transition-colors",
        "hover:bg-surface2 hover:text-ink-1 disabled:opacity-35 disabled:cursor-not-allowed disabled:hover:bg-surface disabled:hover:text-ink-2",
        className,
      )}
    >
      {children}
    </button>
  );
}

function pad(n: number) { return String(n).padStart(2, "0"); }
