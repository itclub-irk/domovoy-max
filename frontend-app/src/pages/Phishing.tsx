import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type PhishingKind, type PhishingOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

export default function Phishing() {
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["phishing"], queryFn: Api.phishing.list });

  const [addOpen, setAddOpen] = useState(false);
  const [delTarget, setDelTarget] = useState<PhishingOut | null>(null);

  // Test bar state
  const [testUrl, setTestUrl] = useState("");
  const testMut = useMutation({
    mutationFn: (u: string) => Api.phishing.test(u),
  });

  const delMut = useMutation({
    mutationFn: (id: string) => Api.phishing.remove(id),
    onSuccess: () => {
      toast({ title: "Паттерн удалён", kind: "ok" });
      setDelTarget(null);
      qc.invalidateQueries({ queryKey: ["phishing"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  const toggleActive = useMutation({
    mutationFn: ({ id, active }: { id: string; active: boolean }) =>
      Api.phishing.update(id, { active }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["phishing"] }),
  });

  return (
    <>
      <Topbar crumbs={["Модерация", "Фишинг"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Внешние ссылки"
          title="Фишинговые паттерны"
          tagline={
            <>
              Сообщения с URL проходят проверку по этим паттернам. Поддерживаются 3 типа:{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">exact</code> —
              полное совпадение URL,{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">domain</code> —
              совпадение домена (включая поддомены),{" "}
              <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">regex</code> —
              регулярное выражение по полному URL.
            </>
          }
          aside={<Restrict min="tenant_admin"><Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>Добавить паттерн</Button></Restrict>}
        />

        {/* Тестовая площадка */}
        <div className="border border-line bg-surface p-5 mb-8 anim-fade-up d-1">
          <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase mb-3">Проверить URL</div>
          <div className="flex">
            <input
              value={testUrl}
              onChange={(e) => setTestUrl(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && testUrl.trim() && testMut.mutate(testUrl)}
              placeholder="https://подозрительныи-домен.ru/тут-фишинг"
              className="flex-1 h-[42px] px-3.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none font-mono"
            />
            <Button
              variant="primary"
              className="border-l-0"
              disabled={!testUrl.trim() || testMut.isPending}
              onClick={() => testMut.mutate(testUrl)}
            >
              {testMut.isPending ? "Проверяю…" : "Проверить"}
            </Button>
          </div>
          {testMut.data && (
            <div className="mt-4 pt-3 border-t border-line-soft">
              {testMut.data.matched ? (
                <div className="text-13.5 text-danger">
                  <b className="font-medium">⚠ Фишинг найден.</b> Срабатывает паттерн{" "}
                  <code className="font-mono text-[12.5px] bg-paper px-1.5 py-px text-ink-1">{testMut.data.pattern}</code> ({testMut.data.kind})
                </div>
              ) : (
                <div className="text-13.5 text-accent">✓ Чисто. URL не совпадает ни с одним активным паттерном.</div>
              )}
            </div>
          )}
        </div>

        {/* Таблица */}
        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[100px_minmax(280px,2fr)_minmax(180px,1fr)_90px_70px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>тип</span>
            <span>паттерн</span>
            <span>примечание</span>
            <span className="text-center">статус</span>
            <span />
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Паттернов нет</h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                Добавьте первый паттерн или дождитесь seed-загрузки от Заказчика.
              </p>
            </div>
          ) : (
            q.data!.map((p) => (
              <Row
                key={p.id}
                p={p}
                onDelete={() => setDelTarget(p)}
                onToggle={() => toggleActive.mutate({ id: p.id, active: !p.active })}
              />
            ))
          )}
        </div>
      </Page>

      <AddModal open={addOpen} onClose={() => setAddOpen(false)} />

      <ConfirmDialog
        open={!!delTarget}
        onClose={() => setDelTarget(null)}
        onConfirm={() => delTarget && delMut.mutate(delTarget.id)}
        title="Удалить паттерн?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Паттерн <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{delTarget?.pattern}</code>{" "}
            ({delTarget?.kind}) будет удалён. Действие необратимо.
          </>
        }
      />
    </>
  );
}

function Row({ p, onDelete, onToggle }: { p: PhishingOut; onDelete: () => void; onToggle: () => void }) {
  return (
    <div className="group grid grid-cols-[100px_minmax(280px,2fr)_minmax(180px,1fr)_90px_70px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span><KindBadge kind={p.kind} /></span>
      <span className="font-mono text-12.5 text-ink-1 truncate" title={p.pattern}>{p.pattern}</span>
      <span className="text-13 text-ink-3">{p.note || <span className="text-ink-4">—</span>}</span>
      <span className="text-center">
        <Restrict
          min="tenant_admin"
          fallback={
            <span className="font-mono text-11">
              {p.active ? <span className="text-accent">● актив</span> : <span className="text-ink-4">○ выкл</span>}
            </span>
          }
        >
          <button onClick={onToggle} className="font-mono text-11 transition-colors">
            {p.active
              ? <span className="text-accent">● актив</span>
              : <span className="text-ink-4 hover:text-ink-2">○ выкл</span>}
          </button>
        </Restrict>
      </span>
      <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
        <Restrict min="tenant_admin">
          <button onClick={onDelete} className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger">удалить</button>
        </Restrict>
      </span>
    </div>
  );
}

function KindBadge({ kind }: { kind: PhishingKind }) {
  const colors: Record<PhishingKind, string> = {
    exact: "bg-warning/20 text-warning",
    domain: "bg-accent-soft text-accent",
    regex: "bg-danger-soft text-danger",
  };
  return (
    <span className={cn("inline-block font-mono text-11 font-medium px-2 py-px", colors[kind])}>
      {kind}
    </span>
  );
}

function AddModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [pattern, setPattern] = useState("");
  const [kind, setKind] = useState<PhishingKind>("domain");
  const [note, setNote] = useState("");

  const mut = useMutation({
    mutationFn: () => Api.phishing.create({ pattern: pattern.trim(), kind, note: note.trim() || undefined }),
    onSuccess: () => {
      toast({ title: "Паттерн добавлен", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["phishing"] });
      setPattern(""); setNote(""); setKind("domain");
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose} className="w-[540px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-1">Новый паттерн</h2>
      <div className="font-mono text-11.5 text-ink-3 mb-6">антифишинг · demo</div>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">тип</label>
      <div className="flex mb-5">
        {(["domain", "exact", "regex"] as PhishingKind[]).map((k) => (
          <button
            key={k}
            onClick={() => setKind(k)}
            className={cn(
              "flex-1 px-3 py-2.5 border border-line text-13 text-center transition-colors",
              k !== "domain" && "border-l-0",
              kind === k ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2",
            )}
          >
            {k === "domain" ? "Домен" : k === "exact" ? "Точный URL" : "Regex"}
          </button>
        ))}
      </div>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">паттерн</label>
      <input
        autoFocus
        value={pattern}
        onChange={(e) => setPattern(e.target.value)}
        placeholder={
          kind === "domain" ? "phishing-site.ru" :
          kind === "exact" ? "https://полный-url.ru/path" :
          "(?i)bit\\.ly|tinyurl\\.com"
        }
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-mono focus:border-accent focus:outline-none"
      />

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">примечание (необязательно)</label>
      <input
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="зачем добавили, источник"
        className="w-full mb-6 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
      />

      <div className="flex justify-between items-center">
        <span className="font-mono text-11 text-ink-3">
          {kind === "domain" && "ловит фишинг-домен и все его поддомены"}
          {kind === "exact" && "только полное совпадение URL"}
          {kind === "regex" && "Python-regex, проверка через re.search"}
        </span>
        <div className="flex">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            sign="+"
            className="border-l-0"
            disabled={!pattern.trim() || mut.isPending}
            onClick={() => mut.mutate()}
          >
            {mut.isPending ? "…" : "Добавить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
