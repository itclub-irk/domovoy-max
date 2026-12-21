import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type WhitelistOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

export default function WhitelistPage() {
  const qc = useQueryClient();
  const toast = useToast();
  const q = useQuery({ queryKey: ["whitelist"], queryFn: Api.whitelist.list });
  const [addOpen, setAddOpen] = useState(false);
  const [delTarget, setDelTarget] = useState<WhitelistOut | null>(null);

  const delMut = useMutation({
    mutationFn: (id: string) => Api.whitelist.remove(id),
    onSuccess: () => {
      toast({ title: "Удалено", kind: "ok" });
      setDelTarget(null);
      qc.invalidateQueries({ queryKey: ["whitelist"] });
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  return (
    <>
      <Topbar crumbs={["Модерация", "Белый список"]} />
      <Page>
        <PageHeading
          kicker="Модерация · Исключения"
          title="Белый список"
          tagline={
            <>
              Пользователи, которым правила модерации НЕ применяются. Полезно для старост, председателей
              ТСЖ, операторов УК и самого аккаунта администратора. Нарушения от них всё равно записываются
              в журнал с пометкой <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px">whitelisted=true</code>,
              но санкции не накладываются.
            </>
          }
          aside={<Restrict min="tenant_admin"><Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>Добавить</Button></Restrict>}
        />

        <div className="anim-fade-up d-1">
          <div className="grid grid-cols-[140px_120px_minmax(180px,2fr)_140px_70px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>user_id</span>
            <span>область</span>
            <span>примечание</span>
            <span>добавлено</span>
            <span />
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Белый список пуст</h3>
              <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
                Все участники подчиняются общим правилам модерации.
              </p>
            </div>
          ) : (
            q.data!.map((w) => <Row key={w.id} w={w} onDelete={() => setDelTarget(w)} />)
          )}
        </div>
      </Page>

      <AddModal open={addOpen} onClose={() => setAddOpen(false)} />
      <ConfirmDialog
        open={!!delTarget}
        onClose={() => setDelTarget(null)}
        onConfirm={() => delTarget && delMut.mutate(delTarget.id)}
        title="Удалить из белого списка?"
        confirmLabel={delMut.isPending ? "Удаляю…" : "Удалить"}
        body={
          <>
            Пользователь <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{delTarget?.external_user_id}</code>{" "}
            снова станет subject к правилам модерации.
          </>
        }
      />
    </>
  );
}

function Row({ w, onDelete }: { w: WhitelistOut; onDelete: () => void }) {
  const d = new Date(w.created_at);
  return (
    <div className="group grid grid-cols-[140px_120px_minmax(180px,2fr)_140px_70px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="font-mono text-12.5 text-ink-1 num">{w.external_user_id}</span>
      <span>
        <span className={cn(
          "inline-block font-mono text-11 font-medium px-2 py-px",
          w.scope === "tenant" ? "bg-surface2 text-ink-2" : "bg-accent-soft text-accent",
        )}>
          {w.scope === "tenant" ? "вся организация" : "один чат"}
        </span>
      </span>
      <span className="text-13 text-ink-2">{w.note || <span className="text-ink-4">—</span>}</span>
      <span className="font-mono text-12 text-ink-3 num">
        {d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" })}
      </span>
      <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
        <Restrict min="tenant_admin">
          <button onClick={onDelete} className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-danger">удалить</button>
        </Restrict>
      </span>
    </div>
  );
}

function AddModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [userId, setUserId] = useState("");
  const [note, setNote] = useState("");
  const [chatScope, setChatScope] = useState(false);
  const chats = useQuery({ queryKey: ["chats"], queryFn: () => Api.chats(), enabled: open });
  const [chatId, setChatId] = useState("");

  const mut = useMutation({
    mutationFn: () => Api.whitelist.create({
      external_user_id: Number(userId),
      scope: chatScope && chatId ? "chat" : "tenant",
      chat_id: chatScope && chatId ? chatId : undefined,
      note: note.trim() || undefined,
    }),
    onSuccess: () => {
      toast({ title: "Добавлено в белый список", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["whitelist"] });
      setUserId(""); setNote(""); setChatScope(false); setChatId("");
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить", body: e.message, kind: "danger" }),
  });

  const validId = userId.trim() !== "" && !Number.isNaN(Number(userId));

  return (
    <Modal open={open} onClose={onClose} className="w-[500px]">
      <h2 className="font-semibold text-[22px] -tracking-[0.015em] text-ink-1 mb-1">В белый список</h2>
      <div className="font-mono text-11.5 text-ink-3 mb-6">исключения · demo</div>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">external user_id из MAX</label>
      <input
        autoFocus
        value={userId}
        onChange={(e) => setUserId(e.target.value)}
        placeholder="например: 24650155"
        className="w-full mb-2 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 font-mono focus:border-accent focus:outline-none num"
      />
      <div className="font-mono text-11 text-ink-3 mb-5">
        Можно посмотреть user_id в <em>Модерация / Нарушения</em> или попросить пользователя написать что-нибудь — id увидим в логах.
      </div>

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">область</label>
      <div className="flex mb-5">
        <button
          type="button"
          onClick={() => setChatScope(false)}
          className={cn("flex-1 px-3 py-2.5 border border-line text-13 text-center transition-colors",
            !chatScope ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
        >
          Вся организация
        </button>
        <button
          type="button"
          onClick={() => setChatScope(true)}
          className={cn("flex-1 px-3 py-2.5 border border-line border-l-0 text-13 text-center transition-colors",
            chatScope ? "bg-accent border-accent text-paper" : "bg-surface text-ink-2 hover:bg-surface2")}
        >
          Только один чат
        </button>
      </div>

      {chatScope && (
        <>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">чат</label>
          <select
            value={chatId}
            onChange={(e) => setChatId(e.target.value)}
            className="w-full mb-5 px-3 py-2.5 border border-line bg-surface text-13 text-ink-1"
          >
            <option value="">— выбрать —</option>
            {chats.data?.map((c) => (
              <option key={c.id} value={c.id}>{c.title || "(без названия)"} · {c.external_chat_id}</option>
            ))}
          </select>
        </>
      )}

      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase block mb-2">примечание</label>
      <input
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="кто это и почему в белом списке"
        className="w-full mb-6 px-3 py-2.5 border border-line bg-surface text-14 text-ink-1 focus:border-accent focus:outline-none"
      />

      <div className="flex justify-end">
        <div className="flex">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            sign="+"
            className="border-l-0"
            disabled={!validId || (chatScope && !chatId) || mut.isPending}
            onClick={() => mut.mutate()}
          >
            {mut.isPending ? "…" : "Добавить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
