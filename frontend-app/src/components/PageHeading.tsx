import { type ReactNode } from "react";

interface Props {
  kicker?: string;
  title: string;
  tagline?: ReactNode;
  aside?: ReactNode;
}

/**
 * Унифицированная шапка страницы — одинаковая для всех админ-экранов.
 */
export function PageHeading({ kicker, title, tagline, aside }: Props) {
  return (
    <div className="grid grid-cols-[1fr_auto] gap-16 items-end mb-10 anim-fade-up">
      <div>
        {kicker && (
          <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
            {kicker}
          </div>
        )}
        <h1 className="font-semibold text-44 text-ink-1 mb-4">{title}</h1>
        {tagline && (
          <p className="max-w-[62ch] text-14.5 text-ink-2 leading-[1.6]">{tagline}</p>
        )}
      </div>
      {aside && (
        <aside className="flex flex-col gap-4 min-w-[240px] pl-8 border-l border-line">
          {aside}
        </aside>
      )}
    </div>
  );
}

export function Stat({
  label,
  value,
  large,
}: {
  label: string;
  value: ReactNode;
  large?: boolean;
}) {
  return (
    <div>
      <div className="font-mono text-11 tracking-[0.04em] text-ink-3 mb-1.5">{label}</div>
      <div
        className={
          large
            ? "font-medium text-ink-1 text-22 num -tracking-[0.015em]"
            : "font-medium text-ink-1 text-14.5 num -tracking-[0.015em]"
        }
      >
        {value}
      </div>
    </div>
  );
}
