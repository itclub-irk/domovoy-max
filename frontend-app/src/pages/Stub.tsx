import { Topbar, Page } from "@/components/Layout";

export default function Stub({ title, crumbs }: { title: string; crumbs: string[] }) {
  return (
    <>
      <Topbar crumbs={crumbs} />
      <Page>
        <div className="anim-fade-up">
          <div className="font-mono text-11.5 tracking-[0.05em] text-ink-3 mb-3.5">
            {crumbs.slice(0, -1).join(" / ") || "Раздел"}
          </div>
          <h1 className="font-semibold text-44 text-ink-1 mb-4">{title}</h1>
          <p className="max-w-[60ch] text-14.5 text-ink-2 leading-[1.6]">
            Страница будет реализована следующим этапом. API уже готов на бэкенде —
            визуальная часть строится по той же дизайн-системе, что и{" "}
            <strong className="text-ink-1 font-medium">Словарь</strong>.
          </p>
        </div>
      </Page>
    </>
  );
}
