import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Api } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { cn } from "@/lib/cn";

export default function Dashboard() {
  const [period, setPeriod] = useState("today");
  const q = useQuery({ queryKey: ["dashboard", period], queryFn: () => Api.dashboard(period) });

  return (
    <>
      <Topbar crumbs={["Дашборд"]} />
      <Page>
        <PageHeading
          kicker="Организация · Обзор"
          title="Дашборд"
          tagline={
            q.data
              ? <>Сводка по организации <b className="text-ink-1 font-medium">{q.data.tenant_name}</b>. Метрики обновляются на каждом запросе.</>
              : "Загрузка…"
          }
          aside={
            <div className="flex">
              {(["today", "week", "month"] as const).map((p, i) => (
                <button
                  key={p}
                  onClick={() => setPeriod(p)}
                  className={cn(
                    "px-3 py-1.5 border border-line font-medium text-12.5 transition-colors",
                    i > 0 && "border-l-0",
                    period === p ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2",
                  )}
                >
                  {p === "today" ? "Сегодня" : p === "week" ? "Неделя" : "Месяц"}
                </button>
              ))}
            </div>
          }
        />

        {!q.data ? (
          <div className="font-mono text-13 text-ink-3 py-10">{q.error ? (q.error as Error).message : "Загрузка…"}</div>
        ) : (
          <div className="anim-fade-up d-1 space-y-10">
            {/* Counters */}
            <div className="grid grid-cols-4 gap-px bg-line border border-line">
              <Counter label="Нарушений" value={q.data.counters.violations_total} sub={`${q.data.counters.violations_deleted} удалено`} />
              <Counter label="Активных блокировок" value={q.data.counters.mutes_active} />
              <Counter label="Срабатываний 112" value={q.data.counters.emergency_triggers} sub="экстренных тем" />
              <Counter label="Рассылок" value={q.data.counters.broadcasts_sent} sub={`${q.data.counters.broadcasts_scheduled} запланировано`} />
            </div>

            <div className="-mt-7 flex justify-end">
              <Link
                to="/analytics"
                className="font-mono text-12 text-ink-3 hover:text-accent transition-colors"
              >
                Подробная аналитика →
              </Link>
            </div>

            {/* Tenant info */}
            <Section title="Организация">
              <div className="grid grid-cols-3 gap-px bg-line border border-line">
                <Counter label="Чатов" value={q.data.chats} small />
                <Counter label="Ботов" value={q.data.bots} small />
                <Counter label="Slug" value={q.data.tenant_slug} small isText />
              </div>
            </Section>

            {/* Alerts */}
            <Section title="Алерты">
              {q.data.alerts.length === 0 ? (
                <div className="px-5 py-6 border border-line bg-surface font-mono text-13 text-ink-3">
                  ✓ Без замечаний — конфигурация консистентна.
                </div>
              ) : (
                <div className="border border-line">
                  {q.data.alerts.map((a, i) => (
                    <div
                      key={i}
                      className={cn(
                        "flex items-center gap-4 px-5 py-3.5 border-b border-line-soft last:border-b-0",
                        a.severity === "warning" && "bg-warning/5",
                        a.severity === "error" && "bg-danger-soft/30",
                      )}
                    >
                      <span className={cn(
                        "font-mono text-11 px-2 py-px",
                        a.severity === "error" ? "bg-danger text-paper" :
                        a.severity === "warning" ? "bg-warning text-paper" :
                        "bg-surface2 text-ink-2",
                      )}>{a.severity}</span>
                      <span className="font-mono text-12 text-ink-3">{a.kind}</span>
                      <span className="text-13 text-ink-1 flex-1">{a.message}</span>
                    </div>
                  ))}
                </div>
              )}
            </Section>
          </div>
        )}
      </Page>
    </>
  );
}

function Counter({ label, value, sub, small, isText }: { label: string; value: number | string; sub?: string; small?: boolean; isText?: boolean }) {
  return (
    <div className="bg-surface px-5 py-5">
      <div className="font-mono text-11 tracking-[0.04em] text-ink-3 uppercase mb-2">{label}</div>
      <div className={cn(
        "font-semibold text-ink-1 -tracking-[0.02em]",
        small ? "text-22" : "text-[40px] leading-none",
        isText && "font-mono text-14.5 font-medium",
      )}>
        {value}
      </div>
      {sub && <div className="font-mono text-11 text-ink-3 mt-1.5">{sub}</div>}
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">{title}</div>
      {children}
    </div>
  );
}
