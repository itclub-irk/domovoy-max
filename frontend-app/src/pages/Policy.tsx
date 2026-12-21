import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

type Period = "lifetime" | "month" | "week";
type Action = "warn" | "mute" | "mute_inf";

interface Scale {
  "1": { action: Action; duration_minutes?: number | null };
  "2": { action: Action; duration_minutes?: number | null };
  "3": { action: Action; duration_minutes?: number | null };
  "4": { action: Action; duration_minutes?: number | null };
}

export default function Policy() {
  const qc = useQueryClient();
  const toast = useToast();
  const policy = useQuery({ queryKey: ["policy"], queryFn: Api.policy.get });

  const [period, setPeriod] = useState<Period>("month");
  const [shadow, setShadow] = useState(false);
  const [scale, setScale] = useState<Scale | null>(null);

  useEffect(() => {
    if (!policy.data) return;
    setPeriod(policy.data.period);
    setShadow(policy.data.shadow_mode);
    setScale(normalizeScale(policy.data.mute_scale));
  }, [policy.data]);

  const dirty =
    policy.data &&
    (period !== policy.data.period ||
      shadow !== policy.data.shadow_mode ||
      JSON.stringify(scale) !== JSON.stringify(normalizeScale(policy.data.mute_scale)));

  const save = useMutation({
    mutationFn: () => {
      // Backend знает action: warn | mute. UI-only sentinel "mute_inf"
      // конвертируем обратно в { action: "mute", duration_minutes: null }.
      const out: Record<string, { action: string; duration_minutes?: number | null }> = {};
      if (scale) {
        for (const k of Object.keys(scale) as (keyof Scale)[]) {
          const r = scale[k];
          if (r.action === "mute_inf") out[k] = { action: "mute", duration_minutes: null };
          else out[k] = { action: r.action, duration_minutes: r.duration_minutes };
        }
      }
      return Api.policy.update({
        period,
        shadow_mode: shadow,
        mute_scale: scale ? out : undefined,
      });
    },
    onSuccess: () => {
      toast({ title: "Политика сохранена", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["policy"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  function updateLevel(level: keyof Scale, patch: Partial<Scale[keyof Scale]>) {
    setScale((prev) => (prev ? { ...prev, [level]: { ...prev[level], ...patch } } : prev));
  }

  return (
    <>
      <Topbar crumbs={["Модерация", "Политика"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Нормативная база"
          title="Политика модерации"
          tagline={
            <>
              Прогрессивная шкала санкций и период подсчёта нарушений. Применяется ко всей организации;
              отдельные чаты могут получить override позже. На пилоте — единая для всех чатов.
            </>
          }
        />

        {policy.isLoading ? (
          <div className="font-mono text-13 text-ink-3 py-10">Загрузка…</div>
        ) : !scale ? (
          <div className="font-mono text-13 text-danger py-10">Политика не найдена. Запустите seed_moderation.</div>
        ) : (
          <div className="anim-fade-up d-1 space-y-10 max-w-[800px]">
            {/* Период */}
            <Section title="Период подсчёта нарушений">
              <div className="space-y-2">
                {(
                  [
                    { v: "month", label: "Календарный месяц", hint: "Счётчик обнуляется 1-го числа по часовому поясу организации." },
                    { v: "week", label: "Скользящие 7 дней", hint: "Учёт нарушений только за последнюю неделю." },
                    { v: "lifetime", label: "Пожизненный", hint: "Счётчик не обнуляется. Самая жёсткая политика." },
                  ] as { v: Period; label: string; hint: string }[]
                ).map((o) => (
                  <label
                    key={o.v}
                    className={cn(
                      "flex items-center gap-4 px-4 py-3 border bg-surface cursor-pointer transition-colors",
                      period === o.v ? "border-accent" : "border-line hover:border-line-strong",
                    )}
                  >
                    <span
                      className={cn(
                        "w-4 h-4 rounded-full border-2 flex-none",
                        period === o.v ? "border-accent bg-accent" : "border-line-strong bg-surface",
                      )}
                    />
                    <span className="flex-1">
                      <span className="block text-14 font-medium text-ink-1">{o.label}</span>
                      <span className="block text-12.5 text-ink-3">{o.hint}</span>
                    </span>
                    <input
                      type="radio"
                      name="period"
                      value={o.v}
                      checked={period === o.v}
                      onChange={() => setPeriod(o.v)}
                      className="sr-only"
                    />
                  </label>
                ))}
              </div>
            </Section>

            {/* Шкала */}
            <Section
              title="Прогрессивная шкала санкций"
              hint="Применяется по очереди — N-е нарушение в период даёт уровень N."
            >
              <div className="border border-line">
                {(["1", "2", "3", "4"] as const).map((lvl) => {
                  const rule = scale[lvl];
                  const isMute = rule.action === "mute" || rule.action === "mute_inf";
                  const isInf = rule.action === "mute_inf";
                  return (
                    <div key={lvl} className="grid grid-cols-[60px_140px_1fr] gap-6 items-center px-4 py-3.5 border-b border-line-soft last:border-b-0">
                      <span className="font-mono text-12 text-ink-3">
                        {lvl}-е <span className="text-ink-4">нарушение</span>
                      </span>
                      <select
                        value={isInf ? "mute_inf" : rule.action}
                        onChange={(e) => {
                          const v = e.target.value as Action;
                          if (v === "warn") updateLevel(lvl, { action: "warn", duration_minutes: undefined });
                          else if (v === "mute_inf") updateLevel(lvl, { action: "mute", duration_minutes: null });
                          else updateLevel(lvl, { action: "mute", duration_minutes: rule.duration_minutes ?? 60 });
                        }}
                        className="border border-line bg-surface px-3 py-2 text-13 text-ink-1"
                      >
                        <option value="warn">Предупреждение</option>
                        <option value="mute">Блокировка</option>
                        <option value="mute_inf">Блокировка без срока</option>
                      </select>
                      {isMute && !isInf ? (
                        <div className="flex items-center gap-3">
                          <input
                            type="number"
                            min={1}
                            value={rule.duration_minutes ?? 60}
                            onChange={(e) => updateLevel(lvl, { duration_minutes: Math.max(1, Number(e.target.value) || 1) })}
                            className="w-[120px] border border-line bg-surface px-3 py-2 text-13 font-mono text-ink-1"
                          />
                          <span className="font-mono text-12 text-ink-3">минут</span>
                          <span className="font-mono text-11 text-ink-4 ml-3">≈ {humanDuration(rule.duration_minutes ?? 60)}</span>
                        </div>
                      ) : (
                        <span className="font-mono text-12 text-ink-4">
                          {rule.action === "warn" ? "только сообщение в чат" : "до ручного снятия"}
                        </span>
                      )}
                    </div>
                  );
                })}
              </div>
            </Section>

            {/* Shadow */}
            <Section title="Режим">
              <label
                className={cn(
                  "flex items-center gap-4 px-4 py-3 border cursor-pointer transition-colors",
                  shadow ? "bg-warning/10 border-warning" : "bg-surface border-line hover:border-line-strong",
                )}
              >
                <button
                  type="button"
                  onClick={() => setShadow((v) => !v)}
                  className={cn(
                    "relative w-[34px] h-[18px] border rounded-[9px] transition-colors flex-none",
                    shadow ? "bg-warning/30 border-warning" : "bg-surface2 border-line-strong",
                  )}
                >
                  <span
                    className={cn(
                      "absolute top-px w-[14px] h-[14px] rounded-full transition-all",
                      shadow ? "left-[17px] bg-warning" : "left-px bg-ink-3",
                    )}
                  />
                </button>
                <span className="flex-1">
                  <span className="block text-14 font-medium text-ink-1">Режим наблюдения</span>
                  <span className="block text-12.5 text-ink-3">
                    Бот фиксирует нарушения, но не удаляет сообщения и не накладывает блокировки. Полезно для проверки качества словаря на боевом трафике.
                  </span>
                </span>
              </label>
            </Section>

            <div className="flex justify-end pt-2 gap-0">
              <Button
                disabled={!dirty || save.isPending}
                onClick={() => policy.data && (setPeriod(policy.data.period), setShadow(policy.data.shadow_mode), setScale(normalizeScale(policy.data.mute_scale)))}
              >
                Сбросить
              </Button>
              <Button
                variant="primary"
                disabled={!dirty || save.isPending}
                onClick={() => save.mutate()}
                className="border-l-0"
              >
                {save.isPending ? "Сохраняю…" : "Сохранить"}
              </Button>
            </div>
          </div>
        )}
      </Page>
    </>
  );
}

function Section({ title, hint, children }: { title: string; hint?: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">{title}</div>
      {hint && <div className="text-12.5 text-ink-3 mb-3">{hint}</div>}
      {children}
    </div>
  );
}

function normalizeScale(raw: Record<string, { action: string; duration_minutes?: number | null }>): Scale {
  function norm(r?: { action: string; duration_minutes?: number | null }): Scale["1"] {
    if (!r) return { action: "warn" };
    if (r.action === "mute" && r.duration_minutes == null) return { action: "mute_inf", duration_minutes: null };
    return { action: r.action as Action, duration_minutes: r.duration_minutes };
  }
  return { "1": norm(raw["1"]), "2": norm(raw["2"]), "3": norm(raw["3"]), "4": norm(raw["4"]) };
}

function humanDuration(min: number): string {
  if (min < 60) return `${min} мин`;
  if (min < 24 * 60) return `${Math.round((min / 60) * 10) / 10} ч`;
  return `${Math.round((min / 1440) * 10) / 10} сут`;
}
