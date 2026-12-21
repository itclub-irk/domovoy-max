import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type JoinRequestOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Modal } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

type StatusTab = "pending" | "approved" | "rejected" | "all";

const STATUS_LABEL: Record<string, string> = {
  pending: "ожидает",
  approved: "одобрена",
  rejected: "отклонена",
};

export default function JoinRequests() {
  const [tab, setTab] = useState<StatusTab>("pending");

  const reqs = useQuery({
    queryKey: ["region", "join-requests", tab],
    queryFn: () => Api.region.joinRequests.list(tab),
    refetchInterval: 15000,
  });

  return (
    <>
      <Topbar crumbs={["Служба ЖКХ", "Заявки на вступление"]} />
      <Page>
        <PageHeading
          kicker="Служба ЖКХ · Заявки жителей"
          title="Заявки на вступление в чат дома"
          tagline={
            <>
              Житель пишет боту в личку «вступить в чат дома» и отвечает на вопросы
              (ФИО → основание → адрес). Заявка попадает сюда. При одобрении бот добавляет
              жителя в выбранный чат и сообщает ему о решении в личку. Адрес сопоставляется
              с реестром чатов автоматически — проверьте подбор перед одобрением.
            </>
          }
        />

        <div className="anim-fade-up d-1 flex gap-1 border-b border-line mb-2">
          {(["pending", "approved", "rejected", "all"] as StatusTab[]).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={cn(
                "px-3 py-2 text-13 font-mono tracking-[0.02em] border-b-2 -mb-px transition-colors",
                tab === t ? "border-accent text-ink-1" : "border-transparent text-ink-3 hover:text-ink-2",
              )}
            >
              {t === "pending" ? "Ожидают" : t === "approved" ? "Одобренные" : t === "rejected" ? "Отклонённые" : "Все"}
            </button>
          ))}
        </div>

        <div className="anim-fade-up d-2">
          {reqs.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : (reqs.data?.length ?? 0) === 0 ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">
              {tab === "pending" ? "Нет заявок, ожидающих решения." : "Заявок нет."}
            </div>
          ) : (
            reqs.data!.map((r) => <RequestCard key={r.id} req={r} />)
          )}
        </div>
      </Page>
    </>
  );
}

function RequestCard({ req }: { req: JoinRequestOut }) {
  const [approveOpen, setApproveOpen] = useState(false);
  const [rejectOpen, setRejectOpen] = useState(false);

  return (
    <div className="border border-line mb-3 p-4">
      <div className="flex items-start gap-4">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-3 mb-1">
            <span className="text-14 font-medium text-ink-1">{req.full_name}</span>
            <span className={cn(
              "inline-block px-1.5 py-0.5 font-mono text-10.5 border",
              req.status === "pending" && "border-warning text-warning",
              req.status === "approved" && "border-accent text-accent",
              req.status === "rejected" && "border-line text-ink-4",
            )}>
              {STATUS_LABEL[req.status] ?? req.status}
            </span>
            <span className="font-mono text-11 text-ink-4 num">
              {new Date(req.created_at).toLocaleString("ru-RU")}
            </span>
          </div>
          <div className="text-13 text-ink-2 mb-1">
            🏠 {req.address}
            {req.matched_chat_title && (
              <span className="text-ink-3">
                {" "}→ подобран чат: <span className="text-ink-1">«{req.matched_chat_title}»</span>
              </span>
            )}
            {!req.matched_chat_title && req.status === "pending" && (
              <span className="text-warning"> → чат автоматически не подобран, выберите вручную</span>
            )}
          </div>
          <div className="text-12.5 text-ink-3 mb-1">📋 {req.reason}</div>
          <div className="font-mono text-11.5 text-ink-4">
            {req.account_name ? `${req.account_name} · ` : ""}id {req.external_user_id}
            {req.decision_note ? ` · комментарий: ${req.decision_note}` : ""}
          </div>
        </div>
        {req.status === "pending" && (
          <Restrict min="operator">
            <div className="flex gap-2 flex-none">
              <Button variant="primary" onClick={() => setApproveOpen(true)}>Одобрить</Button>
              <Button onClick={() => setRejectOpen(true)}>Отклонить</Button>
            </div>
          </Restrict>
        )}
      </div>
      <ApproveModal req={req} open={approveOpen} onClose={() => setApproveOpen(false)} />
      <RejectModal req={req} open={rejectOpen} onClose={() => setRejectOpen(false)} />
    </div>
  );
}

function ApproveModal({ req, open, onClose }: { req: JoinRequestOut; open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [chatId, setChatId] = useState<string>(req.matched_chat_id ?? "");
  const [note, setNote] = useState("");

  const chats = useQuery({
    queryKey: ["chats", "active"],
    queryFn: () => Api.chats("active"),
    enabled: open,
  });

  const approveMut = useMutation({
    mutationFn: () =>
      Api.region.joinRequests.approve(req.id, {
        chat_id: chatId || undefined,
        note: note.trim() || undefined,
      }),
    onSuccess: () => {
      toast({ title: "Заявка одобрена", body: "Пользователь добавлен в чат и уведомлён в личку", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["region", "join-requests"] });
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось добавить в чат", body: e.message, kind: "danger" }),
  });

  const groupChats = (chats.data ?? []).filter((c) => c.chat_type !== "dialog");

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">
        Одобрить заявку
      </h3>
      <div className="flex flex-col gap-3">
        <div className="text-13 text-ink-2">
          {req.full_name} будет добавлен(а) в выбранный чат. Если у пользователя закрыты
          настройки приватности («Пригласить в чат»), добавление не удастся — попросите его
          открыть и повторите.
        </div>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          чат
          <select
            value={chatId}
            onChange={(e) => setChatId(e.target.value)}
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal font-sans"
          >
            <option value="">— выберите чат —</option>
            {req.matched_chat_id && req.matched_chat_title && (
              <option value={req.matched_chat_id}>«{req.matched_chat_title}» (подобран автоматически)</option>
            )}
            {groupChats
              .filter((c) => c.id !== req.matched_chat_id)
              .map((c) => (
                <option key={c.id} value={c.id}>
                  {c.title || `чат #${c.external_chat_id}`}
                  {c.geo_uk_name ? ` · ${c.geo_uk_name}` : ""}
                </option>
              ))}
          </select>
        </label>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          комментарий жителю (необязательно)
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
            disabled={!chatId || approveMut.isPending}
            onClick={() => approveMut.mutate()}
          >
            {approveMut.isPending ? "Добавляю…" : "Добавить в чат"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

function RejectModal({ req, open, onClose }: { req: JoinRequestOut; open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [note, setNote] = useState("");

  const rejectMut = useMutation({
    mutationFn: () => Api.region.joinRequests.reject(req.id, note.trim() || undefined),
    onSuccess: () => {
      toast({ title: "Заявка отклонена", body: "Пользователь уведомлён в личку", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["region", "join-requests"] });
      setNote("");
      onClose();
    },
    onError: (e: Error) => toast({ title: "Ошибка", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose} className="w-[400px]">
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">
        Отклонить заявку
      </h3>
      <div className="flex flex-col gap-3">
        <div className="text-13 text-ink-2">
          {req.full_name} получит уведомление об отклонении в личку бота.
        </div>
        <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 uppercase">
          причина (необязательно)
          <input
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="например: не подтверждено право собственности"
            className="mt-1 w-full px-2 py-2 border border-line bg-surface text-13 text-ink-1 focus:border-accent focus:outline-none normal-case tracking-normal font-sans"
          />
        </label>
        <div className="flex justify-end gap-2 mt-2">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            disabled={rejectMut.isPending}
            onClick={() => rejectMut.mutate()}
          >
            {rejectMut.isPending ? "Отклоняю…" : "Отклонить"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
