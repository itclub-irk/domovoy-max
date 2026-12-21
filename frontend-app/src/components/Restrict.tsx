/**
 * <Restrict min="tenant_admin">...</Restrict> — рендерит детей только если у
 * текущего пользователя роль >= min. Минимальная обёртка для скрытия кнопок.
 */
import { type ReactNode } from "react";
import { hasRole, useRole, type Role } from "@/lib/rbac";

interface RestrictProps {
  min: Role;
  children: ReactNode;
  /** Если задано — рендерится этот fallback вместо детей при недостатке прав. */
  fallback?: ReactNode;
}

export function Restrict({ min, children, fallback = null }: RestrictProps) {
  const role = useRole();
  return hasRole(role, min) ? <>{children}</> : <>{fallback}</>;
}
