import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api, ApiError, type TenantProfileOut } from "@/lib/api";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { Restrict } from "@/components/Restrict";
import { useToast } from "@/components/Toast";
import { useCanEdit } from "@/lib/rbac";

const DEFAULT_INTRO_HINT = "👋 Здравствуйте! Я бот «Домовой Макс» от УК {tenant_name}.";

export default function Settings() {
  const qc = useQueryClient();
  const toast = useToast();
  const canEdit = useCanEdit();

  const q = useQuery({ queryKey: ["tenant-me"], queryFn: Api.tenantMe });

  const [description, setDescription] = useState("");
  const [intro, setIntro] = useState("");
  const [help, setHelp] = useState("");
  const [dirty, setDirty] = useState(false);

  // Заполнение полей при загрузке/обновлении
  useEffect(() => {
    if (q.data) {
      setDescription(q.data.description ?? "");
      setIntro(q.data.welcome_intro ?? "");
      setHelp(q.data.help_text ?? "");
      setDirty(false);
    }
  }, [q.data]);

  const save = useMutation({
    mutationFn: () => Api.tenantPatchMe({
      description: description.trim(),
      welcome_intro: intro.trim(),
      help_text: help.trim(),
    }),
    onSuccess: () => {
      toast({ title: "Профиль сохранён", kind: "ok" });
      qc.invalidateQueries({ queryKey: ["tenant-me"] });
      qc.invalidateQueries({ queryKey: ["me"] });
      setDirty(false);
    },
    onError: (e: Error) =>
      toast({ title: "Не удалось сохранить", body: e.message, kind: "danger" }),
  });

  const onReset = () => {
    if (!q.data) return;
    setDescription(q.data.description ?? "");
    setIntro(q.data.welcome_intro ?? "");
    setHelp(q.data.help_text ?? "");
    setDirty(false);
  };

  const onResetIntroToDefault = () => {
    setIntro("");
    setDirty(true);
  };

  const onResetHelpToDefault = () => {
    setHelp("");
    setDirty(true);
  };

  const tenantName = q.data?.name || "вашей УК";
  const botHandle = "@вашего_бота";

  const introPreview = useMemo(() => {
    const tpl = intro.trim() || DEFAULT_INTRO_HINT;
    return tpl
      .replace(/\{tenant_name\}/g, tenantName)
      .replace(/\{bot_handle\}/g, botHandle);
  }, [intro, tenantName]);

  const helpPreview = useMemo(() => {
    const tpl = help.trim() || q.data?.help_text_effective || "";
    return tpl
      .replace(/\{tenant_name\}/g, tenantName)
      .replace(/\{bot_handle\}/g, botHandle);
  }, [help, tenantName, q.data]);

  return (
    <>
      <Topbar crumbs={["Настройки", "Организация"]} />
      <Page>
        <PageHeading
          kicker="Настройки · Организация"
          title="Профиль УК"
          tagline="Что видят жители и сотрудники. Имя и таймзону менять не из админки — обратитесь к специалисту сопровождения. Описание, приветствие и текст помощи бота — редактируется здесь."
        />

        {q.isLoading ? (
          <div className="py-10 text-center font-mono text-13 text-ink-3">загрузка…</div>
        ) : q.isError ? (
          <div className="p-3 border border-danger bg-danger/10 rounded-sm text-13 text-danger">
            {(q.error as Error)?.message || "Не удалось загрузить профиль"}
          </div>
        ) : q.data ? (
          <div className="space-y-6 max-w-[760px]">
            <ReadOnlyBlock t={q.data} />

            <section className="space-y-2">
              <label className="block">
                <span className="font-mono text-12 text-ink-3">Описание (для своих сотрудников, не для жителей)</span>
                <textarea
                  value={description}
                  onChange={(e) => { setDescription(e.target.value); setDirty(true); }}
                  disabled={!canEdit}
                  rows={3}
                  maxLength={2000}
                  placeholder="ИНН, регион, дополнительная информация — справочно"
                  className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13 text-ink-1 bg-surface focus:border-accent outline-none resize-y disabled:opacity-60"
                />
                <span className="font-mono text-10.5 text-ink-4">до 2000 символов</span>
              </label>
            </section>

            <section className="space-y-3 pt-2 border-t border-line-soft">
              <div>
                <h3 className="font-medium text-14 text-ink-1 mb-1">Приветствие бота в чате</h3>
                <p className="text-12.5 text-ink-3 leading-[1.5]">
                  Первая строка(и) сообщения, которое бот шлёт в групповой чат при добавлении.
                  Остальные блоки (правила санкций, инструкция про права, команды) — системные и
                  обновляются автоматически.
                </p>
              </div>

              <label className="block">
                <span className="font-mono text-12 text-ink-3">Текст приветствия</span>
                <textarea
                  value={intro}
                  onChange={(e) => { setIntro(e.target.value); setDirty(true); }}
                  disabled={!canEdit}
                  rows={3}
                  maxLength={500}
                  placeholder={DEFAULT_INTRO_HINT + "  (оставьте пустым для значения по умолчанию)"}
                  className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13.5 text-ink-1 bg-surface focus:border-accent outline-none resize-y disabled:opacity-60"
                />
                <span className="font-mono text-10.5 text-ink-4">до 500 символов</span>
              </label>

              <div className="text-11.5 text-ink-3 space-y-0.5">
                <div>Можно использовать плейсхолдеры:</div>
                <ul className="ml-3 list-disc">
                  <li><code className="font-mono bg-surface2 px-1">{"{tenant_name}"}</code> — название вашей УК</li>
                  <li><code className="font-mono bg-surface2 px-1">{"{bot_handle}"}</code> — @username бота</li>
                </ul>
              </div>

              <Restrict min="tenant_admin">
                <button
                  type="button"
                  onClick={onResetIntroToDefault}
                  className="font-mono text-11 px-2 py-1 border border-line text-ink-3 rounded-sm hover:bg-surface2 hover:text-ink-1 transition-colors"
                >
                  ↺ вернуть приветствие по умолчанию
                </button>
              </Restrict>

              <div className="mt-3 p-3 border border-line-soft bg-surface rounded-sm">
                <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-ink-3 mb-1">
                  предпросмотр первой строки
                </div>
                <div className="text-13.5 text-ink-1 whitespace-pre-wrap">
                  {introPreview}
                </div>
                <div className="font-mono text-10.5 text-ink-4 mt-1.5">
                  ниже бот добавит блоки «Что умею», «Правила», «Команды» — автоматически
                </div>
              </div>
            </section>

            <section className="space-y-3 pt-2 border-t border-line-soft">
              <div>
                <h3 className="font-medium text-14 text-ink-1 mb-1">Текст помощи</h3>
                <p className="text-12.5 text-ink-3 leading-[1.5]">
                  Что бот отвечает на команду «<code className="font-mono bg-surface2 px-1">помощь</code>»
                  в чате. В отличие от приветствия — это сообщение целиком ваше, системные блоки
                  не добавляются. Оставьте пустым, чтобы использовать текст по умолчанию.
                </p>
              </div>

              <label className="block">
                <span className="font-mono text-12 text-ink-3">Сообщение помощи</span>
                <textarea
                  value={help}
                  onChange={(e) => { setHelp(e.target.value); setDirty(true); }}
                  disabled={!canEdit}
                  rows={8}
                  maxLength={2000}
                  placeholder="Оставьте пустым для значения по умолчанию"
                  className="w-full mt-1 px-3 py-2 border border-line rounded-sm text-13.5 text-ink-1 bg-surface focus:border-accent outline-none resize-y disabled:opacity-60"
                />
                <span className="font-mono text-10.5 text-ink-4">до 2000 символов</span>
              </label>

              <div className="text-11.5 text-ink-3 space-y-0.5">
                <div>Можно использовать плейсхолдеры:</div>
                <ul className="ml-3 list-disc">
                  <li><code className="font-mono bg-surface2 px-1">{"{tenant_name}"}</code> — название вашей УК</li>
                  <li><code className="font-mono bg-surface2 px-1">{"{bot_handle}"}</code> — @username бота</li>
                </ul>
              </div>

              <Restrict min="tenant_admin">
                <button
                  type="button"
                  onClick={onResetHelpToDefault}
                  className="font-mono text-11 px-2 py-1 border border-line text-ink-3 rounded-sm hover:bg-surface2 hover:text-ink-1 transition-colors"
                >
                  ↺ вернуть помощь по умолчанию
                </button>
              </Restrict>

              <div className="mt-3 p-3 border border-line-soft bg-surface rounded-sm">
                <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-ink-3 mb-1">
                  предпросмотр
                </div>
                <div className="text-13.5 text-ink-1 whitespace-pre-wrap">
                  {helpPreview}
                </div>
              </div>
            </section>

            <Restrict min="tenant_admin">
              <div className="flex justify-end gap-2 pt-2">
                <Button onClick={onReset} disabled={!dirty || save.isPending}>
                  Отменить
                </Button>
                <Button
                  variant="primary"
                  onClick={() => save.mutate()}
                  disabled={!dirty || save.isPending || !canEdit}
                >
                  {save.isPending ? "Сохраняю…" : "Сохранить"}
                </Button>
              </div>
            </Restrict>
          </div>
        ) : null}
      </Page>
    </>
  );
}

function ReadOnlyBlock({ t }: { t: TenantProfileOut }) {
  return (
    <section className="grid grid-cols-3 gap-4 text-13">
      <ReadOnlyField label="название" value={t.name} />
      <ReadOnlyField label="slug" value={t.slug} mono />
      <ReadOnlyField label="часовой пояс" value={t.timezone} mono />
    </section>
  );
}

function ReadOnlyField({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div>
      <div className="font-mono text-10.5 uppercase tracking-[0.04em] text-ink-3 mb-1">{label}</div>
      <div className={mono ? "font-mono text-12.5 text-ink-1" : "text-13 text-ink-1"}>{value}</div>
    </div>
  );
}
