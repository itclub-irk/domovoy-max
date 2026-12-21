import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, ApiError, type BotOut, type BotSubscriptionsOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Modal, ConfirmDialog } from "@/components/Modal";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { useCanEdit, useIsSuperadmin } from "@/lib/rbac";
import { cn } from "@/lib/cn";

const BOT_TYPES: BotOut["type"][] = ["multipurpose", "moderation", "emergency", "broadcast"];

export default function Bots() {
  const qc = useQueryClient();
  const toast = useToast();
  const canEdit = useCanEdit();
  const q = useQuery({ queryKey: ["bots"], queryFn: Api.bots });

  const [createOpen, setCreateOpen] = useState(false);
  const [rotateBot, setRotateBot] = useState<BotOut | null>(null);
  const [deletingBot, setDeletingBot] = useState<{ b: BotOut; hard: boolean } | null>(null);
  const [subsBot, setSubsBot] = useState<BotOut | null>(null);
  const [personalityBot, setPersonalityBot] = useState<BotOut | null>(null);

  const create = useMutation({
    mutationFn: (payload: { name: string; type: BotOut["type"]; token: string }) =>
      Api.botCreate(payload),
    onSuccess: () => {
      toast({ title: "Бот создан", kind: "ok" });
      setCreateOpen(false);
      qc.invalidateQueries({ queryKey: ["bots"] });
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось создать", body: e.message, kind: "danger" }),
  });
  const rotate = useMutation({
    mutationFn: ({ id, token }: { id: string; token: string }) =>
      Api.botRotateToken(id, token),
    onSuccess: () => {
      toast({ title: "Токен заменён", kind: "ok" });
      setRotateBot(null);
      qc.invalidateQueries({ queryKey: ["bots"] });
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось заменить", body: e.message, kind: "danger" }),
  });
  const toggle = useMutation({
    mutationFn: ({ id, status }: { id: string; status: BotOut["status"] }) =>
      Api.botUpdate(id, { status }),
    onSuccess: (_, vars) => {
      toast({ title: vars.status === "active" ? "Возобновлён" : "Приостановлен", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["bots"] });
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось", body: e.message, kind: "danger" }),
  });
  const del = useMutation({
    mutationFn: ({ id, hard }: { id: string; hard: boolean }) => Api.botDelete(id, hard),
    onSuccess: (_, vars) => {
      toast({ title: vars.hard ? "Удалён безвозвратно" : "Отключён", kind: vars.hard ? "danger" : "ok" });
      setDeletingBot(null);
      qc.invalidateQueries({ queryKey: ["bots"] });
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось", body: e.message, kind: "danger" }),
  });

  const savePersonality = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: Parameters<typeof Api.botUpdate>[1] }) =>
      Api.botUpdate(id, patch),
    onSuccess: () => {
      toast({ title: "Личность сохранена", kind: "ok" });
      setPersonalityBot(null);
      qc.invalidateQueries({ queryKey: ["bots"] });
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  const aliveCount = (q.data || []).filter((b) => b.status !== "disabled").length;
  const canCreateMore = aliveCount < 6;
  // Личность бота отделяет юрлица в одном кабинете. При одном боте это не нужно —
  // но показываем всегда: display_name полезен и одному боту (имя ≠ админ-ярлык).

  return (
    <>
      <Topbar crumbs={["Боты"]} />
      <Page>
        <PageHeading
          kicker="Организация · Источники сообщений"
          title="Боты"
          tagline="Зарегистрированные в платформе боты этой организации. Создаются и управляются здесь — токен проверяется через MAX и шифруется при сохранении. Изменения применяются сразу. Отключение бота обратимо, данные сохраняются; полное удаление с каскадом — только за superadmin."
        />

        <div className="anim-fade-up d-2 flex items-center justify-between py-3 border-b border-line">
          <span className="font-mono text-11.5 text-ink-3">
            активных и приостановленных: <b className="text-ink-1 num">{aliveCount}</b> / 5
          </span>
          <Restrict min="tenant_admin">
            <button
              onClick={() => setCreateOpen(true)}
              disabled={!canCreateMore || !canEdit}
              className="font-mono text-12 px-3 py-1.5 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
              title={canCreateMore ? "Добавить бот в организацию" : "Достигнут лимит 6 ботов на организацию"}
            >
              + Добавить бот
            </button>
          </Restrict>
        </div>

        <div className="anim-fade-up d-2">
          <div className="grid grid-cols-[minmax(180px,1.5fr)_minmax(160px,1.2fr)_120px_100px_100px_minmax(180px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line font-mono text-11.5 tracking-[0.04em] uppercase text-ink-3 font-medium">
            <span>имя</span>
            <span>username</span>
            <span>external id</span>
            <span>тип</span>
            <span>статус</span>
            <span className="text-right">действия</span>
          </div>
          {q.isLoading ? (
            <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
          ) : (q.data?.length ?? 0) === 0 ? (
            <Empty />
          ) : (
            q.data!.map((b) => (
              <BotRow
                key={b.id}
                b={b}
                disabled={toggle.isPending || rotate.isPending || del.isPending}
                onRotateToken={() => setRotateBot(b)}
                onToggleStatus={() =>
                  toggle.mutate({
                    id: b.id,
                    status: b.status === "active" ? "paused" : "active",
                  })
                }
                onSoftDelete={() => setDeletingBot({ b, hard: false })}
                onHardDelete={() => setDeletingBot({ b, hard: true })}
                onCheckSubs={() => setSubsBot(b)}
                onEditPersonality={() => setPersonalityBot(b)}
              />
            ))
          )}
        </div>
      </Page>

      <CreateBotModal
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onSubmit={(p) => create.mutate(p)}
        loading={create.isPending}
      />

      <RotateTokenModal
        bot={rotateBot}
        onClose={() => setRotateBot(null)}
        onSubmit={(token) => rotateBot && rotate.mutate({ id: rotateBot.id, token })}
        loading={rotate.isPending}
      />

      <SubscriptionsModal
        bot={subsBot}
        onClose={() => setSubsBot(null)}
      />

      <PersonalityModal
        bot={personalityBot}
        onClose={() => setPersonalityBot(null)}
        onSubmit={(patch) =>
          personalityBot && savePersonality.mutate({ id: personalityBot.id, patch })
        }
        loading={savePersonality.isPending}
      />

      <ConfirmDialog
        open={!!deletingBot}
        onClose={() => setDeletingBot(null)}
        onConfirm={() =>
          deletingBot && del.mutate({ id: deletingBot.b.id, hard: deletingBot.hard })
        }
        title={deletingBot?.hard ? "Удалить безвозвратно?" : "Отключить бот?"}
        confirmLabel={del.isPending ? "Удаляю…" : deletingBot?.hard ? "Удалить" : "Отключить"}
        body={
          deletingBot?.hard ? (
            <div className="space-y-2">
              <div className="text-danger font-medium">⚠ Это удалит бот вместе с каскадом:</div>
              <ul className="ml-4 list-disc text-13 text-ink-2">
                <li>чаты, в которых был этот бот</li>
                <li>нарушения, блокировки, белый список в этих чатах</li>
                <li>логи срабатываний экстренных служб</li>
                <li>записи рассылок</li>
              </ul>
              <div className="text-13 text-ink-3 pt-1">
                Бот:{" "}
                <code className="font-mono bg-surface2 px-1.5 py-0.5">
                  {deletingBot.b.name}
                </code>{" "}
                ({deletingBot.b.username ? `@${deletingBot.b.username}` : "no username"})
              </div>
            </div>
          ) : (
            <div className="space-y-2">
              <div className="text-13 text-ink-2">
                Бот будет переведён в статус{" "}
                <code className="font-mono bg-surface2 px-1.5 py-0.5">disabled</code>.
                Он больше не будет работать в чатах. Данные (история, нарушения,
                блокировки) — сохранятся. Чтобы вернуть — переведите статус в active.
              </div>
              <div className="text-13 text-ink-3 pt-1">
                Бот:{" "}
                <code className="font-mono bg-surface2 px-1.5 py-0.5">
                  {deletingBot?.b.name}
                </code>
              </div>
            </div>
          )
        }
      />
    </>
  );
}

function BotRow({
  b,
  disabled,
  onRotateToken,
  onToggleStatus,
  onSoftDelete,
  onHardDelete,
  onCheckSubs,
  onEditPersonality,
}: {
  b: BotOut;
  disabled: boolean;
  onRotateToken: () => void;
  onToggleStatus: () => void;
  onSoftDelete: () => void;
  onHardDelete: () => void;
  onCheckSubs: () => void;
  onEditPersonality: () => void;
}) {
  const isSuper = useIsSuperadmin();
  return (
    <div className="group grid grid-cols-[minmax(180px,1.5fr)_minmax(160px,1.2fr)_120px_100px_100px_minmax(180px,1fr)] gap-4 items-center px-1 py-3.5 border-b border-line-soft hover:bg-surface2 transition-colors">
      <span className="text-14 text-ink-1">
        {b.name}
        {b.display_name && (
          <span className="block font-mono text-10.5 text-accent mt-0.5" title="Имя УК, которое видит житель">
            ▸ {b.display_name}
          </span>
        )}
      </span>
      <span className="font-mono text-12.5 text-ink-2">{b.username ? `@${b.username}` : "—"}</span>
      <span className="font-mono text-12 text-ink-3 num">{b.bot_external_id ?? "—"}</span>
      <span className="font-mono text-12 text-ink-2">{b.type}</span>
      <span>
        <span className={cn(
          "inline-block font-mono text-11 font-medium px-2 py-px rounded-sm",
          b.status === "active" && "bg-accent-soft text-accent",
          b.status === "paused" && "bg-warning/20 text-warning",
          b.status === "disabled" && "bg-line text-ink-3",
        )}>{b.status}</span>
      </span>
      <span className="flex items-center justify-end gap-2">
        <Restrict min="tenant_admin">
          {b.status === "disabled" ? (
            <>
              <button
                onClick={onToggleStatus}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40 transition-colors"
                title="Вернуть бота в работу (status → active). Применяется сразу."
              >
                вернуть
              </button>
              <button
                onClick={onRotateToken}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 disabled:opacity-40 transition-colors"
                title="Заменить токен MAX (если старый отозван/перевыпущен)"
              >
                токен
              </button>
            </>
          ) : (
            <>
              <button
                onClick={onEditPersonality}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 disabled:opacity-40 transition-colors"
                title="Имя УК для жителей, приветствие, помощь, описание для ИИ — своё у этого бота"
              >
                личность
              </button>
              <button
                onClick={onCheckSubs}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 disabled:opacity-40 transition-colors"
                title="Проверить webhook-подписки бота в МАКС (должно быть пусто)"
              >
                подписки
              </button>
              <button
                onClick={onRotateToken}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 disabled:opacity-40 transition-colors"
                title="Заменить токен"
              >
                токен
              </button>
              <button
                onClick={onToggleStatus}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 disabled:opacity-40 transition-colors"
              >
                {b.status === "active" ? "пауза" : "запуск"}
              </button>
              <button
                onClick={onSoftDelete}
                disabled={disabled}
                className="font-mono text-11 px-2 py-1 border border-line text-ink-3 rounded-sm hover:bg-warning/10 hover:border-warning hover:text-warning disabled:opacity-40 transition-colors"
                title="Перевести в disabled (soft-delete, обратимо)"
              >
                отключить
              </button>
            </>
          )}
          {isSuper && (
            <button
              onClick={onHardDelete}
              disabled={disabled}
              className="opacity-0 group-hover:opacity-100 font-mono text-11 px-2 py-1 border border-danger/40 text-danger rounded-sm hover:bg-danger hover:text-paper disabled:opacity-40 transition-all"
              title="Полное удаление с каскадом — только superadmin"
            >
              удалить навсегда
            </button>
          )}
        </Restrict>
      </span>
    </div>
  );
}

function CreateBotModal({
  open,
  onClose,
  onSubmit,
  loading,
}: {
  open: boolean;
  onClose: () => void;
  onSubmit: (p: { name: string; type: BotOut["type"]; token: string }) => void;
  loading: boolean;
}) {
  const [name, setName] = useState("");
  const [type, setType] = useState<BotOut["type"]>("multipurpose");
  const [token, setToken] = useState("");

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !token.trim()) return;
    onSubmit({ name: name.trim(), type, token: token.trim() });
  };

  return (
    <Modal open={open} onClose={onClose} className="w-[540px] px-7 pt-6 pb-6">
      <h3 className="font-medium text-16 text-ink-1 mb-1">Добавить бот</h3>
      <p className="text-13 text-ink-3 mb-4">
        Токен будет проверен через MAX <code>get_me()</code> и сохранён зашифрованным.
        Бот запускается сразу после сохранения.
      </p>
      <form onSubmit={submit} className="space-y-3">
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Имя бота</span>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            disabled={loading}
            autoFocus
            placeholder="Например: «Бот УК Лес»"
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none"
          />
        </label>
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Тип</span>
          <select
            value={type}
            onChange={(e) => setType(e.target.value as BotOut["type"])}
            disabled={loading}
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none"
          >
            {BOT_TYPES.map((t) => (
              <option key={t} value={t}>{t}</option>
            ))}
          </select>
          <span className="text-11 text-ink-4 mt-1 block">
            multipurpose — один бот на все функции (мат + АДС + рассылки). Рекомендуется для пилота.
          </span>
        </label>
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Токен MAX</span>
          <input
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            disabled={loading}
            placeholder="HMAC.xxxxx... (получите у MAX BotFather)"
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none font-mono"
          />
          <span className="text-11 text-ink-4 mt-1 block">
            Токен показывается только один раз. После сохранения — будет доступна только замена через «токен».
          </span>
        </label>
        <div className="flex justify-end gap-2 pt-3 border-t border-line-soft">
          <button
            type="button"
            onClick={onClose}
            disabled={loading}
            className="font-mono text-12 px-3 py-1.5 border border-line text-ink-2 rounded-sm hover:bg-surface2"
          >Отмена</button>
          <button
            type="submit"
            disabled={loading || !name.trim() || !token.trim()}
            className="font-mono text-12 px-4 py-1.5 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40"
          >
            {loading ? "Проверяю…" : "Создать"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function RotateTokenModal({
  bot,
  onClose,
  onSubmit,
  loading,
}: {
  bot: BotOut | null;
  onClose: () => void;
  onSubmit: (token: string) => void;
  loading: boolean;
}) {
  const [token, setToken] = useState("");
  if (!bot) return null;

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!token.trim()) return;
    onSubmit(token.trim());
    setToken("");
  };

  return (
    <Modal open onClose={onClose} className="w-[500px] px-7 pt-6 pb-6">
      <h3 className="font-medium text-16 text-ink-1 mb-1">Заменить токен</h3>
      <p className="text-13 text-ink-3 mb-4">
        Бот: <code className="font-mono bg-surface2 px-1.5 py-0.5">{bot.name}</code>
        {bot.bot_external_id && (
          <> · external_id <span className="num">{bot.bot_external_id}</span></>
        )}
        . Новый токен должен принадлежать тому же боту в MAX.
      </p>
      <form onSubmit={submit} className="space-y-3">
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Новый токен</span>
          <input
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            disabled={loading}
            autoFocus
            placeholder="HMAC.xxxxx..."
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none font-mono"
          />
        </label>
        <div className="flex justify-end gap-2 pt-3 border-t border-line-soft">
          <button
            type="button"
            onClick={() => { setToken(""); onClose(); }}
            disabled={loading}
            className="font-mono text-12 px-3 py-1.5 border border-line text-ink-2 rounded-sm hover:bg-surface2"
          >Отмена</button>
          <button
            type="submit"
            disabled={loading || !token.trim()}
            className="font-mono text-12 px-4 py-1.5 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40"
          >
            {loading ? "Проверяю…" : "Заменить"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function PersonalityModal({
  bot,
  onClose,
  onSubmit,
  loading,
}: {
  bot: BotOut | null;
  onClose: () => void;
  onSubmit: (patch: {
    display_name: string | null;
    welcome_intro: string | null;
    help_text: string | null;
    description: string | null;
  }) => void;
  loading: boolean;
}) {
  const [displayName, setDisplayName] = useState("");
  const [welcome, setWelcome] = useState("");
  const [help, setHelp] = useState("");
  const [description, setDescription] = useState("");

  // Пере-инициализация при открытии нового бота.
  const botKey = bot?.id ?? "";
  const [loadedFor, setLoadedFor] = useState("");
  if (bot && loadedFor !== botKey) {
    setDisplayName(bot.display_name ?? "");
    setWelcome(bot.welcome_intro ?? "");
    setHelp(bot.help_text ?? "");
    setDescription(bot.description ?? "");
    setLoadedFor(botKey);
  }

  if (!bot) return null;

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    // Пустая строка → null (наследовать от кабинета).
    onSubmit({
      display_name: displayName.trim() || null,
      welcome_intro: welcome.trim() || null,
      help_text: help.trim() || null,
      description: description.trim() || null,
    });
  };

  return (
    <Modal open onClose={onClose} className="w-[640px] px-7 pt-6 pb-6">
      <h3 className="font-medium text-16 text-ink-1 mb-1">Личность бота</h3>
      <p className="text-13 text-ink-3 mb-4 leading-[1.5]">
        Как этот бот представляется жителям. Пустое поле — берётся из кабинета
        (а дальше — умолчание). Полезно, когда в одном кабинете несколько юрлиц:
        каждый бот называет своё юрлицо и отвечает из своей базы знаний.
        Бот: <code className="font-mono bg-surface2 px-1.5 py-0.5">{bot.name}</code>.
      </p>
      <form onSubmit={submit} className="space-y-3">
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Имя УК для жителей (display_name)</span>
          <input
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            disabled={loading}
            autoFocus
            placeholder="Например: ООО «Пример» (пусто = имя кабинета)"
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none"
          />
          <span className="text-11 text-ink-4 mt-1 block">
            Подставляется в приветствие, ответ на «помощь» и в ИИ-промпт вместо имени кабинета.
          </span>
        </label>
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Приветствие в чате (welcome_intro)</span>
          <textarea
            value={welcome}
            onChange={(e) => setWelcome(e.target.value)}
            disabled={loading}
            rows={2}
            placeholder="Плейсхолдеры: {tenant_name}, {bot_handle}. Пусто = как в кабинете."
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none resize-y font-mono leading-[1.5]"
          />
        </label>
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Ответ на «помощь» (help_text)</span>
          <textarea
            value={help}
            onChange={(e) => setHelp(e.target.value)}
            disabled={loading}
            rows={3}
            placeholder="Плейсхолдеры: {tenant_name}, {bot_handle}. Пусто = как в кабинете."
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none resize-y font-mono leading-[1.5]"
          />
        </label>
        <label className="block">
          <span className="text-12 font-mono text-ink-3">Описание для ИИ (description)</span>
          <textarea
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            disabled={loading}
            rows={2}
            placeholder="Короткое описание юрлица для контекста ИИ-помощника. Пусто = как в кабинете."
            className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none resize-y leading-[1.5]"
          />
        </label>
        <div className="flex justify-end gap-2 pt-3 border-t border-line-soft">
          <button
            type="button"
            onClick={onClose}
            disabled={loading}
            className="font-mono text-12 px-3 py-1.5 border border-line text-ink-2 rounded-sm hover:bg-surface2"
          >Отмена</button>
          <button
            type="submit"
            disabled={loading}
            className="font-mono text-12 px-4 py-1.5 border border-accent text-accent rounded-sm hover:bg-accent hover:text-ink-on-accent disabled:opacity-40"
          >
            {loading ? "Сохраняю…" : "Сохранить"}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function Empty() {
  return (
    <div className="py-16 text-center border-b border-line-soft">
      <div className="font-mono text-[42px] text-ink-3 mb-3.5">— · —</div>
      <h3 className="font-medium text-16 text-ink-2 mb-1.5">Боты не зарегистрированы</h3>
      <p className="text-13.5 text-ink-3 max-w-[42ch] mx-auto">
        Нажмите «Добавить бот», чтобы зарегистрировать первого. Токен валидируется через MAX перед сохранением.
      </p>
    </div>
  );
}

function SubscriptionsModal({
  bot,
  onClose,
}: {
  bot: BotOut | null;
  onClose: () => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const isSuper = useIsSuperadmin();
  const [confirming, setConfirming] = useState<string | null>(null);

  const q = useQuery({
    queryKey: ["bot-subs", bot?.id],
    queryFn: () => Api.botSubscriptions(bot!.id),
    enabled: !!bot,
    staleTime: 0,
    refetchOnWindowFocus: false,
  });

  const unsub = useMutation({
    mutationFn: (url: string) => Api.botUnsubscribeWebhook(bot!.id, url),
    onSuccess: (data) => {
      toast({
        title: data.polling_conflict
          ? `Снято, но осталось ${data.subscriptions.length}`
          : "Подписка снята",
        kind: "ok",
      });
      setConfirming(null);
      qc.invalidateQueries({ queryKey: ["bot-subs", bot?.id] });
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось снять подписку", body: e.message, kind: "danger" }),
  });

  if (!bot) return null;
  const data = q.data;

  return (
    <Modal open={!!bot} onClose={onClose} className="w-[620px] px-7 pt-6 pb-6">
      <h3 className="font-medium text-16 text-ink-1 mb-1">
        Webhook-подписки бота
      </h3>
      <p className="text-13 text-ink-3 mb-4">
        Бот <code className="font-mono bg-surface2 px-1.5 py-0.5">{bot.name}</code>
        {bot.username && <> · @{bot.username}</>}
        {bot.bot_external_id && <> · id={bot.bot_external_id}</>}
      </p>

      {q.isLoading ? (
        <div className="py-6 text-center font-mono text-13 text-ink-3">спрашиваю МАКС…</div>
      ) : q.isError ? (
        <div className="p-3 border border-danger bg-danger/10 rounded-sm text-13 text-danger">
          Не удалось получить подписки: {(q.error as Error)?.message || "ошибка"}
        </div>
      ) : data && data.polling_conflict ? (
        <>
          <div className="p-3 border border-warning bg-warning/10 rounded-sm text-13 mb-3">
            <div className="font-medium text-warning mb-1">
              ⚠ Найдено подписок: {data.subscriptions.length}
            </div>
            <div className="text-ink-2 leading-[1.5]">
              МАКС отправляет события бота на эти URL. Наш long-poll не получает события —
              бот молчит. Удалите подписки на стороне старой интеграции.
              Если доступа нет — снимите здесь (только superadmin).
            </div>
          </div>
          <div className="space-y-2">
            {data.subscriptions.map((s) => (
              <div
                key={s.url}
                className="p-2.5 border border-line rounded-sm flex items-start gap-3"
              >
                <code className="flex-1 font-mono text-11.5 text-ink-1 break-all">
                  {s.url}
                </code>
                {isSuper && (
                  <button
                    onClick={() => setConfirming(s.url)}
                    disabled={unsub.isPending}
                    className="flex-none font-mono text-11 px-2 py-1 border border-danger/40 text-danger rounded-sm hover:bg-danger hover:text-paper disabled:opacity-40 transition-colors"
                  >
                    снять
                  </button>
                )}
              </div>
            ))}
          </div>
        </>
      ) : (
        <div className="p-3 border border-accent bg-accent-soft rounded-sm text-13 text-accent">
          ✓ Активных подписок нет — long-poll работает корректно.
        </div>
      )}

      <div className="flex justify-end pt-4">
        <button
          onClick={onClose}
          className="font-mono text-12 px-3 py-1.5 border border-line text-ink-2 rounded-sm hover:bg-surface hover:border-ink-3 transition-colors"
        >
          закрыть
        </button>
      </div>

      <ConfirmDialog
        open={!!confirming}
        onClose={() => setConfirming(null)}
        onConfirm={() => confirming && unsub.mutate(confirming)}
        title="Снять webhook-подписку?"
        confirmLabel={unsub.isPending ? "Снимаю…" : "Снять подписку"}
        body={
          <div className="space-y-2 text-13 text-ink-2">
            <div className="text-warning font-medium">⚠ Сторонний сервис перестанет получать события бота.</div>
            <div>
              URL: <code className="font-mono bg-surface2 px-1.5 py-0.5 break-all">{confirming}</code>
            </div>
            <div className="text-ink-3 text-12">
              После снятия поллер бота перезапустится автоматически и начнёт получать события.
            </div>
          </div>
        }
      />
    </Modal>
  );
}
