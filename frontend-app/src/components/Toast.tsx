import { createContext, useCallback, useContext, useState, type ReactNode } from "react";
import { cn } from "@/lib/cn";

export type ToastKind = "info" | "ok" | "danger";
export interface ToastInput {
  title: string;
  body?: ReactNode;
  kind?: ToastKind;
}
interface ToastItem extends ToastInput {
  id: number;
}

interface ToastCtx {
  toast: (t: ToastInput) => void;
}

const Ctx = createContext<ToastCtx | null>(null);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);

  const toast = useCallback((t: ToastInput) => {
    const id = Date.now() + Math.random();
    setItems((arr) => [...arr, { ...t, id }]);
    window.setTimeout(() => {
      setItems((arr) => arr.filter((x) => x.id !== id));
    }, 4000);
  }, []);

  return (
    <Ctx.Provider value={{ toast }}>
      {children}
      <div className="fixed bottom-7 right-7 z-[70] flex max-w-[380px] flex-col gap-2 pointer-events-none">
        {items.map((t) => (
          <div
            key={t.id}
            className={cn(
              "bg-paper border border-line-strong border-l-[3px] px-4 py-3 min-w-[280px]",
              "text-13 text-ink-2 leading-[1.55] shadow-[0_4px_16px_rgba(42,38,32,0.10)]",
              "animate-[fade-up_240ms_ease-out]",
              t.kind === "ok" && "border-l-accent",
              t.kind === "danger" && "border-l-danger",
              (t.kind === "info" || !t.kind) && "border-l-ink-3",
            )}
          >
            <b className="block mb-1 font-medium text-ink-1 text-13.5">{t.title}</b>
            {t.body}
          </div>
        ))}
      </div>
    </Ctx.Provider>
  );
}

export function useToast() {
  const v = useContext(Ctx);
  if (!v) throw new Error("useToast must be used inside <ToastProvider>");
  return v.toast;
}
