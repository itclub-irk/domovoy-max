import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, type TenantOut, type TenantOnboardResult } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Modal } from "@/components/Modal";
import { useToast } from "@/components/Toast";

const COMMON_TZ = [
  "Europe/Moscow",
  "Europe/Kaliningrad",
  "Europe/Samara",
  "Asia/Yekaterinburg",
  "Asia/Omsk",
  "Asia/Krasnoyarsk",
  "Asia/Irkutsk",
  "Asia/Yakutsk",
  "Asia/Vladivostok",
  "Asia/Magadan",
];

export default function Tenants() {
  const me = useQuery({ queryKey: ["me"], queryFn: Api.me, staleTime: 60_000 });
  const q = useQuery({ queryKey: ["tenants"], queryFn: Api.tenants.list });

  const [addOpen, setAddOpen] = useState(false);
  const [result, setResult] = useState<TenantOnboardResult | null>(null);

  const isSuper = me.data?.role === "superadmin";

  return (
    <>
      <Topbar crumbs={["Платформа", "Тенанты"]} />
      <Page>
        <PageHeading
          kicker="Платформа · Управление"
          title="Тенанты (УК)"
          tagline="Каждая УК работает в собственном тенанте: своя политика модерации, словарь, экстренные контакты, бот, пользователи. Данные между тенантами полностью изолированы."
          aside={isSuper ? <Button variant="primary" sign="+" onClick={() => setAddOpen(true)}>Подключить УК</Button> : null}
        />

        {!isSuper ? (
          <div className="py-10 text-center font-mono text-13 text-ink-3">
            Управление тенантами доступно только пользователям с ролью superadmin.
          </div>
        ) : (
          <div className="anim-fade-up d-1">
            <div className="grid grid-cols-[minmax(180px,1.3fr)_minmax(220px,1.5fr)_120px_80px_80px_80px_140px] gap-6 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
              <span>slug</span>
              <span>название</span>
              <span>таймзона</span>
              <span className="text-right">польз.</span>
              <span className="text-right">ботов</span>
              <span className="text-right">чатов</span>
              <span>создан</span>
            </div>

            {q.isLoading ? (
              <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
            ) : q.data?.length === 0 ? (
              <div className="py-16 text-center border-b border-line-soft">
                <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
                <h3 className="font-medium text-16 text-ink-2 mb-1.5">Тенантов пока нет</h3>
                <p className="text-13 text-ink-3">Нажмите «Подключить УК», чтобы создать первый.</p>
              </div>
            ) : (
              q.data!.map((t) => <TenantRow key={t.id} t={t} />)
            )}
          </div>
        )}
      </Page>

      <AddTenantModal
        open={addOpen}
        onClose={() => setAddOpen(false)}
        onCreated={(res) => {
          setAddOpen(false);
          setResult(res);
        }}
      />

      <HandoverModal
        open={!!result}
        result={result}
        onClose={() => setResult(null)}
      />
    </>
  );
}

/* ── Row ──────────────────────────────────────────────────────────────── */

function TenantRow({ t }: { t: TenantOut }) {
  const created = new Date(t.created_at).toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" });
  return (
    <div className="grid grid-cols-[minmax(180px,1.3fr)_minmax(220px,1.5fr)_120px_80px_80px_80px_140px] gap-6 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="font-mono text-12.5 text-ink-1 truncate" title={t.slug}>{t.slug}</span>
      <span className="text-13.5 text-ink-1 truncate" title={t.name}>{t.name}</span>
      <span className="font-mono text-12 text-ink-2">{t.timezone}</span>
      <span className="font-mono text-12 text-ink-2 text-right num">{t.counters.users}</span>
      <span className="font-mono text-12 text-ink-2 text-right num">{t.counters.bots_active}</span>
      <span className="font-mono text-12 text-ink-2 text-right num">{t.counters.chats}</span>
      <span className="font-mono text-12 text-ink-3 num">{created}</span>
    </div>
  );
}

/* ── Add modal (визард в одной форме) ─────────────────────────────────── */

function AddTenantModal({ open, onClose, onCreated }: {
  open: boolean; onClose: () => void;
  onCreated: (res: TenantOnboardResult) => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();

  const [slug, setSlug] = useState("");
  const [name, setName] = useState("");
  const [timezone, setTimezone] = useState("Asia/Irkutsk");
  const [description, setDescription] = useState("");
  const [seedModeration, setSeedModeration] = useState(true);
  const [seedEmergency, setSeedEmergency] = useState(true);
  const [createAdmin, setCreateAdmin] = useState(true);
  const [adminEmail, setAdminEmail] = useState("");
  const [adminRole, setAdminRole] = useState<"tenant_admin" | "operator" | "viewer">("tenant_admin");

  const slugValid = /^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/.test(slug);
  const emailValid = !createAdmin || /\S+@\S+\.\S+/.test(adminEmail.trim());
  const canSubmit = slugValid && name.trim().length > 0 && emailValid;

  function reset() {
    setSlug(""); setName(""); setTimezone("Asia/Irkutsk"); setDescription("");
    setSeedModeration(true); setSeedEmergency(true); setCreateAdmin(true);
    setAdminEmail(""); setAdminRole("tenant_admin");
  }

  const create = useMutation({
    mutationFn: () => Api.tenants.create({
      slug: slug.trim().toLowerCase(),
      name: name.trim(),
      timezone,
      description: description.trim() || null,
      seed_moderation: seedModeration,
      seed_emergency: seedEmergency,
      create_admin: createAdmin
        ? { email: adminEmail.trim().toLowerCase(), role: adminRole }
        : null,
    }),
    onSuccess: (data) => {
      toast({ title: "Тенант создан", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["tenants"] });
      onCreated(data);
      reset();
    },
    onError: (e: Error) => toast({ title: "Не удалось создать тенант", body: e.message, kind: "danger" }),
  });

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-1">Подключить УК</h3>
      <p className="text-12.5 text-ink-3 mb-5">Создание тенанта + дефолтная конфигурация + опционально первый администратор УК.</p>

      <div className="space-y-4 max-h-[70vh] overflow-y-auto pr-1">
        <div className="grid grid-cols-2 gap-4">
          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">slug · идентификатор</label>
            <input
              value={slug}
              onChange={(e) => setSlug(e.target.value.toLowerCase())}
              placeholder="uk-citytrust"
              autoFocus
              className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 font-mono focus:border-accent focus:outline-none"
            />
            {slug && !slugValid && (
              <div className="text-11 text-danger mt-1">только латиница, цифры, дефис · 3–64 символа</div>
            )}
          </div>
          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">таймзона</label>
            <select
              value={timezone}
              onChange={(e) => setTimezone(e.target.value)}
              className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 font-mono focus:border-accent focus:outline-none"
            >
              {COMMON_TZ.map((tz) => <option key={tz} value={tz}>{tz}</option>)}
            </select>
          </div>
        </div>

        <div>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">название УК</label>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="УК «ГородДоверие»"
            className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none"
          />
        </div>

        <div>
          <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">описание (необязательно)</label>
          <textarea
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="ИНН, регион, координатор и т.п. — справочно"
            rows={2}
            className="w-full px-3 py-2 border border-line bg-paper text-13.5 text-ink-1 focus:border-accent focus:outline-none resize-none"
          />
        </div>

        <div className="border-t border-line-soft pt-4 space-y-2">
          <div className="font-mono text-11 uppercase tracking-[0.04em] text-ink-3 pb-1">сидинг дефолтов</div>
          <CheckRow
            checked={seedModeration}
            onChange={setSeedModeration}
            title="Модерация"
            note="Политика модерации + базовый демонстрационный словарь"
          />
          <CheckRow
            checked={seedEmergency}
            onChange={setSeedEmergency}
            title="Экстренные службы"
            note="Контакты 101/102/103/104/112 + темы «Авария» и «Тишина». ЕДДС/АДС УК — pending (УК заполнит сама)."
          />
        </div>

        <div className="border-t border-line-soft pt-4 space-y-3">
          <CheckRow
            checked={createAdmin}
            onChange={setCreateAdmin}
            title="Создать первого администратора УК"
            note="Email и временный пароль для tenant_admin. Пароль покажу один раз, передайте УК защищённым каналом."
          />
          {createAdmin && (
            <div className="grid grid-cols-[1.5fr_1fr] gap-4 pl-6">
              <div>
                <label className="font-mono text-11 text-ink-3 block mb-1">email</label>
                <input
                  type="email"
                  value={adminEmail}
                  onChange={(e) => setAdminEmail(e.target.value)}
                  placeholder="admin@example.com"
                  className="w-full px-3 py-2 border border-line bg-paper text-13.5 text-ink-1 focus:border-accent focus:outline-none"
                />
              </div>
              <div>
                <label className="font-mono text-11 text-ink-3 block mb-1">роль</label>
                <select
                  value={adminRole}
                  onChange={(e) => setAdminRole(e.target.value as typeof adminRole)}
                  className="w-full px-3 py-2 border border-line bg-paper text-13.5 text-ink-1 font-mono focus:border-accent focus:outline-none"
                >
                  <option value="tenant_admin">tenant_admin</option>
                  <option value="operator">operator</option>
                  <option value="viewer">viewer</option>
                </select>
              </div>
            </div>
          )}
        </div>

        <div className="text-11.5 text-ink-3 border-l-2 border-accent pl-3 py-1">
          Бота УК добавит сама на странице «Боты» после входа со своим логином — токен от МАКС не передаётся через нас.
        </div>

        <div className="flex justify-between pt-2 sticky bottom-0 bg-bg pb-1">
          <Button onClick={onClose}>Отмена</Button>
          <Button
            variant="primary"
            disabled={create.isPending || !canSubmit}
            onClick={() => create.mutate()}
          >
            {create.isPending ? "Создаю…" : "Создать тенант"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

function CheckRow({ checked, onChange, title, note }: {
  checked: boolean; onChange: (v: boolean) => void; title: string; note: string;
}) {
  return (
    <label className="flex items-start gap-3 cursor-pointer">
      <input
        type="checkbox"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        className="mt-1 w-4 h-4 accent-accent cursor-pointer"
      />
      <div className="flex-1">
        <div className="text-13.5 text-ink-1 font-medium">{title}</div>
        <div className="text-11.5 text-ink-3 leading-[1.5] mt-0.5">{note}</div>
      </div>
    </label>
  );
}

/* ── Передача в УК — финальный экран с инструкцией ────────────────────── */

function HandoverModal({ open, result, onClose }: {
  open: boolean; result: TenantOnboardResult | null; onClose: () => void;
}) {
  const toast = useToast();
  if (!result) return null;

  const tenant = result.tenant;
  const pwd = result.admin_temporary_password;
  const email = result.admin_email;

  const handoverText = useMemo(() => {
    const host = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    const lines = [
      `Подключение УК «${tenant.name}» к платформе «Домовой Макс»`,
      "",
      `1. Адрес консоли: ${host}`,
      ...(email && pwd ? [
        `2. Логин: ${email}`,
        `3. Временный пароль: ${pwd}`,
        `4. Войдите → раздел «Безопасность» → смените пароль и включите 2FA.`,
        `5. Раздел «Боты» → «Добавить бот» → вставьте токен от МАКС (получить токен — у владельца бота на стороне УК).`,
        `6. После добавления бота попросите администратора платформы перезапустить backend (поллер подцепит нового бота).`,
        `7. Добавьте бота в домовые чаты как модератора. Каждый чат сначала появится в разделе «Чаты» со статусом «ожидает» — нажмите «Одобрить».`,
        `8. Заполните контакты АДС/ЕДДС в разделе «Экстренные → Контакты».`,
      ] : [
        `2. Учётная запись администратора УК не создавалась — добавьте её через раздел «Пользователи» позже.`,
      ]),
      "",
      `Поддержка: при вопросах обращайтесь к администратору вашей установки.`,
    ];
    return lines.join("\n");
  }, [tenant, email, pwd]);

  async function copyAll() {
    try {
      await navigator.clipboard.writeText(handoverText);
      toast({ title: "Скопировано в буфер обмена", kind: "ok" });
    } catch {
      toast({ title: "Не удалось скопировать", body: "Скопируйте вручную выделением.", kind: "danger" });
    }
  }

  return (
    <Modal open={open} onClose={onClose}>
      <h3 className="font-semibold text-[18px] tracking-tight text-ink-1 mb-1">Тенант создан</h3>
      <p className="text-12.5 text-ink-3 mb-4">
        Передайте инструкцию УК. Пароль больше не сохраняется — после закрытия окна его не восстановить.
      </p>

      <div className="space-y-4">
        <div className="grid grid-cols-3 gap-3 text-12.5">
          <Stat label="slug" value={tenant.slug} mono />
          <Stat label="название" value={tenant.name} />
          <Stat label="таймзона" value={tenant.timezone} mono />
        </div>

        {Object.keys(result.seed_report).length > 0 && (
          <div className="bg-surface2 border border-line px-3 py-2.5 text-12 text-ink-2">
            <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-ink-3 mb-1">сидинг</div>
            <ul className="space-y-0.5">
              {Object.entries(result.seed_report).map(([k, v]) => (
                <li key={k}><span className="font-mono text-ink-3">{k}</span> · {String(v)}</li>
              ))}
            </ul>
          </div>
        )}

        {email && pwd && (
          <div className="bg-paper border border-warning/40 p-3.5 space-y-2">
            <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-warning">учётка администратора УК</div>
            <div className="flex justify-between gap-3 text-13.5">
              <span className="text-ink-3">email</span>
              <code className="font-mono text-ink-1 select-all break-all">{email}</code>
            </div>
            <div className="flex justify-between gap-3 text-13.5">
              <span className="text-ink-3">временный пароль</span>
              <code className="font-mono text-ink-1 select-all break-all">{pwd}</code>
            </div>
          </div>
        )}

        <div>
          <div className="flex justify-between items-end mb-1">
            <div className="font-mono text-11 uppercase tracking-[0.04em] text-ink-3">инструкция для УК</div>
            <button
              onClick={copyAll}
              className="font-mono text-11.5 text-ink-3 hover:text-accent transition-colors"
            >
              скопировать всё →
            </button>
          </div>
          <textarea
            readOnly
            value={handoverText}
            rows={10}
            className="w-full px-3 py-2 border border-line bg-paper text-12.5 text-ink-1 font-mono focus:border-accent focus:outline-none resize-none"
          />
        </div>

        <div className="flex justify-end pt-1">
          <Button variant="primary" onClick={onClose}>Закрыть</Button>
        </div>
      </div>
    </Modal>
  );
}

function Stat({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div>
      <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-ink-3">{label}</div>
      <div className={mono ? "font-mono text-12.5 text-ink-1 mt-0.5 truncate" : "text-13 text-ink-1 mt-0.5 truncate"} title={value}>
        {value}
      </div>
    </div>
  );
}
