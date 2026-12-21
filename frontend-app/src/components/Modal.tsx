import { useEffect, type ReactNode } from "react";
import { cn } from "@/lib/cn";

interface ModalProps {
  open: boolean;
  onClose: () => void;
  children: ReactNode;
  className?: string;
}

export function Modal({ open, onClose, children, className }: ModalProps) {
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape" && open) onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  return (
    <>
      <div
        className={cn(
          "fixed inset-0 z-50 bg-[rgba(20,22,25,.36)] backdrop-blur-[4px]",
          "transition-opacity duration-200",
          open ? "opacity-100 visible" : "opacity-0 invisible",
        )}
        onClick={onClose}
      />
      <div
        className={cn(
          "fixed top-1/2 left-1/2 z-[51] w-[480px] bg-paper border border-line-strong",
          "px-8 pt-7 pb-6 shadow-[0_12px_40px_rgba(20,22,25,0.12)]",
          "transition-all duration-200",
          open
            ? "opacity-100 visible -translate-x-1/2 -translate-y-1/2"
            : "opacity-0 invisible -translate-x-1/2 -translate-y-[calc(50%-16px)]",
          className,
        )}
      >
        {children}
      </div>
    </>
  );
}

export function ConfirmDialog({
  open,
  onClose,
  onConfirm,
  title,
  body,
  confirmLabel = "Удалить",
}: {
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  body: ReactNode;
  confirmLabel?: string;
}) {
  // Modal уже fixed → служит containing block для absolute-span ниже.
  // НЕ добавляем сюда `relative`, иначе tailwind-merge перебьёт `fixed`.
  return (
    <Modal open={open} onClose={onClose} className="w-[400px] px-7 pt-6 pb-6">
      <span className="absolute top-0 left-0 w-[3px] h-full bg-danger" />
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-1.5">{title}</h3>
      <div className="text-13.5 text-ink-2 leading-[1.55] mb-5">{body}</div>
      <div className="flex justify-end gap-0">
        <button
          onClick={onClose}
          className="px-4 h-[42px] border border-line bg-surface text-ink-2 font-medium text-13 hover:bg-surface2 hover:text-ink-1 hover:border-line-strong"
        >
          Отмена
        </button>
        <button
          onClick={onConfirm}
          className="px-4 h-[42px] border border-danger bg-danger text-paper font-medium text-13 hover:bg-[#7a241f] hover:border-[#7a241f]"
        >
          {confirmLabel}
        </button>
      </div>
    </Modal>
  );
}
