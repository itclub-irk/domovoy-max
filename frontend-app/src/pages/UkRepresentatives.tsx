import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type UkRepOut, type UkRepSyncJob } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

export default function UkRepresentatives() {
  const [ukFilter, setUkFilter] = useState("");
  const [showInactive, setShowInactive] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [syncJobId, setSyncJobId] = useState<string | null>(null);
  const [syncOpen, setSyncOpen] = useState(false);

  const facets = useQuery({ queryKey: ["region", "geo-facets"], queryFn: Api.region.geoFacets });
  const reps = useQuery({
    queryKey: ["region", "uk-reps", ukFilter, showInactive],
    queryFn: () =>
      Api.region.ukReps.list({
        uk_name: ukFilter || undefined,
        active: showInactive ? undefined : true,
      }),
  });

  const toast = useToast();
  const syncMut = useMutation({
    mutationFn: (payload: { uk_names?: string[]; remove_deactivated: boolean }) =>
      Api.region.ukReps.sync(payload),
    onSuccess: (meta) => {
      setSyncJobId(meta.job_id);
      setSyncOpen(false);
      toast({
        title: "Синхронизация запущена",
        body: `${meta.reps_total} представителей × ${meta.chats_total} чатов`,
        kind: "ok",
      });
    },
    onError: (e: Error) => {
      setSyncOpen(false);
      toast({ title: "Не удалось запустить синхронизацию", body: e.message, kind: "danger" });
    },
  });

  return (
    <>
      <Topbar crumbs={["Служба ЖКХ", "Представители УК"]} />
      <Page>
        <PageHeading
          kicker="Служба ЖКХ · Представители УК"
          title="Представители УК"
          tagline={
            <>
              Реестр сотрудников управляющих компаний. Синхронизация добавляет активных
              представителей во все чаты их УК (привязка — поле «УК» чатов из реестра) и назначает
              их администраторами; убывших (снята галка «активен») — удаляет из чатов.
              Реестр ведётся вручную или импортом CSV (колонки: uk_name, user_id, full_name).
            </>
          }
          aside={
            <Restrict min="operator">
              <div className="flex gap-2">
                <Button onClick={() => setImportOpen(true)}>Импорт CSV</Button>
                <Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>
                  Добавить представителя
                </Button>
                <Button
                  variant="primary"
                  onClick={() => setSyncOpen(true)}
                  disabled={syncMut.isPending}
                >
                  Синхронизировать с чатами
                </Button>
              </div>
            </Restrict>
          }
        />

        <div className="anim-fade-up d-1 flex items-center gap-3 mb-2">
          <select
            value={ukFilter}
            onChange={(e) => setUkFilter(e.target.value)}
            className="px-2 py-2 border border-line bg-surface text-12.5 text-ink-2 min-w-[260px]"
          >
            <option value="">Все УК</option>
            {(facets.data?.uk_names || []).map((u) => (
              <option key={u} value={u}>{u}</option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => setShowInactive((v) => !v)}
            className="text-12.5 text-ink-3 hover:text-accent transition-colors"
          >
            {showInactive ? "скрыть убывших" : "показать убывших"}
          </button>
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[minmax(160px,1.2fr)_130px_minmax(140px,1fr)_90px_80px_minmax(140px,1fr)_110px] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>УК</span>
            <span>user_id</span>
            <span>ФИО</span>
            <span>админ</span>
            <span>статус</span>
            <span>примечание</span>
            <span />
          </div>
          {reps.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : (reps.data?.length ?? 0) === 0 ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">
              Реестр пуст — добавьте представителей вручную или импортом CSV.
            </div>
          ) : (
            reps.data!.map((r) => <RepRow key={r.id} rep={r} />)
          )}
        </div>

        {syncJobId && <SyncJobProgress jobId={syncJobId} />}
      </Page>

      <AddRepModal open={addOpen} onClose={() => setAddOpen(false)} ukNames={facets.data?.uk_names || []} />
      <ImportModal open={importOpen} onClose={() => setImportOpen(false)} />
      <ConfirmDialog
        open={syncOpen}
        onClose={() => setSyncOpen(false)}
        onConfirm={() =>
          syncMut.mutate({
            uk_names: ukFilter ? [ukFilter] : undefined,
            remove_deactivated: true,
          })
        }
        title="Запустить синхронизацию?"
        confirmLabel={syncMut.isPending ? "Запускаю…" : "Запустить"}
        body={
          <>
            Активные представители {ukFilter ? `УК «${ukFilter}»` : "всех УК"} будут добавлены
            в чаты своей УК и назначены администраторами; убывшие — удалены из чатов.{" "}
            Пользователям с закрытыми настройками приватности добавление не удастся — они попадут
            в отчёт об ошибках.
          </>
        }
      />
    </>
  );
}

function RepRow({ rep }: { rep: UkRepOut }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [delOpen, setDelOpen] = useState(false);

  const toggleMut = useMutation({
    mutationFn: () => Api.region.ukReps.update(rep.id, { is_active: !rep.is_active }),
    onSuccess: () => {
      toast({ title: rep.is_active ? "Представитель деактивирован" : "Представитель активирован", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["region", "uk-reps"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  const delMut = useMutation({
    mutationFn: () => Api.region.ukReps.remove(rep.id),
    onSuccess: () => {
      toast({ title: "Удалён из реестра", kind: "ok" });
      setDelOpen(false);
      qc.invalidateQueries({ queryKey: ["region", "uk-reps"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  return (
    <div className="group grid grid-cols-[minmax(160px,1.2fr)_130px_minmax(140px,1fr)_90px_80px_minmax(140px,1fr)_110px] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="text-13 text-ink-1 truncate" title={rep.uk_name}>{rep.uk_name}</span>
      <span className="font-mono text-12.5 text-ink-1 num">{rep.external_user_id}</span>
      <span className="text-13 text-ink-2">{rep.full_name || <span className="text-ink-4">—</span>}</span>
      <span className="font-mono text-11.5 text-ink-3">{rep.make_admin ? "да" : "нет"}</span>
      <span>
        <span className={cn(
          "inline-block px-1.5 py-0.5 font-mono text-10.5 border",
          rep.is_active ? "border-accent text-accent" : "border-line text-ink-4",
        )}>
          {rep.is_active ? "активен" : "убыл"}
        </span>
      </span>
      <span className="text-12.5 text-ink-3">{rep.note || <span className="text-ink-4">—</span>}</span>
      <span className="flex justify-end gap-2 opacity-0 group-hover:opacity-100 transition-opacity">
        <Restrict min="operator">
          <button
            onClick={() => toggleMut.mutate()}
            className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-accent"
          >
            {rep.is_active ? "деактивировать" : "активировать"}
          </button>
          <button
            onClick={() => setDelOpen(true)}
            className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger"
          >
            удалить
          </button>
        </Restrict>
      </span>
      <ConfirmDialog
        open={delOpen}
        onClose={() => setDelOpen(false)}
        onConfirm={() => delMut.mutate()}
        title="Удалить из реестра?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            {rep.full_name || rep.external_user_id} ({rep.uk_name}) будет удалён из реестра.
            Из чатов он при этом не удаляется — для этого используйте синхронизацию
            (деактивируйте и запустите её) или «Удаление участников».
          </>
        }
      />
    </div>
  );
}

function AddRepModal({ open, onClose, ukNames }: { open: boolean; onClose: () => void; ukNames: string[] }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [ukName, setUkName] = useState("");
  const [userId, setUserId] = useState("");
  const [fullName, setFullName] = useState("");
  const [makeAdmin, setMakeAdmin] = useState(true);
  const [note, setNote] = useState("");

  const createMut = useMutation({
    mutationFn: () =>
      Api.region.ukReps.create({
        uk_name: ukName.trim(),
        external_user_id: Number(userId),
        full_name: fullName.trim() || null,
        make_admin: makeAdmin,
        note: note.trim() || null,
      }),
    onSuccess: () => {
      toast({ title: "Представитель добавлен", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["region", "uk-reps"] });
      setUkName(""); setUserId(""); setFullName(""); setNote("");
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить", body: e.message, kind: "danger" }),
  });

  const valid = ukName.trim().length > 0 && /^\d+$/.test(userId.trim());

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">
        Добавить представителя УК
      </h3>
      <div className="flex flex-col gap-3">
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          УК (как в реестре чатов)
          <input
            value={ukName}
            onChange={(e) => setUkName(e.target.value)}
            list="uk-names-list"
            placeholder="УК «Пример»"
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal font-sans"
          />
          <datalist id="uk-names-list">
            {ukNames.map((u) => <option key={u} value={u} />)}
          </datalist>
        </label>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          user_id в MAX
          <input
            value={userId}
            onChange={(e) => setUserId(e.target.value)}
            placeholder="123456789"
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 font-mono text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal"
          />
        </label>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          ФИО (необязательно)
          <input
            value={fullName}
            onChange={(e) => setFullName(e.target.value)}
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal font-sans"
          />
        </label>
        <label className="flex items-center gap-2 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={makeAdmin}
            onChange={(e) => setMakeAdmin(e.target.checked)}
            className="accent-[var(--accent)]"
          />
          <span className="text-13 text-ink-2">назначать администратором чатов УК</span>
        </label>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          примечание (необязательно)
          <input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal font-sans"
          />
        </label>
        <div className="flex justify-end gap-2 mt-2">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            disabled={!valid || createMut.isPending}
            onClick={() => createMut.mutate()}
          >
            {createMut.isPending ? "Сохраняю…" : "Добавить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

function ImportModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [csvText, setCsvText] = useState("");
  const [mode, setMode] = useState<"merge" | "replace">("merge");

  const importMut = useMutation({
    mutationFn: () => Api.region.ukReps.importCsv(csvText, mode),
    onSuccess: (res) => {
      toast({
        title: "Импорт завершён",
        body: `добавлено: ${res.created}, обновлено: ${res.updated}` +
          (res.deactivated ? `, деактивировано: ${res.deactivated}` : "") +
          (res.errors.length ? `, ошибок: ${res.errors.length}` : ""),
        kind: res.errors.length ? "info" : "ok",
      });
      qc.invalidateQueries({ queryKey: ["region", "uk-reps"] });
      if (!res.errors.length) {
        setCsvText("");
        onClose();
      }
    },
    onError: (e: Error) => toast({ title: "Ошибка импорта", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">
        Импорт реестра представителей (CSV)
      </h3>
      <div className="flex flex-col gap-3">
        <div className="text-12.5 text-ink-3">
          Колонки: <span className="font-mono text-ink-1">uk_name, user_id, full_name</span>{" "}
          (full_name необязательна; разделитель — запятая или точка с запятой, первая строка —
          заголовок). <span className="font-mono">uk_name</span> должен совпадать с полем «УК»
          чатов из реестра заказчика.
        </div>
        <textarea
          value={csvText}
          onChange={(e) => setCsvText(e.target.value)}
          rows={8}
          placeholder={"uk_name;user_id;full_name\nУК «Пример»;123456789;Иванов Иван"}
          className="w-full px-3 py-2.5 border border-line bg-surface text-12.5 font-mono text-ink-1 focus:border-accent focus:outline-none resize-none"
        />
        <label className="flex items-center gap-2 cursor-pointer select-none">
          <input
            type="checkbox"
            checked={mode === "replace"}
            onChange={(e) => setMode(e.target.checked ? "replace" : "merge")}
            className="accent-[var(--accent)]"
          />
          <span className="text-13 text-ink-2">
            режим replace: деактивировать представителей этих УК, которых нет в файле
          </span>
        </label>
        {importMut.data && importMut.data.errors.length > 0 && (
          <div className="max-h-[120px] overflow-y-auto border border-line-soft p-2">
            {importMut.data.errors.map((e, i) => (
              <div key={i} className="font-mono text-11.5 text-danger">{e}</div>
            ))}
          </div>
        )}
        <div className="flex justify-end gap-2 mt-2">
          <Button onClick={onClose}>Закрыть</Button>
          <Button
            variant="primary"
            disabled={!csvText.trim() || importMut.isPending}
            onClick={() => importMut.mutate()}
          >
            {importMut.isPending ? "Импортирую…" : "Импортировать"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

function SyncJobProgress({ jobId }: { jobId: string }) {
  const job = useQuery({
    queryKey: ["region", "uk-reps", "sync", jobId],
    queryFn: () => Api.region.ukReps.syncStatus(jobId),
    refetchInterval: (q) => (q.state.data?.status === "running" ? 2000 : false),
  });

  const j: UkRepSyncJob | undefined = job.data;

  return (
    <div className="anim-fade-up d-3 border border-line p-4 mt-4">
      <div className="flex items-center justify-between mb-2">
        <span className="font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3">
          синхронизация {jobId.slice(0, 8)}… ·{" "}
          {j?.status === "running" ? "выполняется" : j?.status === "done" ? "завершена" : "ошибка"}
        </span>
        <span className="font-mono text-11.5 text-ink-2 num">
          {j ? `${j.processed} операций` : "…"}
        </span>
      </div>
      {j && (
        <div className="font-mono text-12 text-ink-2 num mb-2">
          добавлено: <span className="text-accent">{j.added}</span> · назначено админами:{" "}
          <span className="text-accent">{j.promoted}</span> · уже на месте: {j.already} ·
          удалено убывших: {j.removed} · ошибок:{" "}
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
            <div className="font-mono text-10 text-ink-4 mt-1">
              …и ещё {j.errors.length - 15} ошибок (см. аудит)
            </div>
          )}
        </div>
      )}
    </div>
  );
}
