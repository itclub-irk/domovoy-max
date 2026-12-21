import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { login } from "@/lib/api";
import { Button } from "@/components/Button";

export default function Login() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [totp, setTotp] = useState("");
  const [needsTotp, setNeedsTotp] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      await login(email.trim(), password, totp.trim() || undefined);
      navigate("/", { replace: true });
    } catch (err) {
      const m = err instanceof Error ? err.message : "Не удалось войти";
      if (m.toLowerCase().includes("2fa") || m.toLowerCase().includes("totp")) {
        setNeedsTotp(true);
      }
      setError(m);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center px-6">
      <div className="w-[420px] anim-fade-up">
        <div className="flex items-center gap-2.5 mb-10">
          <span className="relative w-[18px] h-[18px] border-[1.5px] border-accent before:absolute before:inset-[3px] before:bg-accent" />
          <span className="font-semibold text-[15px]">Чат бот ЖКХ</span>
          <span className="font-mono text-11.5 text-ink-3 ml-1">админ-консоль</span>
        </div>

        <h1 className="font-semibold text-[34px] -tracking-[0.02em] leading-[1.05] text-ink-1 mb-3">
          Вход в систему
        </h1>
        <p className="text-13.5 text-ink-2 leading-[1.55] mb-8">
          Введите email и пароль вашей учётной записи. Если 2FA включена — после пароля попросит код из приложения-аутентификатора.
        </p>

        <form onSubmit={onSubmit} className="space-y-5">
          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">email</label>
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              autoFocus
              autoComplete="email"
              required
              className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 text-14 focus:border-accent focus:outline-none transition-colors"
            />
          </div>

          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">пароль</label>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="••••••••"
              autoComplete="current-password"
              required
              className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 text-14 focus:border-accent focus:outline-none transition-colors"
            />
          </div>

          {needsTotp && (
            <div className="anim-fade-up">
              <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">
                код 2FA
                <span className="ml-1.5 text-ink-4 text-11 tracking-normal">из приложения-аутентификатора (Google Authenticator, Authy, 1Password)</span>
              </label>
              <input
                type="text"
                value={totp}
                onChange={(e) => setTotp(e.target.value)}
                placeholder="000 000"
                autoComplete="one-time-code"
                inputMode="numeric"
                autoFocus
                className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 font-mono text-14 focus:border-accent focus:outline-none transition-colors"
              />
            </div>
          )}

          {error && (
            <div className="text-13 text-danger border-l-2 border-danger pl-3 py-1">
              {error}
            </div>
          )}

          <Button
            type="submit"
            variant="primary"
            disabled={loading || !email.trim() || !password}
            className="w-full justify-center"
          >
            {loading ? "Проверка…" : "Войти"}
          </Button>
        </form>

        <div className="mt-10 font-mono text-11 text-ink-3 leading-[1.7] tracking-[0.02em] border-t border-line-soft pt-5">
          <div>tenant · demo · Демонстрационная УК</div>
          <div>api · v1.0</div>
          <div className="text-ink-4">build · f47c635</div>
        </div>
      </div>
    </div>
  );
}
