import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Topbar, Page } from "@/components/Layout";
import { Restrict } from "@/components/Restrict";
import { ConfirmDialog } from "@/components/Modal";
import { useToast } from "@/components/Toast";
import { Api } from "@/lib/api";
import { cn } from "@/lib/cn";

export default function AiUsage() {
  const qc = useQueryClient();
  const toast = useToast();

  const status = useQuery({
    queryKey: ["ai", "status"],
    queryFn: Api.ai.status,
    refetchInterval: 30_000,
  });
  const models = useQuery({
    queryKey: ["ai", "models"],
    queryFn: Api.ai.models,
  });

  const [confirmEnable, setConfirmEnable] = useState(false);
  const [savingModel, setSavingModel] = useState<string | null>(null);

  const enableMut = useMutation({
    mutationFn: (enabled: boolean) => Api.ai.patchSettings({ enabled }),
    onSuccess: (data) => {
      toast({
        title: data.ai_enabled ? "ИИ включён" : "ИИ выключен",
        kind: data.ai_enabled ? "ok" : "info",
      });
      qc.setQueryData(["ai", "status"], data);
      setConfirmEnable(false);
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  const modelMut = useMutation({
    mutationFn: (model: string | null) => Api.ai.patchSettings({ model: model ?? "" }),
    onSuccess: (data) => {
      toast({ title: "Модель обновлена", kind: "ok" });
      qc.setQueryData(["ai", "status"], data);
      setSavingModel(null);
    },
    onError: (e: Error) => {
      setSavingModel(null);
      toast({ title: "Не удалось сменить модель", body: e.message, kind: "danger" });
    },
  });

  const enabled = status.data?.ai_enabled ?? false;
  const ollamaOk = status.data?.ollama_available ?? false;
  const currentModel = status.data?.tenant_model ?? status.data?.default_model ?? "—";

  return (
    <>
      <Topbar crumbs={["ИИ", "Использование"]} />
      <Page>
        <div className="anim-fade-up">
          <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
            Платформа · ИИ-помощник
          </div>

          <div className="flex flex-wrap items-baseline gap-4 mb-6">
            <h1 className="font-semibold text-44 text-ink-1 leading-none">
              Использование ИИ
            </h1>
            <span
              className={cn(
                "inline-flex items-center gap-1.5 font-mono text-11 tracking-[0.04em] uppercase px-2.5 py-1 border rounded-sm",
                enabled
                  ? "border-accent bg-accent/10 text-accent"
                  : "border-warning bg-warning/10 text-warning",
              )}
            >
              <span className={cn("w-1.5 h-1.5 rounded-full", enabled ? "bg-accent" : "bg-warning")} />
              {enabled ? "Бета — контакты" : "Выключено"}
            </span>
          </div>

          <p className="max-w-[68ch] text-15 text-ink-2 leading-[1.6] mb-8">
            Бот в личных диалогах и при упоминании <code className="font-mono bg-surface2 px-1 py-0.5 text-13">@&lt;имя_бота&gt;</code> отвечает свободным текстом
            на основе справочника организации (экстренные контакты + FAQ). Не выдумывает номера, при
            отсутствии ответа в справочнике предлагает обратиться к диспетчеру.
          </p>

          {/* === Подключение === */}
          <div className="border border-line bg-surface p-5 max-w-[68ch] mb-6">
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3">
              Подключение
            </div>
            {status.isLoading ? (
              <div className="font-mono text-12.5 text-ink-3">Проверка соединения…</div>
            ) : (
              <div className="space-y-2 text-14">
                <Row
                  label="Ollama"
                  value={
                    ollamaOk ? (
                      <span className="text-accent">✓ доступна (v{status.data?.ollama_version})</span>
                    ) : (
                      <span className="text-danger">✗ {status.data?.ollama_error ?? "недоступна"}</span>
                    )
                  }
                />
                <Row label="Адрес" value={<code className="font-mono text-12 text-ink-3">{status.data?.ollama_base_url}</code>} />
                <Row
                  label="Модель"
                  value={
                    <span>
                      <code className="font-mono text-13 text-ink-1">{currentModel}</code>
                      {status.data?.tenant_model == null && (
                        <span className="ml-2 font-mono text-11 text-ink-4">(default из env)</span>
                      )}
                    </span>
                  }
                />
              </div>
            )}
          </div>

          {/* === Включение === */}
          <div className="border border-line bg-surface p-5 max-w-[68ch] mb-6">
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3">
              Включение для участников
            </div>
            <Restrict
              min="tenant_admin"
              fallback={
                <div className="text-13.5 text-ink-3">
                  Включает и выключает <b>администратор организации</b>. Сейчас:{" "}
                  <b className={enabled ? "text-accent" : "text-warning"}>
                    {enabled ? "включено" : "выключено"}
                  </b>
                </div>
              }
            >
              <div className="flex items-center gap-4">
                <button
                  onClick={() => {
                    if (enabled) {
                      enableMut.mutate(false);
                    } else {
                      setConfirmEnable(true);
                    }
                  }}
                  disabled={enableMut.isPending || !ollamaOk}
                  className={cn(
                    "relative w-[44px] h-[24px] border rounded-[12px] transition-colors flex-none",
                    enabled ? "bg-accent border-accent" : "bg-surface2 border-line-strong",
                    (enableMut.isPending || !ollamaOk) && "opacity-50 cursor-not-allowed",
                  )}
                  aria-pressed={enabled}
                >
                  <span
                    className={cn(
                      "absolute top-[2px] w-[18px] h-[18px] rounded-full transition-all bg-paper",
                      enabled ? "left-[22px]" : "left-[2px]",
                    )}
                  />
                </button>
                <span className="text-14 text-ink-1">
                  {enabled ? "ИИ отвечает участникам в ЛС и по @упоминанию" : "ИИ отключён — бот молчит на свободный текст"}
                </span>
              </div>
              {!ollamaOk && (
                <div className="mt-3 font-mono text-11.5 text-warning">
                  Ollama недоступна — включение заблокировано. Проверьте сеть до{" "}
                  <code className="bg-surface2 px-1">{status.data?.ollama_base_url}</code>.
                </div>
              )}
            </Restrict>
          </div>

          {/* === Выбор модели === */}
          <div className="border border-line bg-surface p-5 max-w-[68ch] mb-6">
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3">
              Модель LLM
            </div>
            <Restrict
              min="tenant_admin"
              fallback={
                <div className="text-13.5 text-ink-3">
                  Текущая: <code className="font-mono text-13 text-ink-1">{currentModel}</code>
                </div>
              }
            >
              {models.isLoading ? (
                <div className="font-mono text-12.5 text-ink-3">Загрузка списка моделей…</div>
              ) : !models.data?.available ? (
                <div className="font-mono text-12 text-danger">
                  Список моделей недоступен: {models.data?.error ?? "—"}
                </div>
              ) : (
                <div className="space-y-2">
                  <label className="block">
                    <select
                      value={status.data?.tenant_model ?? ""}
                      onChange={(e) => {
                        const v = e.target.value || null;
                        setSavingModel(v ?? "(default)");
                        modelMut.mutate(v);
                      }}
                      disabled={modelMut.isPending}
                      className="w-full max-w-[420px] border border-line bg-surface px-3 py-2.5 text-13.5 text-ink-1 font-mono"
                    >
                      <option value="">— по умолчанию ({status.data?.default_model}) —</option>
                      {models.data?.models.map((m) => (
                        <option key={m.name} value={m.name}>
                          {m.name}
                          {m.size_gb !== null ? ` · ${m.size_gb} GB` : ""}
                          {m.family ? ` · ${m.family}` : ""}
                        </option>
                      ))}
                    </select>
                  </label>
                  {savingModel && (
                    <div className="font-mono text-11.5 text-ink-3">сохраняем: {savingModel}…</div>
                  )}
                  <div className="font-mono text-11 text-ink-4">
                    Рекомендация по бенчу: <code>qwen3.5:4b</code> (7/7 OK, p95 ≈ 1.1 c).
                  </div>
                </div>
              )}
            </Restrict>
          </div>

          {/* === Метрики за сутки === */}
          <MetricsBlock />

          {/* === Лог последних 20 запросов === */}
          <LogBlock />

          {/* === Что умеет (для жителей УК) === */}
          <div className="border border-line bg-surface px-6 py-5 max-w-[68ch]">
            <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
              Направления
            </div>
            <ul className="space-y-2.5 text-14 text-ink-1 leading-[1.55]">
              <li className="flex gap-3">
                <span className="font-mono text-11 text-ink-4 pt-0.5 flex-none">01</span>
                <span>Общение с участниками в чатах домов и в личных диалогах с ботом.</span>
              </li>
              <li className="flex gap-3">
                <span className="font-mono text-11 text-ink-4 pt-0.5 flex-none">02</span>
                <span>Проверка и анализ заявок на разблокировку с рекомендацией диспетчеру.</span>
              </li>
              <li className="flex gap-3">
                <span className="font-mono text-11 text-ink-4 pt-0.5 flex-none">03</span>
                <span>Оповещение персонала УК о ситуациях, требующих реакции.</span>
              </li>
              <li className="flex gap-3">
                <span className="font-mono text-11 text-ink-4 pt-0.5 flex-none">04</span>
                <span>Создание объявлений для рассылки по короткому описанию.</span>
              </li>
            </ul>
          </div>
        </div>
      </Page>

      <ConfirmDialog
        open={confirmEnable}
        onClose={() => setConfirmEnable(false)}
        onConfirm={() => enableMut.mutate(true)}
        title="Включить ИИ для участников?"
        confirmLabel={enableMut.isPending ? "Включаю…" : "Включить"}
        body={
          <>
            Жители увидят ответы ИИ. Качество зависит от полноты справочника
            (экстренные контакты + FAQ). ИИ <b>никогда</b> не выдумывает
            телефоны и при отсутствии данных предлагает обратиться к
            диспетчеру — но всё равно проверьте справочник перед включением.
          </>
        }
      />
    </>
  );
}

function Row({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="grid grid-cols-[120px_1fr] gap-3 items-baseline">
      <span className="font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3">{label}</span>
      <span>{value}</span>
    </div>
  );
}

function MetricsBlock() {
  const m = useQuery({
    queryKey: ["ai", "metrics", 24],
    queryFn: () => Api.ai.metrics(24),
    refetchInterval: 30_000,
  });
  return (
    <div className="border border-line bg-surface p-5 max-w-[68ch] mb-6">
      <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3">
        Метрики за 24 часа
      </div>
      {m.isLoading ? (
        <div className="font-mono text-12.5 text-ink-3">загрузка…</div>
      ) : !m.data ? (
        <div className="font-mono text-12.5 text-danger">нет данных</div>
      ) : (
        <div className="grid grid-cols-4 gap-px bg-line border border-line">
          <Counter label="Запросов" value={m.data.total} />
          <Counter
            label="Fallback"
            value={m.data.fallback_count}
            sub={m.data.total > 0 ? `${Math.round((m.data.fallback_count / m.data.total) * 100)}%` : "—"}
            tone={m.data.fallback_count > 0 ? "warn" : "default"}
          />
          <Counter
            label="Средний latency"
            value={m.data.avg_latency_ms != null ? `${m.data.avg_latency_ms} мс` : "—"}
          />
          <Counter
            label="p95 latency"
            value={m.data.p95_latency_ms != null ? `${m.data.p95_latency_ms} мс` : "—"}
          />
        </div>
      )}
    </div>
  );
}

function Counter({
  label,
  value,
  sub,
  tone = "default",
}: {
  label: string;
  value: number | string;
  sub?: string;
  tone?: "default" | "warn";
}) {
  return (
    <div className="bg-paper p-4">
      <div className="font-mono text-11 text-ink-3 tracking-[0.04em] uppercase mb-1.5">{label}</div>
      <div
        className={cn(
          "font-semibold text-22 leading-none",
          tone === "warn" ? "text-warning" : "text-ink-1",
        )}
      >
        {value}
      </div>
      {sub && <div className="font-mono text-11 text-ink-3 mt-1">{sub}</div>}
    </div>
  );
}

function LogBlock() {
  const q = useQuery({
    queryKey: ["ai", "log"],
    queryFn: () => Api.ai.log(20),
    refetchInterval: 30_000,
  });
  const [expanded, setExpanded] = useState<string | null>(null);
  return (
    <div className="border border-line bg-surface p-5 max-w-[68ch] mb-6">
      <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3 flex justify-between items-baseline">
        <span>Последние запросы (до 20)</span>
        <span className="text-ink-4">обновляется каждые 30 с</span>
      </div>
      {q.isLoading ? (
        <div className="font-mono text-12.5 text-ink-3">загрузка…</div>
      ) : !q.data?.items.length ? (
        <div className="py-8 text-center font-mono text-13 text-ink-3">
          пока пусто — никто не писал боту с включённым ИИ
        </div>
      ) : (
        <div className="divide-y divide-line-soft">
          {q.data.items.map((it) => {
            const isOpen = expanded === it.id;
            const d = new Date(it.ts);
            const t = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
            const dd = `${String(d.getDate()).padStart(2, "0")}.${String(d.getMonth() + 1).padStart(2, "0")}`;
            return (
              <div key={it.id} className="py-2.5">
                <button
                  onClick={() => setExpanded(isOpen ? null : it.id)}
                  className="w-full text-left flex items-baseline gap-3 hover:bg-surface2 transition-colors px-1.5 py-1"
                >
                  <span className="font-mono text-11 text-ink-3 num w-[80px] flex-none">
                    {dd} {t}
                  </span>
                  <span
                    className={cn(
                      "font-mono text-10 px-1.5 py-px border rounded-sm flex-none",
                      it.source === "dm"
                        ? "border-accent text-accent"
                        : "border-ink-3 text-ink-3",
                    )}
                  >
                    {it.source}
                  </span>
                  <span className="flex-1 text-13 text-ink-1 truncate">
                    {it.question_text}
                  </span>
                  {it.fallback && (
                    <span className="font-mono text-10 text-warning flex-none">fallback</span>
                  )}
                  <span className="font-mono text-11 text-ink-3 num flex-none">
                    {it.latency_ms} мс
                  </span>
                </button>
                {isOpen && (
                  <div className="px-3 pt-2 pb-3 bg-surface2">
                    <div className="font-mono text-11 text-ink-3 mb-1">вопрос</div>
                    <div className="text-13 text-ink-1 whitespace-pre-wrap mb-3">
                      {it.question_text}
                    </div>
                    <div className="font-mono text-11 text-ink-3 mb-1">ответ ({it.model})</div>
                    <div className="text-13 text-ink-1 whitespace-pre-wrap">
                      {it.answer_text}
                    </div>
                    {it.external_user_id != null && (
                      <div className="font-mono text-11 text-ink-3 mt-2">
                        user_id: <code className="text-ink-2">{it.external_user_id}</code>
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
