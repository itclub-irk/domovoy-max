import { useState, type CSSProperties, type ReactNode } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { Api, type StatsCard, type StatsOverviewResponse, type StatsSeries } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { cn } from "@/lib/cn";

const COLORS = {
  accent: "#3e6042",
  accent2: "#2f4f33",
  accentSoft: "#d5ddc8",
  danger: "#8a4338",
  warning: "#856726",
  ink1: "#2a2620",
  ink2: "#4a4439",
  ink3: "#797261",
  ink4: "#9c9583",
  line: "#cfc8b6",
  surface: "#f3eee4",
};

const PERIODS = [7, 30, 90] as const;

const CARD_GROUPS: { title: string; metrics: string[]; cols: string }[] = [
  {
    title: "Охват",
    metrics: ["active_chats", "new_chats", "bots_online", "chats_with_admin", "coverage_ratio"],
    cols: "grid-cols-5",
  },
  {
    title: "Модерация",
    metrics: ["violations_total", "violations_profane", "violations_phishing", "violations_spam"],
    cols: "grid-cols-4",
  },
  {
    title: "Санкции",
    metrics: ["sanctions_warn", "sanctions_mute", "sanctions_kick", "sanctions_ban"],
    cols: "grid-cols-4",
  },
  {
    title: "Рассылки",
    metrics: ["broadcasts_sent", "deliveries_ok", "deliveries_failed"],
    cols: "grid-cols-3",
  },
];

// Для этих метрик рост — плохо: дельта красится в danger, падение — в accent.
const BAD_METRICS = new Set([
  "violations_total",
  "violations_profane",
  "violations_phishing",
  "violations_spam",
  "sanctions_warn",
  "sanctions_mute",
  "sanctions_kick",
  "sanctions_ban",
  "deliveries_failed",
]);

const METRIC_LABEL: Record<string, string> = {
  active_chats: "Активные чаты",
  new_chats: "Новые чаты",
  bots_online: "Боты на связи",
  chats_with_admin: "Чаты с правами бота",
  coverage_ratio: "Покрытие модерацией",
  violations_total: "Нарушения всего",
  violations_profane: "Мат",
  violations_phishing: "Фишинг",
  violations_spam: "Спам-джойны",
  sanctions_warn: "Предупреждения",
  sanctions_mute: "Мьюты",
  sanctions_kick: "Кики",
  sanctions_ban: "Баны",
  broadcasts_sent: "Рассылки отправлены",
  deliveries_ok: "Доставлено",
  deliveries_failed: "Ошибок доставки",
};

type Row = Record<string, string | number>;

function fmtNum(v: number): string {
  return Number.isInteger(v) ? v.toLocaleString("ru-RU") : v.toFixed(1);
}

function fmtValue(metric: string, v: number): string {
  if (metric === "coverage_ratio") return `${(v * 100).toFixed(1)}%`;
  return fmtNum(v);
}

function fmtDelta(metric: string, d: number): string {
  const sign = d > 0 ? "+" : "";
  if (metric === "coverage_ratio") return `${sign}${(d * 100).toFixed(1)} п.п.`;
  return `${sign}${fmtNum(d)}`;
}

function fmtDate(iso: string): string {
  const [y, m, d] = iso.split("-");
  return `${d}.${m}.${y}`;
}

function shortDate(iso: string): string {
  const [, m, d] = iso.split("-");
  return `${d}.${m}`;
}

function toRows(series?: StatsSeries): Row[] {
  return (series?.points ?? []).map((p) => ({ date: shortDate(p.date), ...p.values }));
}

function maxOf(rows: Row[], keys: string[], stacked = false): number {
  let max = 0;
  for (const row of rows) {
    if (stacked) {
      const sum = keys.reduce((acc, k) => acc + (Number(row[k]) || 0), 0);
      if (sum > max) max = sum;
    } else {
      for (const k of keys) {
        const v = Number(row[k]) || 0;
        if (v > max) max = v;
      }
    }
  }
  return max;
}

// При всех нулях график не должен вырождаться в плоскую линию на оси.
function axisMax(rows: Row[], keys: string[], stacked = false): number {
  const m = maxOf(rows, keys, stacked);
  return m <= 0 ? 4 : Math.ceil(m * 1.15);
}

const axisTick = { fill: COLORS.ink3, fontSize: 11 } as const;
const axisLine = { stroke: COLORS.line } as const;

const TOOLTIP_CONTENT_STYLE: CSSProperties = {
  background: COLORS.surface,
  border: `1px solid ${COLORS.line}`,
  borderRadius: 0,
  padding: "6px 10px",
  fontFamily: '"IBM Plex Mono", monospace',
  fontSize: 12,
};
const TOOLTIP_LABEL_STYLE: CSSProperties = {
  color: COLORS.ink1,
  marginBottom: 4,
  fontFamily: '"IBM Plex Mono", monospace',
  fontSize: 11,
};
const TOOLTIP_ITEM_STYLE: CSSProperties = { color: COLORS.ink2, padding: 0 };
const LEGEND_STYLE: CSSProperties = {
  paddingTop: 8,
  fontSize: 11,
  fontFamily: '"IBM Plex Mono", monospace',
  color: COLORS.ink3,
};

export default function Analytics() {
  const [days, setDays] = useState(30);
  const q = useQuery({
    queryKey: ["stats-overview", days],
    queryFn: () => Api.statsOverview(days),
    placeholderData: keepPreviousData,
  });

  const data = q.data;
  const cardByMetric = new Map<string, StatsCard>((data?.cards ?? []).map((c) => [c.metric, c]));
  const labelOf = (metric: string) => cardByMetric.get(metric)?.label ?? METRIC_LABEL[metric] ?? metric;
  const seriesOf = (key: string) => data?.series.find((s) => s.key === key);

  const coverage = toRows(seriesOf("coverage"));
  const violations = toRows(seriesOf("violations"));
  const sanctions = toRows(seriesOf("sanctions"));
  const broadcasts = toRows(seriesOf("broadcasts"));

  return (
    <>
      <Topbar crumbs={["Аналитика"]} />
      <Page>
        <PageHeading
          kicker="Организация · Аналитика"
          title="Аналитика"
          tagline={
            data ? (
              <>
                Период{" "}
                <b className="text-ink-1 font-medium">
                  {fmtDate(data.period.date_from)} — {fmtDate(data.period.date_to)}
                </b>
                . Сравнение с предыдущими {data.period.days} днями.
              </>
            ) : (
              "Загрузка…"
            )
          }
          aside={
            <div className="flex">
              {PERIODS.map((p, i) => (
                <button
                  key={p}
                  onClick={() => setDays(p)}
                  className={cn(
                    "px-3 py-1.5 border border-line font-medium text-12.5 transition-colors",
                    i > 0 && "border-l-0",
                    days === p ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2",
                  )}
                >
                  {p} дней
                </button>
              ))}
            </div>
          }
        />

        {!data ? (
          <div className="font-mono text-13 text-ink-3 py-10">
            {q.error ? (q.error as Error).message : "Загрузка…"}
          </div>
        ) : (
          <div className="anim-fade-up d-1 space-y-10">
            {CARD_GROUPS.map((group) => (
              <Section key={group.title} title={group.title}>
                <div className={cn("grid gap-px bg-line border border-line", group.cols)}>
                  {group.metrics.map((metric) => {
                    const card = cardByMetric.get(metric);
                    if (!card) return null;
                    return <MetricCard key={metric} card={card} invert={BAD_METRICS.has(metric)} />;
                  })}
                </div>
              </Section>
            ))}

            <ChartCard title="Охват" subtitle="Активные чаты и чаты с правами бота — линиями, новые чаты — столбцами (правая ось)">
              <ResponsiveContainer width="100%" height={260}>
                <ComposedChart data={coverage} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                  <CartesianGrid stroke={COLORS.line} strokeDasharray="2 4" vertical={false} />
                  <XAxis
                    dataKey="date"
                    tick={axisTick}
                    axisLine={axisLine}
                    tickLine={false}
                    interval="preserveStartEnd"
                    minTickGap={24}
                  />
                  <YAxis
                    yAxisId="left"
                    width={36}
                    allowDecimals={false}
                    tick={axisTick}
                    axisLine={false}
                    tickLine={false}
                    domain={[0, axisMax(coverage, ["active_chats", "chats_with_admin"])]}
                  />
                  <YAxis
                    yAxisId="right"
                    orientation="right"
                    width={36}
                    allowDecimals={false}
                    tick={{ fill: COLORS.ink4, fontSize: 11 }}
                    axisLine={false}
                    tickLine={false}
                    domain={[0, axisMax(coverage, ["new_chats"])]}
                  />
                  <Tooltip
                    contentStyle={TOOLTIP_CONTENT_STYLE}
                    labelStyle={TOOLTIP_LABEL_STYLE}
                    itemStyle={TOOLTIP_ITEM_STYLE}
                  />
                  <Legend iconType="square" iconSize={9} wrapperStyle={LEGEND_STYLE} />
                  <Bar
                    yAxisId="right"
                    dataKey="new_chats"
                    name={labelOf("new_chats")}
                    fill={COLORS.accentSoft}
                    stroke={COLORS.accent}
                    strokeWidth={1}
                    maxBarSize={18}
                  />
                  <Line
                    yAxisId="left"
                    type="monotone"
                    dataKey="active_chats"
                    name={labelOf("active_chats")}
                    stroke={COLORS.accent}
                    strokeWidth={2}
                    dot={false}
                    activeDot={{ r: 3 }}
                  />
                  <Line
                    yAxisId="left"
                    type="monotone"
                    dataKey="chats_with_admin"
                    name={labelOf("chats_with_admin")}
                    stroke={COLORS.accent2}
                    strokeWidth={1.5}
                    strokeDasharray="4 3"
                    dot={false}
                    activeDot={{ r: 3 }}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </ChartCard>

            <div className="grid grid-cols-2 gap-5">
              <ChartCard title="Нарушения" subtitle="По типам, в день (stacked)">
                <ResponsiveContainer width="100%" height={240}>
                  <BarChart data={violations} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                    <CartesianGrid stroke={COLORS.line} strokeDasharray="2 4" vertical={false} />
                    <XAxis
                      dataKey="date"
                      tick={axisTick}
                      axisLine={axisLine}
                      tickLine={false}
                      interval="preserveStartEnd"
                      minTickGap={20}
                    />
                    <YAxis
                      width={36}
                      allowDecimals={false}
                      tick={axisTick}
                      axisLine={false}
                      tickLine={false}
                      domain={[0, axisMax(violations, ["violations_profane", "violations_phishing", "violations_spam"], true)]}
                    />
                    <Tooltip
                      contentStyle={TOOLTIP_CONTENT_STYLE}
                      labelStyle={TOOLTIP_LABEL_STYLE}
                      itemStyle={TOOLTIP_ITEM_STYLE}
                    />
                    <Legend iconType="square" iconSize={9} wrapperStyle={LEGEND_STYLE} />
                    <Bar
                      stackId="violations"
                      dataKey="violations_profane"
                      name={labelOf("violations_profane")}
                      fill={COLORS.accent}
                      maxBarSize={22}
                    />
                    <Bar
                      stackId="violations"
                      dataKey="violations_phishing"
                      name={labelOf("violations_phishing")}
                      fill={COLORS.danger}
                      maxBarSize={22}
                    />
                    <Bar
                      stackId="violations"
                      dataKey="violations_spam"
                      name={labelOf("violations_spam")}
                      fill={COLORS.warning}
                      maxBarSize={22}
                    />
                  </BarChart>
                </ResponsiveContainer>
              </ChartCard>

              <ChartCard title="Санкции" subtitle="По типам, в день (stacked)">
                <ResponsiveContainer width="100%" height={240}>
                  <BarChart data={sanctions} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                    <CartesianGrid stroke={COLORS.line} strokeDasharray="2 4" vertical={false} />
                    <XAxis
                      dataKey="date"
                      tick={axisTick}
                      axisLine={axisLine}
                      tickLine={false}
                      interval="preserveStartEnd"
                      minTickGap={20}
                    />
                    <YAxis
                      width={36}
                      allowDecimals={false}
                      tick={axisTick}
                      axisLine={false}
                      tickLine={false}
                      domain={[0, axisMax(sanctions, ["sanctions_warn", "sanctions_mute", "sanctions_kick", "sanctions_ban"], true)]}
                    />
                    <Tooltip
                      contentStyle={TOOLTIP_CONTENT_STYLE}
                      labelStyle={TOOLTIP_LABEL_STYLE}
                      itemStyle={TOOLTIP_ITEM_STYLE}
                    />
                    <Legend iconType="square" iconSize={9} wrapperStyle={LEGEND_STYLE} />
                    <Bar
                      stackId="sanctions"
                      dataKey="sanctions_warn"
                      name={labelOf("sanctions_warn")}
                      fill={COLORS.warning}
                      maxBarSize={22}
                    />
                    <Bar
                      stackId="sanctions"
                      dataKey="sanctions_mute"
                      name={labelOf("sanctions_mute")}
                      fill={COLORS.accent}
                      maxBarSize={22}
                    />
                    <Bar
                      stackId="sanctions"
                      dataKey="sanctions_kick"
                      name={labelOf("sanctions_kick")}
                      fill={COLORS.accent2}
                      maxBarSize={22}
                    />
                    <Bar
                      stackId="sanctions"
                      dataKey="sanctions_ban"
                      name={labelOf("sanctions_ban")}
                      fill={COLORS.danger}
                      maxBarSize={22}
                    />
                  </BarChart>
                </ResponsiveContainer>
              </ChartCard>
            </div>

            <ChartCard title="Рассылки" subtitle="Доставлено и ошибки — столбцами, отправленные рассылки — линией">
              <ResponsiveContainer width="100%" height={260}>
                <ComposedChart data={broadcasts} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                  <CartesianGrid stroke={COLORS.line} strokeDasharray="2 4" vertical={false} />
                  <XAxis
                    dataKey="date"
                    tick={axisTick}
                    axisLine={axisLine}
                    tickLine={false}
                    interval="preserveStartEnd"
                    minTickGap={24}
                  />
                  <YAxis
                    width={36}
                    allowDecimals={false}
                    tick={axisTick}
                    axisLine={false}
                    tickLine={false}
                    domain={[0, axisMax(broadcasts, ["deliveries_ok", "deliveries_failed", "broadcasts_sent"])]}
                  />
                  <Tooltip
                    contentStyle={TOOLTIP_CONTENT_STYLE}
                    labelStyle={TOOLTIP_LABEL_STYLE}
                    itemStyle={TOOLTIP_ITEM_STYLE}
                  />
                  <Legend iconType="square" iconSize={9} wrapperStyle={LEGEND_STYLE} />
                  <Bar dataKey="deliveries_ok" name={labelOf("deliveries_ok")} fill={COLORS.accent} maxBarSize={18} />
                  <Bar
                    dataKey="deliveries_failed"
                    name={labelOf("deliveries_failed")}
                    fill={COLORS.danger}
                    maxBarSize={18}
                  />
                  <Line
                    type="monotone"
                    dataKey="broadcasts_sent"
                    name={labelOf("broadcasts_sent")}
                    stroke={COLORS.ink2}
                    strokeWidth={1.75}
                    dot={false}
                    activeDot={{ r: 3 }}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </ChartCard>
          </div>
        )}
      </Page>
    </>
  );
}

function MetricCard({ card, invert }: { card: StatsCard; invert: boolean }) {
  const flat = Math.abs(card.delta) < 1e-9;
  const good = invert ? card.delta < 0 : card.delta > 0;
  const color = flat ? "text-ink-4" : good ? "text-accent" : "text-danger";
  const arrow = flat ? "→" : card.delta > 0 ? "↑" : "↓";
  return (
    <div className="bg-surface px-5 py-5">
      <div className="font-mono text-10 tracking-[0.04em] text-ink-3 uppercase mb-2 leading-tight">
        {card.label}
      </div>
      <div className="font-semibold text-ink-1 -tracking-[0.02em] text-[32px] leading-none num">
        {fmtValue(card.metric, card.value)}
      </div>
      <div className="mt-2.5 flex items-baseline gap-1.5">
        <span className={cn("font-mono text-11.5 num", color)}>
          {arrow} {fmtDelta(card.metric, card.delta)}
        </span>
        <span className="font-mono text-10 text-ink-4 num">
          {card.delta_pct === null ? "нет базы" : `${card.delta_pct > 0 ? "+" : ""}${card.delta_pct.toFixed(1)}%`}
        </span>
      </div>
    </div>
  );
}

function ChartCard({ title, subtitle, children }: { title: string; subtitle?: string; children: ReactNode }) {
  return (
    <div className="border border-line bg-surface">
      <div className="px-5 py-4 border-b border-line-soft">
        <div className="text-13.5 font-medium text-ink-1">{title}</div>
        {subtitle && <div className="font-mono text-11 text-ink-3 mt-1">{subtitle}</div>}
      </div>
      <div className="p-4 pl-2">{children}</div>
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div>
      <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">{title}</div>
      {children}
    </div>
  );
}
