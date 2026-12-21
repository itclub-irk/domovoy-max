/**
 * RBAC-хелперы для UI: скрывают/блокируют управляющие действия в зависимости
 * от роли текущего пользователя. Сервер всё равно делает финальную проверку
 * (403 при недостатке прав), это только для UX — не показывать кнопки,
 * которыми пользователь всё равно не сможет воспользоваться.
 */
import { useQuery } from "@tanstack/react-query";
import { Api } from "./api";

export type Role = "viewer" | "operator" | "tenant_admin" | "superadmin";

const RANK: Record<Role, number> = {
  viewer: 0,
  operator: 1,
  tenant_admin: 2,
  superadmin: 3,
};

export function hasRole(current: Role | string | undefined, min: Role): boolean {
  if (!current) return false;
  const r = RANK[current as Role];
  if (r === undefined) return false;
  return r >= RANK[min];
}

/** Хук: возвращает текущую роль или undefined пока /me грузится. */
export function useRole(): Role | undefined {
  const { data } = useQuery({ queryKey: ["me"], queryFn: Api.me, staleTime: 60_000 });
  return data?.role as Role | undefined;
}

/** Может править контент тенанта (политику, словари, шаблоны, фишинг, whitelist). */
export function useCanEdit(): boolean {
  return hasRole(useRole(), "tenant_admin");
}

/** Может выполнять оперативные действия (рассылки, снятие мутов). */
export function useCanOperate(): boolean {
  return hasRole(useRole(), "operator");
}

/** Только суперадмин: глобальное администрирование (тенанты, пользователи). */
export function useIsSuperadmin(): boolean {
  return hasRole(useRole(), "superadmin");
}
