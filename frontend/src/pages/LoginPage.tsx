import { FormEvent, useState } from 'react'
import { ApiError, login } from '../lib/api'
import type { User } from '../types'
import { Logo } from '../components/Logo'

interface Props {
  onLoggedIn: (user: User) => void
}

export function LoginPage({ onLoggedIn }: Props) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    setError(null)
    setBusy(true)
    try {
      const user = await login(username.trim(), password)
      onLoggedIn(user)
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setError('Неверный логин или пароль')
      } else if (err instanceof ApiError) {
        setError(err.message)
      } else {
        setError('Не удалось выполнить вход. Попробуйте ещё раз.')
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="login-page">
      <div className="login-brand">
        <div className="brand-row">
          <Logo className="logo on-navy" />
          <div>ЦИК России · AI-ассистент</div>
        </div>
        <h1>Официальная информация — понятно и доступно</h1>
        <p>Демонстрационный стенд: ответы на вопросы об избирательном процессе Российской Федерации.</p>

        <div className="features">
          <div className="feature">
            <div className="ic" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
            </div>
            <div>Текстовый чат с понятными разъяснениями по процедурам и терминам.</div>
          </div>
          <div className="feature">
            <div className="ic" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/></svg>
            </div>
            <div>Голосовой режим: задавайте вопросы и слушайте ответы.</div>
          </div>
          <div className="feature">
            <div className="ic" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><path d="M12 3 20 6v6c0 5-3.5 7.5-8 9-4.5-1.5-8-4-8-9V6l8-3Z"/><path d="m9 12 2 2 4-5"/></svg>
            </div>
            <div>Ответы опираются на проверенную базу знаний и официальный сайт ЦИК.</div>
          </div>
        </div>

        <footer>Демонстрационный стенд. Не является официальным сервисом ЦИК России.</footer>
      </div>

      <div className="login-side">
        <form className="login-card" onSubmit={submit}>
          <h2>Вход в систему</h2>
          <p className="sub">Войдите, чтобы начать диалог с ассистентом.</p>

          <div className="field">
            <label htmlFor="username">Логин</label>
            <div className="input-wrap">
              <input
                id="username"
                name="username"
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="Введите логин"
                required
                maxLength={128}
              />
            </div>
          </div>

          <div className="field">
            <label htmlFor="password">Пароль</label>
            <div className="input-wrap">
              <input
                id="password"
                name="password"
                type={showPassword ? 'text' : 'password'}
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Введите пароль"
                required
                maxLength={256}
              />
              <button
                type="button"
                className="eye"
                onClick={() => setShowPassword((v) => !v)}
                aria-label={showPassword ? 'Скрыть пароль' : 'Показать пароль'}
                aria-pressed={showPassword}
              >
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  {showPassword ? (
                    <>
                      <path d="M3 3l18 18" />
                      <path d="M10.6 10.7a2 2 0 1 0 2.8 2.8" />
                      <path d="M9.5 5.1A11.4 11.4 0 0 1 12 4.8c5 0 8.7 3.4 10 7.2a11.6 11.6 0 0 1-4.1 5.3M6.2 6.3C3.8 7.7 2.3 9.8 1.5 12c1.3 3.8 5 7.2 10.5 7.2 1.6 0 3-.3 4.3-.8" />
                    </>
                  ) : (
                    <>
                      <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7Z" />
                      <circle cx="12" cy="12" r="3" />
                    </>
                  )}
                </svg>
              </button>
            </div>
          </div>

          {error && <div className="login-error" role="alert">{error}</div>}

          <button className="btn-primary" type="submit" disabled={busy}>
            {busy ? 'Вход…' : 'Войти'}
          </button>

          <p className="legal">Продолжая, вы подтверждаете, что это демонстрационный стенд и не официальный сервис.</p>
        </form>
      </div>
    </section>
  )
}
