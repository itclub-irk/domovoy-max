import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Api } from "@/lib/api";
import { clearMustChangePassword } from "@/lib/auth";
import { Page, Topbar } from "@/components/Layout";
import { PageHeading } from "@/components/PageHeading";
import { Button } from "@/components/Button";
import { useToast } from "@/components/Toast";

export default function Security() {
  return (
    <>
      <Topbar crumbs={["Настройки", "Безопасность"]} />
      <Page>
        <PageHeading
          kicker="Настройки · Учётная запись"
          title="Безопасность"
          tagline="Смена пароля и настройка двухфакторной аутентификации (2FA). Рекомендуем включить 2FA — это защищает от утечки пароля."
        />

        <div className="grid grid-cols-2 gap-10 max-w-[900px] anim-fade-up d-1">
          <ChangePasswordCard />
          <TwoFactorCard />
        </div>
      </Page>
    </>
  );
}

/* ─── Change password ─────────────────────────────────────────────────── */

function ChangePasswordCard() {
  const toast = useToast();
  const [cur, setCur] = useState("");
  const [next, setNext] = useState("");
  const [next2, setNext2] = useState("");

  const mut = useMutation({
    mutationFn: () => Api.auth.changePassword(cur, next),
    onSuccess: () => {
      clearMustChangePassword();
      toast({ title: "Пароль изменён", kind: "ok" });
      setCur(""); setNext(""); setNext2("");
    },
    onError: (e: Error) => toast({ title: "Не удалось", body: e.message, kind: "danger" }),
  });

  const valid = cur && next && next === next2 && next.length >= 8;

  return (
    <div className="border border-line bg-surface p-6">
      <h2 className="font-medium text-16 text-ink-1 mb-1">Сменить пароль</h2>
      <p className="text-12.5 text-ink-3 mb-5">Минимум 8 символов.</p>

      <Field label="текущий пароль">
        <input
          type="password"
          autoComplete="current-password"
          value={cur}
          onChange={(e) => setCur(e.target.value)}
          className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none"
        />
      </Field>
      <Field label="новый пароль">
        <input
          type="password"
          autoComplete="new-password"
          value={next}
          onChange={(e) => setNext(e.target.value)}
          className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none"
        />
      </Field>
      <Field label="повторите новый">
        <input
          type="password"
          autoComplete="new-password"
          value={next2}
          onChange={(e) => setNext2(e.target.value)}
          className="w-full px-3 py-2.5 border border-line bg-paper text-14 text-ink-1 focus:border-accent focus:outline-none"
        />
        {next && next2 && next !== next2 && (
          <div className="text-11 text-danger mt-1">пароли не совпадают</div>
        )}
      </Field>

      <div className="flex justify-end mt-5">
        <Button
          variant="primary"
          disabled={!valid || mut.isPending}
          onClick={() => mut.mutate()}
        >
          {mut.isPending ? "Меняю…" : "Сменить пароль"}
        </Button>
      </div>
    </div>
  );
}

/* ─── 2FA ─────────────────────────────────────────────────────────────── */

function TwoFactorCard() {
  const qc = useQueryClient();
  const toast = useToast();
  const me = useQuery({ queryKey: ["me"], queryFn: Api.me });
  const [secret, setSecret] = useState<string | null>(null);
  const [uri, setUri] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [disableCode, setDisableCode] = useState("");

  const setupMut = useMutation({
    mutationFn: () => Api.auth.setup2FA(),
    onSuccess: (data) => {
      setSecret(data.secret);
      setUri(data.provisioning_uri);
    },
    onError: (e: Error) => toast({ title: "Не удалось начать настройку", body: e.message, kind: "danger" }),
  });

  const enableMut = useMutation({
    mutationFn: () => Api.auth.enable2FA(code),
    onSuccess: () => {
      toast({ title: "2FA включена", kind: "ok" });
      setSecret(null); setUri(null); setCode("");
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось включить", body: e.message, kind: "danger" }),
  });

  const disableMut = useMutation({
    mutationFn: () => Api.auth.disable2FA(disableCode),
    onSuccess: () => {
      toast({ title: "2FA отключена", kind: "ok" });
      setDisableCode("");
      qc.invalidateQueries({ queryKey: ["me"] });
    },
    onError: (e: Error) => toast({ title: "Не удалось отключить", body: e.message, kind: "danger" }),
  });

  return (
    <div className="border border-line bg-surface p-6">
      <h2 className="font-medium text-16 text-ink-1 mb-1">Двухфакторная аутентификация (2FA)</h2>
      <p className="text-12.5 text-ink-3 mb-5">
        Если включить, при логине будет дополнительно спрашивать 6-значный код из приложения-аутентификатора (Google Authenticator, Authy, 1Password и т.п.).
      </p>

      <div className="mb-5">
        <span className="font-mono text-11 text-ink-3">статус: </span>
        {me.data?.totp_enabled
          ? <span className="font-mono text-11 text-accent font-medium">● включена</span>
          : <span className="font-mono text-11 text-ink-4">○ выключена</span>}
      </div>

      {me.data?.totp_enabled ? (
        <div>
          <Field label="код 2FA из приложения">
            <input
              type="text" inputMode="numeric" autoComplete="one-time-code"
              value={disableCode} onChange={(e) => setDisableCode(e.target.value)}
              placeholder="000 000"
              className="w-full px-3 py-2.5 border border-line bg-paper font-mono text-14 text-ink-1 focus:border-accent focus:outline-none"
            />
          </Field>
          <div className="flex justify-end mt-5">
            <Button
              variant="danger"
              disabled={!disableCode || disableMut.isPending}
              onClick={() => disableMut.mutate()}
            >
              {disableMut.isPending ? "…" : "Отключить 2FA"}
            </Button>
          </div>
        </div>
      ) : !secret ? (
        <Button variant="primary" onClick={() => setupMut.mutate()} disabled={setupMut.isPending}>
          {setupMut.isPending ? "…" : "Включить 2FA"}
        </Button>
      ) : (
        <div className="space-y-4">
          <div>
            <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 mb-2">шаг 1 — добавьте в приложение</div>
            <div className="border border-line-soft bg-paper p-4 font-mono text-12 text-ink-1 break-all">
              {secret}
            </div>
            <div className="text-11.5 text-ink-3 mt-2">
              Или отсканируйте provisioning URI (вставьте в QR-генератор):
              <div className="border border-line-soft bg-paper p-2 mt-1 font-mono text-10 text-ink-2 break-all">
                {uri}
              </div>
            </div>
          </div>

          <div>
            <div className="font-mono text-11.5 tracking-[0.04em] text-ink-3 mb-2">шаг 2 — подтвердите код</div>
            <input
              type="text" inputMode="numeric" autoComplete="one-time-code"
              value={code} onChange={(e) => setCode(e.target.value)}
              placeholder="000 000"
              className="w-full px-3 py-2.5 border border-line bg-paper font-mono text-14 text-ink-1 focus:border-accent focus:outline-none"
            />
          </div>

          <div className="flex justify-between">
            <Button onClick={() => { setSecret(null); setUri(null); setCode(""); }}>Отмена</Button>
            <Button
              variant="primary"
              disabled={!code || enableMut.isPending}
              onClick={() => enableMut.mutate()}
            >
              {enableMut.isPending ? "…" : "Включить"}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="mb-4">
      <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">{label}</label>
      {children}
    </div>
  );
}
