import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type UserOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { ConfirmDialog, Modal } from "@/components/Modal";
import { useToast } from "@/components/Toast";
import { hasRole, type Role } from "@/lib/rbac";
import { cn } from "@/lib/cn";

export default function Users() {
  const me = useQuery({ queryKey: ["me"], queryFn: Api.me, staleTime: 60_000 });
  const q = useQuery({ queryKey: ["users"], queryFn: Api.users.list });

  const [addOpen, setAddOpen] = useState(false);
  const [resetTarget, setResetTarget] = useState<UserOut | null>(null);
  const [resetShown, setResetShown] = useState<{ email: string; password: string } | null>(null);

  return (
    <>
      <Topbar crumbs={["Пользователи"]} />
      <Page>
        <PageHeading
          kicker="Система · Доступ"
          title="Пользователи"
          tagline="Учётные записи админ-консоли с привязкой к роли. Пароли создаются сервером и показываются один раз — передайте пользователю и попросите сменить через «Безопасность»."
          aside={<Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>Добавить пользователя</Button>}
        />

        <div className="anim-fade-up d-1">
          <div className="grid grid-cols-[minmax(220px,1.5fr)_140px_90px_140px_140px_140px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>email</span>
            <span>роль</span>
            <span className="text-center">2fa</span>
            <span>последний вход</span>
            <span>статус</span>
            <span />
          </div>

          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : q.data?.length === 0 ? (
            <div className="py-16 text-center border-b border-line-soft">
              <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
              <h3 className="font-medium text-16 text-ink-2 mb-1.5">Пользователей нет</h3>
            </div>
          ) : (
            q.data!.map((u) => (
              <UserRow
                key={u.id}
                u={u}
                isSelf={u.email === me.data?.email}
                actorRole={me.data?.role as Role | undefined}
                onResetPassword={() => setResetTarget(u)}
              />
            ))
          )}
        </div>
      </Page>

      <AddModal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        actorRole={me.data?.role as Role | undefined}
        onCreated={(email, password) => {
          setAddOpen(false);
          setResetShown({ email, password });
        }}
      />

      <ConfirmDialog
        open={!!resetTarget}
        onClose={() => setResetTarget(null)}
        onConfirm={() => resetTarget && doReset(resetTarget)}
        title="Сбросить пароль?"
        confirmLabel="Сбросить и показать новый"
        body={
          <>
            Текущий пароль <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{resetTarget?.email}</code> станет недействителен.
            Будет сгенерирован новый временный пароль. 2FA для аккаунта будет отключена (пользователь сможет включить заново после входа).
          </>
        }
      />

      <ShowPasswordModal
        open={!!resetShown}
        onClose={() => setResetShown(null)}
        email={resetShown?.email ?? ""}
        password={resetShown?.password ?? ""}
      />
    </>
  );

  async function doReset(u: UserOut) {
    try {
      const res = await Api.users.resetPassword(u.id);
      setResetTarget(null);
      setResetShown({ email: u.email, password: res.temporary_password });
    } catch (e) {
      console.error(e);
    }
  }
}

/* ── Row ───────────────────────────────────────────────────────────────── */

function UserRow({ u, isSelf, actorRole, onResetPassword }: {
  u: UserOut; isSelf: boolean; actorRole: Role | undefined;
  onResetPassword: () => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const canEditRole = !isSelf && hasRole(actorRole, "tenant_admin")
    && (u.role !== "superadmin" || actorRole === "superadmin");
  const canToggleActive = !isSelf && hasRole(actorRole, "tenant_admin")
    && (u.role !== "superadmin" || actorRole === "superadmin");
  const canReset = !isSelf && hasRole(actorRole, "tenant_admin")
    && (u.role !== "superadmin" || actorRole === "superadmin");

  const updMut = useMutation({
    mutationFn: (patch: { role?: string; is_active?: boolean }) => Api.users.update(u.id, patch),
    onSuccess: () => {
      toast({ title: "Пользователь обновлён", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["users"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось", body: e.message, kind: "danger" }),
  });

  const lastLogin = u.last_login_at
    ? new Date(u.last_login_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" })
    : "—";

  return (
    <div className={cn(
      "group grid grid-cols-[minmax(220px,1.5fr)_140px_90px_140px_140px_140px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors",
      !u.is_active && "opacity-60",
    )}>
      <span className="text-13.5 text-ink-1 truncate" title={u.email}>
        {u.email}
        {isSelf && <span className="ml-2 font-mono text-10.5 text-accent">это вы</span>}
      </span>

      <span>
        {canEditRole ? (
          <select
            value={u.role}
            disabled={updMut.isPending}
            onChange={(e) => updMut.mutate({ role: e.target.value })}
            className="font-mono text-12 text-ink-1 bg-paper border border-line px-1.5 py-0.5 focus:border-accent focus:outline-none"
          >
            <option value="viewer">viewer</option>
            <option value="operator">operator</option>
            <option value="tenant_admin">tenant_admin</option>
            {actorRole === "superadmin" && <option value="superadmin">superadmin</option>}
          </select>
        ) : (
          <span className="font-mono text-12 text-ink-2">{u.role}</span>
        )}
      </span>

      <span className="text-center">
        {u.totp_enabled
          ? <span className="font-mono text-11 text-accent">●</span>
          : <span className="font-mono text-11 text-ink-4">○</span>}
      </span>

      <span className="font-mono text-12 text-ink-3 num">{lastLogin}</span>

      <span>
        {canToggleActive ? (
          <button
            onClick={() => updMut.mutate({ is_active: !u.is_active })}
            disabled={updMut.isPending}
            className={cn(
              "font-mono text-11 transition-colors",
              u.is_active ? "text-accent hover:text-ink-2" : "text-ink-4 hover:text-accent",
            )}
          >
            {u.is_active ? "● активен" : "○ отключён"}
          </button>
        ) : (
          <span className="font-mono text-11">
            {u.is_active
              ? <span className="text-accent">● активен</span>
              : <span className="text-ink-4">○ отключён</span>}
          </span>
        )}
      </span>

      <span className="flex justify-end opacity-0 group-hover:opacity-100 transition-opacity">
        {canReset && (
          <button
            onClick={onResetPassword}
            className="px-2 py-1 text-12.5 font-medium text-ink-3 hover:text-warning transition-colors"
          >
            сбросить пароль
          </button>
        )}
      </span>
    </div>
  );
}

/* ── Add modal ─────────────────────────────────────────────────────────── */

function AddModal({ open, onClose, actorRole, onCreated }: {
  open: boolean; onClose: () => void;
  actorRole: Role | undefined;
  onCreated: (email: string, password: string) => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const [email, setEmail] = useState("");
  const [role, setRole] = useState<Role>("viewer");

  const create = useMutation({
    mutationFn: () => Api.users.create({ email: email.trim(), role }),
    onSuccess: (data) => {
      toast({ title: "Пользователь создан", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["users"] });
      onCreated(data.user.email, data.temporary_password);
      setEmail(""); setRole("viewer");
    },
    onError: (e: Error) => toast({ title: "Не удалось создать", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">Новый пользователь</h3>
      <div className="space-y-4">
        <div>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">email</label>
          <input
            type="email"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            placeholder="user@example.com"
            autoFocus
            className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none"
          />
        </div>

        <div>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">роль</label>
          <select
            value={role}
            onChange={(e) => setRole(e.target.value as Role)}
            className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 font-mono focus:border-accent focus:outline-none"
          >
            <option value="viewer">viewer · только чтение</option>
            <option value="operator">operator · рассылки, снятие мутов</option>
            <option value="tenant_admin">tenant_admin · вся настройка тенанта</option>
            {actorRole === "superadmin" && <option value="superadmin">superadmin · полный доступ</option>}
          </select>
        </div>

        <div className="text-11.5 text-ink-3 border-l-2 border-warning pl-3 py-1">
          Пароль будет сгенерирован сервером и показан <b>один раз</b> после создания.
          Сохраните его и передайте пользователю защищённым каналом.
        </div>

        <div className="flex justify-between pt-2">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            disabled={create.isPending || !email.trim().includes("@")}
            onClick={() => create.mutate()}
          >
            {create.isPending ? "Создаю…" : "Создать"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

/* ── Password reveal modal ─────────────────────────────────────────────── */

function ShowPasswordModal({ open, onClose, email, password }: {
  open: boolean; onClose: () => void; email: string; password: string;
}) {
  const toast = useToast();
  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-4">Временный пароль</h3>
      <div className="space-y-4">
        <p className="text-13.5 text-ink-2 leading-[1.55]">
          Пароль для <code className="font-mono text-[12.5px] bg-surface2 px-1.5 py-px text-ink-1">{email}</code>.
          Этот пароль больше нигде не сохраняется — после закрытия окна его не восстановить.
        </p>

        <div className="bg-paper border border-warning/40 p-4 font-mono text-14 text-ink-1 break-all select-all">
          {password}
        </div>

        <div className="flex justify-between pt-2">
          <Button
            onClick={() => {
              navigator.clipboard.writeText(password).then(
                () => toast({ title: "Скопировано", kind: "ok" }),
                () => toast({ title: "Не удалось скопировать", kind: "danger" }),
              );
            }}
          >
            Копировать
          </Button>
          <Button variant="primary" onClick={onClose}>Я сохранил, закрыть</Button>
        </div>
      </div>
    </Modal>
  );
}
