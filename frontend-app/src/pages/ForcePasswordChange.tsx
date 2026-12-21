import { useState, type FormEvent } from "react";
import { useNavigate } from "react-router-dom";
import { Api } from "@/lib/api";
import { clearMustChangePassword } from "@/lib/auth";
import { Button } from "@/components/Button";

export default function ForcePasswordChange() {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [next2, setNext2] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const navigate = useNavigate();

  const valid = current && next && next === next2 && next.length >= 8;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);
    try {
      await Api.auth.changePassword(current, next);
      clearMustChangePassword();
      navigate("/", { replace: true });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Не удалось сменить пароль");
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
          Смена пароля
        </h1>
        <p className="text-13.5 text-ink-2 leading-[1.55] mb-8">
          Пароль выдан администратором или сброшен — задайте свой, чтобы продолжить работу.
        </p>

        <form onSubmit={onSubmit} className="space-y-5">
          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">текущий пароль</label>
            <input
              type="password"
              value={current}
              onChange={(e) => setCurrent(e.target.value)}
              autoComplete="current-password"
              autoFocus
              required
              className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 text-14 focus:border-accent focus:outline-none transition-colors"
            />
          </div>

          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">новый пароль</label>
            <input
              type="password"
              value={next}
              onChange={(e) => setNext(e.target.value)}
              autoComplete="new-password"
              required
              className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 text-14 focus:border-accent focus:outline-none transition-colors"
            />
            <div className="text-11 text-ink-4 mt-1">минимум 8 символов</div>
          </div>

          <div>
            <label className="font-mono text-11.5 tracking-[0.04em] text-ink-3 block mb-1.5">повторите новый</label>
            <input
              type="password"
              value={next2}
              onChange={(e) => setNext2(e.target.value)}
              autoComplete="new-password"
              required
              className="w-full px-3 py-2.5 border border-line bg-surface text-ink-1 text-14 focus:border-accent focus:outline-none transition-colors"
            />
            {next && next2 && next !== next2 && (
              <div className="text-11 text-danger mt-1">пароли не совпадают</div>
            )}
          </div>

          {error && (
            <div className="text-13 text-danger border-l-2 border-danger pl-3 py-1">
              {error}
            </div>
          )}

          <Button
            type="submit"
            variant="primary"
            disabled={!valid || loading}
            className="w-full justify-center"
          >
            {loading ? "Меняю…" : "Сменить пароль"}
          </Button>
        </form>
      </div>
    </div>
  );
}
