import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type MembersRemoveJob, type MembersTarget, type SegmentFilter } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

function parseUserIds(raw: string): number[] {
  const ids: number[] = [];
  for (const token of raw.split(/[\s,;\n]+/)) {
    if (!token.trim()) continue;
    const n = Number(token.trim());
    if (Number.isInteger(n) && n > 0 && !ids.includes(n)) ids.push(n);
  }
  return ids;
}

export default function MembersRemove() {
  const qc = useQueryClient();
  const toast = useToast();
  const [idsRaw, setIdsRaw] = useState("");
  const [block, setBlock] = useState(false);
  const [kind, setKind] = useState<"all_active" | "segment">("all_active");
  const [segCity, setSegCity] = useState("");
  const [segMunicipality, setSegMunicipality] = useState("");
  const [segDistrict, setSegDistrict] = useState("");
  const [segUk, setSegUk] = useState("");
  const [segTitle, setSegTitle] = useState("");
  const [segGroups, setSegGroups] = useState<string[]>([]);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [jobId, setJobId] = useState<string | null>(null);

  const facets = useQuery({ queryKey: ["region", "geo-facets"], queryFn: Api.region.geoFacets });
  const userIds = useMemo(() => parseUserIds(idsRaw), [idsRaw]);

  const targetPayload = (): MembersTarget =>
    kind === "all_active"
      ? { kind: "all_active" }
      : {
          kind: "segment",
          segment: {
            geo_city: segCity || undefined,
            geo_municipality: segMunicipality || undefined,
            geo_district: segDistrict || undefined,
            geo_uk_name: segUk || undefined,
            title_query: segTitle.trim() || undefined,
            group_ids: segGroups.length ? segGroups : undefined,
          } as SegmentFilter,
        };

  const previewMut = useMutation({
    mutationFn: () => Api.region.members.preview({ user_ids: userIds, target: targetPayload() }),
    onError: (e: Error) => toast({ title: "Не удалось построить предпросмотр", body: e.message, kind: "danger" }),
  });

  const startMut = useMutation({
    mutationFn: () =>
      Api.region.members.start({ user_ids: userIds, block, target: targetPayload() }),
    onSuccess: (meta) => {
      setJobId(meta.job_id);
      setConfirmOpen(false);
      toast({ title: "Удаление запущено", body: `${meta.total_pairs} операций по ${meta.chats_total} чатам`, kind: "ok" });
      qc.invalidateQueries({ queryKey: ["audit"] });
    },
    onError: (e: Error) => { setConfirmOpen(false); toast({ title: "Не удалось запустить", body: e.message, kind: "danger" }); },
  });

  const facetSelect = "w-full px-2 py-2 border border-line bg-surface text-12.5 text-ink-2";
  const segSelect = (value: string, setValue: (v: string) => void, placeholder: string, options: string[]) => (
    <select value={value} onChange={(e) => { setValue(e.target.value); previewMut.reset(); }} className={facetSelect}>
      <option value="">{placeholder}</option>
      {options.map((v) => <option key={v} value={v}>{v}</option>)}
    </select>
  );

  const preview = previewMut.data ?? null;
  const overLimit = preview !== null && preview.pairs > preview.max_pairs;

  return (
    <>
      <Topbar crumbs={["Служба ЖКХ", "Удаление участников"]} />
      <Page>
        <PageHeading
          kicker="Антискам · Ручное действие"
          title="Удаление участников по списку"
          tagline={
            <>
              Массовое удаление списка пользователей из чатов — ручной инструмент оператора поверх
              автодетектора. Каждый чат обрабатывается токеном своего бота.{" "}
              <span className="text-warning">Ban (block) не снимается через MAX API</span> — только
              клиентом MAX админом чата.
            </>
          }
        />

        <div className="anim-fade-up d-1 border border-line p-4 mb-4 max-w-[720px]">
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
            id пользователей ({userIds.length})
          </label>
          <textarea
            value={idsRaw}
            onChange={(e) => { setIdsRaw(e.target.value); previewMut.reset(); }}
            rows={4}
            placeholder="123456 789012&#10;или по одному на строку…"
            className="w-full mb-4 px-3 py-2.5 border border-line bg-surface text-13 font-mono text-ink-1 focus:border-accent focus:outline-none resize-none"
          />

          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">куда</label>
          <div className="flex mb-4">
            <button
              type="button"
              onClick={() => { setKind("all_active"); previewMut.reset(); }}
              className={cn("flex-1 px-3 py-2.5 border border-line text-13 text-center transition-colors",
                kind === "all_active" ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
            >Все активные чаты</button>
            <button
              type="button"
              onClick={() => { setKind("segment"); previewMut.reset(); }}
              className={cn("flex-1 px-3 py-2.5 border border-line border-l-0 text-13 text-center transition-colors",
                kind === "segment" ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
            >По сегменту</button>
          </div>

          {kind === "segment" && (
            <div className="mb-4 border border-line-soft p-3">
              <div className="grid grid-cols-2 gap-2 mb-2">
                {segSelect(segCity, setSegCity, "город — любой", facets.data?.cities || [])}
                {segSelect(segMunicipality, setSegMunicipality, "муниципалитет — любой", facets.data?.municipalities || [])}
                {segSelect(segDistrict, setSegDistrict, "район — любой", facets.data?.districts || [])}
                {segSelect(segUk, setSegUk, "УК — любая", facets.data?.uk_names || [])}
              </div>
              <input
                value={segTitle}
                onChange={(e) => { setSegTitle(e.target.value); previewMut.reset(); }}
                placeholder="подстрока в названии чата (необязательно)"
                className="w-full mb-2 px-2 py-2 border border-line bg-surface text-12.5 text-ink-1 focus:border-accent focus:outline-none"
              />
              <div className="flex flex-wrap gap-1.5">
                {(facets.data?.groups || []).map((g) => {
                  const on = segGroups.includes(g.id);
                  return (
                    <button
                      key={g.id}
                      type="button"
                      onClick={() => { previewMut.reset(); setSegGroups(on ? segGroups.filter((x) => x !== g.id) : [...segGroups, g.id]); }}
                      className={cn(
                        "px-2 py-1 font-mono text-11 border transition-colors",
                        on ? "bg-accent border-accent text-paper" : "bg-surface border-line text-ink-2 hover:bg-surface2",
                      )}
                    >
                      {g.name}
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <label className="flex items-center gap-2 mb-4 cursor-pointer select-none">
            <input type="checkbox" checked={block} onChange={(e) => setBlock(e.target.checked)} className="accent-[var(--accent)]" />
            <span className="text-13 text-ink-2">
              ban (block) — запрет возврата в чат. <span className="text-warning">Не снимается через API.</span>
            </span>
          </label>

          <Restrict min="operator">
            <div className="flex items-center gap-3">
              <Button
                onClick={() => previewMut.mutate()}
                disabled={!userIds.length || previewMut.isPending}
              >
                {previewMut.isPending ? "…" : "Предпросмотр"}
              </Button>
              {preview !== null && (
                <span className="font-mono text-11.5 text-ink-2 num">
                  чатов: {preview.chats_total} · операций: {preview.pairs}
                  {preview.chats_total === 0 && <span className="text-warning"> — не будет запущено</span>}
                  {overLimit && <span className="text-danger"> — больше лимита {preview.max_pairs}, сузьте сегмент</span>}
                </span>
              )}
              <span className="flex-1" />
              <Button
                variant="primary"
                disabled={
                  !userIds.length ||
                  preview === null ||
                  preview.chats_total === 0 ||
                  overLimit ||
                  startMut.isPending
                }
                onClick={() => setConfirmOpen(true)}
              >
                Запустить удаление
              </Button>
            </div>
          </Restrict>
        </div>

        {jobId && <JobProgress jobId={jobId} />}
      </Page>

      <ConfirmDialog
        open={confirmOpen}
        onClose={() => setConfirmOpen(false)}
        onConfirm={() => startMut.mutate()}
        title="Запустить массовое удаление?"
        confirmLabel={startMut.isPending ? "Запускаю…" : "Запустить"}
        body={
          <>
            {userIds.length} пользовател(я/ей) будет удалено из {preview?.chats_total} чатов
            ({preview?.pairs} операций).{" "}
            {block ? (
              <span className="text-danger">Включён ban — возврат запрещён, через API не снимается.</span>
            ) : (
              "Kick без бана — пользователь сможет вернуться по invite-ссылке."
            )}
          </>
        }
      />
    </>
  );
}

function JobProgress({ jobId }: { jobId: string }) {
  const job = useQuery({
    queryKey: ["region", "members", "job", jobId],
    queryFn: () => Api.region.members.status(jobId),
    refetchInterval: (q) => (q.state.data?.status === "running" ? 2000 : false),
  });

  const j: MembersRemoveJob | undefined = job.data;
  const pct = j && j.total_pairs ? Math.round((j.processed / j.total_pairs) * 100) : 0;

  return (
    <div className="anim-fade-up d-2 border border-line p-4 max-w-[720px]">
      <div className="flex items-center justify-between mb-2">
        <span className="font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3">
          задача {jobId.slice(0, 8)}… · {j?.status === "running" ? "выполняется" : j?.status === "done" ? "завершена" : "ошибка"}
        </span>
        <span className="font-mono text-11.5 text-ink-2 num">{j ? `${j.processed}/${j.total_pairs} (${pct}%)` : "…"}</span>
      </div>
      <div className="h-2 bg-surface2 mb-3">
        <div className={cn("h-2 transition-all", j?.status === "failed" ? "bg-danger" : "bg-accent")} style={{ width: `${pct}%` }} />
      </div>
      {j && (
        <div className="font-mono text-12 text-ink-2 num mb-2">
          удалено: <span className="text-accent">{j.kicked}</span> · ошибок:{" "}
          <span className={j.failed ? "text-danger" : ""}>{j.failed}</span>
        </div>
      )}
      {j?.error && <div className="text-12.5 text-danger mb-2">{j.error}</div>}
      {j && j.errors.length > 0 && (
        <div className="max-h-[160px] overflow-y-auto border-t border-line-soft pt-2">
          {j.errors.slice(0, 15).map((e, idx) => (
            <div key={idx} className="font-mono text-11.5 text-ink-3">
              чат {e.chat}{e.user ? ` · user ${e.user}` : ""} — {e.error}
            </div>
          ))}
          {j.errors.length > 15 && (
            <div className="font-mono text-10 text-ink-4 mt-1">…и ещё {j.errors.length - 15} ошибок (см. аудит)</div>
          )}
        </div>
      )}
    </div>
  );
}
