import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type BlacklistEntryOut, type WhitelistMemberOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

type Tab = "whitelist" | "blacklist";

export default function RegionLists() {
  const [tab, setTab] = useState<Tab>("whitelist");
  const [addOpen, setAddOpen] = useState(false);

  return (
    <>
      <Topbar crumbs={["Служба ЖКХ", "Списки участников"]} />
      <Page>
        <PageHeading
          kicker="Служба ЖКХ · Участники"
          title="Списки участников"
          tagline={
            <>
              <b>Whitelist</b> — доверенные лица региона (председатели советов домов, депутаты, сотрудники):
              их законные массовые добавления не попадают в антискам-инциденты.
              <b>Blacklist</b> — заблокированные за скам: при повторном добавлении в любой чат создаётся алерт
              (авто-удаление — опция в настройках, по умолчанию выключено).
            </>
          }
          aside={
            <Restrict min="operator">
              <Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>
                Добавить {tab === "whitelist" ? "в whitelist" : "в blacklist"}
              </Button>
            </Restrict>
          }
        />

        <div className="anim-fade-up d-1 flex gap-1 border-b border-line mb-2">
          {(["whitelist", "blacklist"] as Tab[]).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={cn(
                "px-3 py-2 text-13 font-mono tracking-[0.02em] border-b-2 -mb-px transition-colors",
                tab === t
                  ? "border-accent text-ink-1"
                  : "border-transparent text-ink-3 hover:text-ink-2",
              )}
            >
              {t === "whitelist" ? "Whitelist" : "Blacklist"}
            </button>
          ))}
        </div>

        <div className="anim-fade-up d-2">
          {tab === "whitelist" ? <WhitelistTable /> : <BlacklistTable />}
        </div>
      </Page>

      <AddModal open={addOpen} onClose={() => setAddOpen(false)} tab={tab} />
    </>
  );
}

function WhitelistTable() {
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["region", "whitelist"], queryFn: Api.region.whitelist.list });
  const [delTarget, setDelTarget] = useState<WhitelistMemberOut | null>(null);

  const delMut = useMutation({
    mutationFn: (id: string) => Api.region.whitelist.remove(id),
    onSuccess: () => {
      toast({ title: "Удалено из whitelist", kind: "ok" });
      setDelTarget(null);
      qc.invalidateQueries({ queryKey: ["region", "whitelist"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <div className="grid grid-cols-[130px_minmax(140px,1.2fr)_minmax(140px,1fr)_110px_minmax(160px,1fr)_70px] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
        <span>user_id</span>
        <span>ФИО</span>
        <span>роль</span>
        <span>телефон</span>
        <span>примечание</span>
        <span />
      </div>
      {q.isLoading ? (
        <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
      ) : (q.data?.length ?? 0) === 0 ? (
        <Empty text="Whitelist пуст — все пользователи проходят через антискам-детектор." />
      ) : (
        q.data!.map((w) => (
          <div key={w.id} className="group grid grid-cols-[130px_minmax(140px,1.2fr)_minmax(140px,1fr)_110px_minmax(160px,1fr)_70px] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
            <span className="font-mono text-12.5 text-ink-1 num">{w.external_user_id}</span>
            <span className="text-13 text-ink-1">{w.full_name || <span className="text-ink-4">—</span>}</span>
            <span className="text-13 text-ink-2">{w.role_title || <span className="text-ink-4">—</span>}</span>
            <span className="font-mono text-12 text-ink-2 num">{w.phone || <span className="text-ink-4">—</span>}</span>
            <span className="text-12.5 text-ink-3">{w.note || <span className="text-ink-4">—</span>}</span>
            <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
              <Restrict min="operator">
                <button onClick={() => setDelTarget(w)} className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger">удалить</button>
              </Restrict>
            </span>
          </div>
        ))
      )}
      <ConfirmDialog
        open={!!delTarget}
        onClose={() => setDelTarget(null)}
        onConfirm={() => delTarget && delMut.mutate(delTarget.id)}
        title="Удалить из whitelist?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Пользователь <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{delTarget?.external_user_id}</code>{" "}
            снова будет проверяться антискам-детектором при массовых добавлениях.
          </>
        }
      />
    </>
  );
}

function BlacklistTable() {
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["region", "blacklist"], queryFn: Api.region.blacklist.list });
  const [delTarget, setDelTarget] = useState<BlacklistEntryOut | null>(null);

  const delMut = useMutation({
    mutationFn: (id: string) => Api.region.blacklist.remove(id),
    onSuccess: () => {
      toast({ title: "Удалено из blacklist", kind: "ok" });
      setDelTarget(null);
      qc.invalidateQueries({ queryKey: ["region", "blacklist"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <div className="grid grid-cols-[130px_minmax(160px,1.2fr)_minmax(220px,2fr)_140px_70px] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
        <span>user_id</span>
        <span>имя</span>
        <span>причина</span>
        <span>добавлено</span>
        <span />
      </div>
      {q.isLoading ? (
        <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
      ) : (q.data?.length ?? 0) === 0 ? (
        <Empty text="Blacklist пуст — заблокированных за скам нет." />
      ) : (
        q.data!.map((b) => (
          <div key={b.id} className="group grid grid-cols-[130px_minmax(160px,1.2fr)_minmax(220px,2fr)_140px_70px] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
            <span className="font-mono text-12.5 text-ink-1 num">{b.external_user_id}</span>
            <span className="text-13 text-ink-1">{b.user_name || <span className="text-ink-4">—</span>}</span>
            <span className="text-12.5 text-ink-2 truncate" title={b.reason || undefined}>{b.reason || <span className="text-ink-4">—</span>}</span>
            <span className="font-mono text-12 text-ink-3 num">
              {new Date(b.created_at).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" })}
            </span>
            <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
              <Restrict min="operator">
                <button onClick={() => setDelTarget(b)} className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger">удалить</button>
              </Restrict>
            </span>
          </div>
        ))
      )}
      <ConfirmDialog
        open={!!delTarget}
        onClose={() => setDelTarget(null)}
        onConfirm={() => delTarget && delMut.mutate(delTarget.id)}
        title="Удалить из blacklist?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Пользователь <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{delTarget?.external_user_id}</code>{" "}
            перестанет вызывать алерт при добавлении в чаты.
          </>
        }
      />
    </>
  );
}

function Empty({ text }: { text: string }) {
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">{text}</h3>
    </div>
  );
}

function AddModal({ open, onClose, tab }: { open: boolean; onClose: () => void; tab: Tab }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [userId, setUserId] = useState("");
  const [fullName, setFullName] = useState("");
  const [phone, setPhone] = useState("");
  const [roleTitle, setRoleTitle] = useState("");
  const [note, setNote] = useState("");

  const mut = useMutation({
    mutationFn: async (): Promise<unknown> => tab === "whitelist"
      ? Api.region.whitelist.create({
          external_user_id: Number(userId),
          full_name: fullName.trim() || undefined,
          phone: phone.trim() || undefined,
          role_title: roleTitle.trim() || undefined,
          note: note.trim() || undefined,
        })
      : Api.region.blacklist.create({
          external_user_id: Number(userId),
          user_name: fullName.trim() || undefined,
          reason: note.trim() || undefined,
        }),
    onSuccess: () => {
      toast({ title: tab === "whitelist" ? "Добавлено в whitelist" : "Добавлено в blacklist", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["region", tab] });
      setUserId(""); setFullName(""); setPhone(""); setRoleTitle(""); setNote("");
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить", body: e.message, kind: "danger" }),
  });

  const validId = userId.trim() !== "" && !Number.isNaN(Number(userId));

  return (
    <Modal open={open} onClose={onClose} className="w-[500px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-6">
        {tab === "whitelist" ? "В whitelist" : "В blacklist"}
      </h2>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">external user_id из MAX</label>
      <input
        autoFocus
        value={userId}
        onChange={(e) => setUserId(e.target.value)}
        placeholder="например: 24650155"
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-mono focus:border-accent focus:outline-none num"
      />

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">{tab === "whitelist" ? "ФИО" : "имя"}</label>
      <input
        value={fullName}
        onChange={(e) => setFullName(e.target.value)}
        placeholder={tab === "whitelist" ? "Иван Петров" : "как представляется"}
        className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
      />

      {tab === "whitelist" && (
        <>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">роль / должность</label>
          <input
            value={roleTitle}
            onChange={(e) => setRoleTitle(e.target.value)}
            placeholder="председатель совета дома, депутат…"
            className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
          />
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">телефон</label>
          <input
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            placeholder="+7 9…"
            className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-mono focus:border-accent focus:outline-none num"
          />
        </>
      )}

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">
        {tab === "whitelist" ? "примечание" : "причина"}
      </label>
      <input
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder={tab === "whitelist" ? "кто это и почему доверенный" : "за что заблокирован"}
        className="w-full mb-6 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
      />

      <div className="flex justify-end">
        <div className="flex">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            sign="+"
            className="border-l-0"
            disabled={!validId || mut.isPending}
            onClick={() => mut.mutate()}
          >
            {mut.isPending ? "…" : "Добавить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
