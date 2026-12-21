import { type ReactNode } from "react";
import { NavLink, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { cn } from "@/lib/cn";
import { Api, logout } from "@/lib/api";
import { Restrict } from "@/components/Restrict";

export function Layout({ children }: { children: ReactNode }) {
  return (
    <div className="grid grid-cols-[248px_1fr] min-h-screen">
      <Sidebar />
      <main className="flex flex-col min-w-0">{children}</main>
    </div>
  );
}

/* ─── Sidebar ──────────────────────────────────────────────────────── */

function Sidebar() {
  const me = useQuery({ queryKey: ["me"], queryFn: Api.me });
  const navigate = useNavigate();

  function doLogout() {
    logout();
    navigate("/login", { replace: true });
  }

  return (
    <aside className="sticky top-0 h-screen flex flex-col bg-paper border-r border-line py-6 pb-5">
      <div className="px-6 pb-7 border-b border-line-soft">
        <div className="flex items-center gap-2.5">
          <span className="relative w-[18px] h-[18px] border-[1.5px] border-accent before:absolute before:inset-[3px] before:bg-accent" />
          <span className="font-semibold text-[14px] -tracking-[0.005em] leading-none">
            Чат бот ЖКХ
          </span>
        </div>
        <div className="font-mono text-11 text-ink-3 mt-1.5">админ-консоль · v0.1</div>
      </div>

      <div className="mx-6 mt-4 px-3.5 py-3 bg-surface border border-line flex items-center gap-2.5">
        <span className="w-1.5 h-1.5 rounded-full bg-accent flex-none" />
        <div className="flex-1 min-w-0">
          <div className="text-13 font-medium leading-tight text-ink-1 truncate">
            {me.data?.tenant_name ?? "—"}
          </div>
          <div className="font-mono text-11 text-ink-3 mt-1">
            tenant · {me.data?.tenant_slug ?? "—"} · {me.data?.tenant_timezone?.split("/")[1] ?? "—"}
          </div>
        </div>
      </div>

      <nav className="flex-1 overflow-y-auto pt-6">
        <NavGroup title="Общее">
          <NavRow to="/" end>Дашборд</NavRow>
          <NavRow to="/analytics">Аналитика</NavRow>
          <NavRow to="/bots">Боты</NavRow>
          <NavRow to="/chats">Чаты</NavRow>
        </NavGroup>

        <NavGroup title="Модерация">
          <NavRowSub to="/moderation/policy">Политика</NavRowSub>
          <NavRowSub to="/moderation/dictionary">Словарь</NavRowSub>
          <NavRowSub to="/moderation/phishing">Фишинг</NavRowSub>
          <NavRowSub to="/moderation/whitelist">Белый список</NavRowSub>
          <NavRowSub to="/moderation/violations">Нарушения</NavRowSub>
          <NavRowSub to="/moderation/mutes">Блокировки</NavRowSub>
          <NavRowSub to="/moderation/unblock-requests">Заявки на разблокировку</NavRowSub>
        </NavGroup>

        <NavGroup title="Экстренные">
          <NavRowSub to="/emergency/topics">Темы</NavRowSub>
          <NavRowSub to="/emergency/contacts">Контакты</NavRowSub>
          <NavRowSub to="/emergency/log">Журнал</NavRowSub>
        </NavGroup>

        <NavGroup title="Рассылки">
          <NavRowSub to="/broadcasts">Все рассылки</NavRowSub>
          <NavRowSub to="/broadcasts/scheduled">Запланированные</NavRowSub>
        </NavGroup>

        <NavGroup title="Служба ЖКХ">
          <NavRowSub to="/region/lists">Списки участников</NavRowSub>
          <NavRowSub to="/region/joinspam">Антискам-инциденты</NavRowSub>
          <NavRowSub to="/region/members">Удаление участников</NavRowSub>
          <NavRowSub to="/region/representatives">Представители УК</NavRowSub>
          <NavRowSub to="/region/admins">Админы чатов</NavRowSub>
          <NavRowSub to="/region/join-requests">Заявки на вступление</NavRowSub>
        </NavGroup>

        <NavGroup title="ИИ">
          <NavRowSub to="/ai-usage">Использование ИИ</NavRowSub>
          <NavRowSub to="/ai/faq">Инструкции по использованию бота</NavRowSub>
        </NavGroup>

        <Restrict min="superadmin">
          <NavGroup title="Платформа">
            <NavRowSub to="/admin/tenants">Тенанты (УК)</NavRowSub>
          </NavGroup>
        </Restrict>

        <NavGroup title="Система">
          <NavRowSub to="/audit">Аудит-лог</NavRowSub>
          <Restrict min="tenant_admin">
            <NavRowSub to="/users">Пользователи</NavRowSub>
          </Restrict>
          <NavRowSub to="/settings">Настройки</NavRowSub>
          <NavRowSub to="/settings/security">Безопасность</NavRowSub>
        </NavGroup>
      </nav>

      <div className="border-t border-line-soft mt-2 pt-3.5 px-6 font-mono text-11.5 text-ink-3 tracking-[0.02em]">
        <div className="flex justify-between py-0.5">
          <span>api</span><span className="text-ink-2">v1.0</span>
        </div>
        <div className="flex justify-between py-0.5">
          <span>бот</span><span className="text-accent">● online</span>
        </div>
        <div className="flex justify-between py-0.5">
          <span>user</span><span className="text-ink-2 truncate ml-2 max-w-[140px]" title={me.data?.email ?? me.data?.role ?? ""}>
            {me.data?.email ?? me.data?.role ?? "—"}
          </span>
        </div>
        {me.data?.totp_enabled && (
          <div className="flex justify-between py-0.5">
            <span>2fa</span><span className="text-accent">● вкл</span>
          </div>
        )}
        <button
          onClick={doLogout}
          className="mt-2 text-11.5 font-mono text-ink-3 hover:text-danger transition-colors"
        >
          выйти →
        </button>
      </div>
    </aside>
  );
}

function NavGroup({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="px-6 mb-5">
      <div className="mono-cap pb-2.5">{title}</div>
      {children}
    </div>
  );
}

function NavRow({ to, end, children }: { to: string; end?: boolean; children: ReactNode }) {
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) =>
        cn(
          "block py-1.5 text-13.5 transition-colors",
          isActive ? "text-ink-1 font-medium" : "text-ink-2 hover:text-ink-1",
        )
      }
    >
      {children}
    </NavLink>
  );
}

function NavRowSub({ to, children }: { to: string; children: ReactNode }) {
  return (
    <NavLink
      to={to}
      className={({ isActive }) =>
        cn(
          "relative block pl-3.5 py-1.5 text-13 transition-colors",
          "before:absolute before:left-0 before:top-[14px] before:w-2 before:h-px",
          isActive ? "text-accent font-medium before:bg-accent" : "text-ink-2 before:bg-line-strong hover:text-ink-1",
        )
      }
    >
      {children}
    </NavLink>
  );
}

/* ─── Topbar (вверху страницы) ─────────────────────────────────────── */

export function Topbar({ crumbs }: { crumbs: string[] }) {
  const me = useQuery({ queryKey: ["me"], queryFn: Api.me });
  return (
    <header className="sticky top-0 z-10 flex items-center gap-8 h-[54px] px-10 bg-bg/85 backdrop-blur-md border-b border-line">
      <nav className="font-mono text-11.5 tracking-[0.04em] text-ink-3">
        {crumbs.map((c, i) => (
          <span key={i}>
            <span className={i === crumbs.length - 1 ? "text-ink-1 font-medium" : ""}>{c}</span>
            {i < crumbs.length - 1 && <em className="not-italic text-ink-4 mx-2.5">/</em>}
          </span>
        ))}
      </nav>
      <div className="flex-1" />
      <div className="font-mono text-11.5 text-ink-3 flex gap-4">
        <span><span className="text-ink-4 mr-1.5">tenant</span><span className="text-ink-2">{me.data?.tenant_slug ?? "—"}</span></span>
        <span><span className="text-ink-4 mr-1.5">user</span><span className="text-ink-2">{me.data?.role ?? "—"}</span></span>
        <span><span className="text-ink-4 mr-1.5">tz</span><span className="text-ink-2">{me.data?.tenant_timezone ?? "—"}</span></span>
      </div>
      <span className="font-mono text-10.5 text-ink-2 border border-line border-b-2 bg-paper px-1.5 py-px rounded-sm">⌘</span>
      <span className="font-mono text-10.5 text-ink-2 border border-line border-b-2 bg-paper px-1.5 py-px rounded-sm -ml-2">K</span>
    </header>
  );
}

export function Page({ children }: { children: ReactNode }) {
  return (
    <section className="px-14 pt-12 pb-16 max-w-[1320px] w-full">{children}</section>
  );
}
