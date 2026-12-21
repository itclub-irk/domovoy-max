import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import { cn } from "@/lib/cn";

type Variant = "default" | "primary" | "danger";

interface Props extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  /** Глиф слева (`+`, `↑`, `↓`). Опционально. */
  sign?: ReactNode;
}

export const Button = forwardRef<HTMLButtonElement, Props>(
  ({ variant = "default", sign, className, children, ...rest }, ref) => {
    return (
      <button
        ref={ref}
        className={cn(
          "inline-flex items-center gap-2 px-4 h-[42px]",
          "border border-line bg-surface text-ink-2 font-medium text-13",
          "transition-colors duration-200",
          "hover:bg-surface2 hover:text-ink-1 hover:border-line-strong",
          "disabled:opacity-50 disabled:pointer-events-none",
          variant === "primary" && "bg-accent border-accent text-paper hover:bg-accent-2 hover:border-accent-2 hover:text-paper",
          variant === "danger" && "bg-danger border-danger text-paper hover:bg-[#7a241f] hover:border-[#7a241f] hover:text-paper",
          className,
        )}
        {...rest}
      >
        {sign && (
          <span className="font-mono text-[14px] opacity-70 -mr-1">{sign}</span>
        )}
        {children}
      </button>
    );
  },
);
Button.displayName = "Button";

/** Группа кнопок без зазора (для toolbar). */
export function ButtonGroup({ children }: { children: ReactNode }) {
  return (
    <div className="inline-flex *:border-l-0 *:first:border-l hover:*:[&+button]:border-l-line-strong">
      {children}
    </div>
  );
}
