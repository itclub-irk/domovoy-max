import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Api } from "@/lib/api";
import { Modal, ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { cn } from "@/lib/cn";

const DURATIONS: { value: number | null; label: string }[] = [
  { value: 60, label: "1 час" },
  { value: 720, label: "12 часов" },
  { value: 10080, label: "7 суток" },
  { value: null, label: "Бессрочно" },
];

interface Props {
  open: boolean;
  onClose: () => void;
  chatId: string;
  userId: number;
  /** Имя/@username для отображения, если известны. */
  userLabel?: string | null;
  /** Режим «только исключение из чата» (страница «Блокировки», участник уже замьючен). */
  kickOnly?: boolean;
}

/** Диалог ручной блокировки участника чата (спам/реклама — без нарушения по словарю).
 *  Верх: soft-mute на выбранный срок (сообщения удаляются ботом автоматически).
 *  Низ (tenant_admin): полное исключение из чата через MAX API (block=true).
 *  С kickOnly=true остаётся только вторая часть. */
export function BlockUserDialog({ open, onClose, chatId, userId, userLabel, kickOnly }: Props) {
  const qc = useQueryClient();
  const toast = useToast();
  const [duration, setDuration] = useState<number | null>(720);
  const [reason, setReason] = useState("");
  const [kickConfirm, setKickConfirm] = useState(false);

  const applyMut = useMutation({
    mutationFn: () => Api.mutes.apply(chatId, userId, duration, reason || undefined),
    onSuccess: () => {
      toast({ title: "Участник заблокирован", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["mutes"] });
      onClose();
    },
    onError: (e: Error) => toast({ title: "Не удалось заблокировать", body: e.message, kind: "danger" }),
  });

  const kickMut = useMutation({
    mutationFn: () => Api.mutes.kick(chatId, userId, reason || undefined),
    onSuccess: () => {
      toast({ title: "Участник исключён из чата", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["mutes"] });
      setKickConfirm(false);
      onClose();
    },
    onError: (e: Error) => {
      toast({ title: "Не удалось исключить", body: e.message, kind: "danger" });
      setKickConfirm(false);
    },
  });

  const kickSection = (
    <>
      <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-danger">полная блокировка</span>
      <p className="mt-1.5 text-12.5 text-ink-3 leading-[1.5]">
        Исключение из чата через MAX: участник удаляется и не сможет вернуться по ссылке.
        Отменить можно только вручную в клиенте MAX (настройки чата → заблокированные).
      </p>
      <button
        onClick={() => setKickConfirm(true)}
        className="mt-3 px-3 py-1.5 border border-danger text-danger font-medium text-12.5 hover:bg-danger hover:text-paper transition-colors"
      >
        Исключить из чата навсегда
      </button>
    </>
  );

  const reasonInput = (
    <div className="mb-5">
      <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">причина (необязательно)</span>
      <input
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        placeholder="например: рекламная рассылка"
        className="mt-2 w-full h-[42px] px-3 border border-line bg-surface text-13.5 text-ink-1 placeholder:text-ink-4 focus:outline-none focus:border-accent"
      />
    </div>
  );

  return (
    <>
      <Modal open={open} onClose={onClose}>
        <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-1.5">
          {kickOnly ? "Исключить участника из чата" : "Заблокировать участника"}
        </h3>
        <p className="text-13.5 text-ink-2 leading-[1.55] mb-4">
          {userLabel ? <b className="text-ink-1">{userLabel} </b> : null}
          <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">user {userId}</code>
          {!kickOnly && (
            <>
              <br />
              Все его сообщения в этом чате бот будет удалять автоматически, пока блокировка активна.
            </>
          )}
        </p>

        {kickOnly ? (
          <>
            {reasonInput}
            {kickSection}
            <div className="flex justify-end mt-5">
              <button
                onClick={onClose}
                className="px-4 h-[42px] border border-line bg-surface text-ink-2 font-medium text-13 hover:bg-surface2 hover:text-ink-1 hover:border-line-strong"
              >
                Отмена
              </button>
            </div>
          </>
        ) : (
          <>
            <div className="mb-4">
              <span className="font-mono text-11.5 uppercase tracking-[0.04em] text-ink-3">срок блокировки</span>
              <div className="flex mt-2">
                {DURATIONS.map((d) => (
                  <button
                    key={d.label}
                    onClick={() => setDuration(d.value)}
                    className={cn(
                      "px-3 py-1.5 border border-line border-r-0 last:border-r font-medium text-12.5 transition-colors",
                      duration === d.value
                        ? "bg-accent border-accent text-paper"
                        : "bg-surface text-ink-2 hover:bg-surface2",
                    )}
                  >
                    {d.label}
                  </button>
                ))}
              </div>
              {duration === null && (
                <p className="mt-2 font-mono text-11.5 text-ink-3">
                  бессрочная блокировка отображается на странице «Блокировки» как «∞ бессрочно»
                </p>
              )}
            </div>

            {reasonInput}

            <div className="flex justify-end">
              <button
                onClick={onClose}
                className="px-4 h-[42px] border border-line bg-surface text-ink-2 font-medium text-13 hover:bg-surface2 hover:text-ink-1 hover:border-line-strong"
              >
                Отмена
              </button>
              <button
                onClick={() => applyMut.mutate()}
                disabled={applyMut.isPending}
                className="px-4 h-[42px] border border-accent bg-accent text-paper font-medium text-13 hover:opacity-90 disabled:opacity-50"
              >
                {applyMut.isPending ? "Блокирую…" : "Заблокировать"}
              </button>
            </div>

            <Restrict min="tenant_admin">
              <div className="mt-6 pt-4 border-t border-line">{kickSection}</div>
            </Restrict>
          </>
        )}
      </Modal>

      <ConfirmDialog
        open={kickConfirm}
        onClose={() => setKickConfirm(false)}
        onConfirm={() => kickMut.mutate()}
        title="Исключить из чата?"
        confirmLabel={kickMut.isPending ? "Исключаю…" : "Исключить навсегда"}
        body={
          <>
            Участник <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{userId}</code>{" "}
            будет удалён из чата и <b>не сможет вернуться</b>. Снять эту блокировку через админ-консоль нельзя —
            только в клиенте MAX. Действие записывается в audit-лог.
          </>
        }
      />
    </>
  );
}
