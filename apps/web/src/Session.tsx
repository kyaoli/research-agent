import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { App } from './App'
import { api, ApiError } from './api'
import type { User } from './api'

const sessionUpdate = 'research-workbench.session-change'

export function Session() {
  const [user, setUser] = useState<User | null>()
  const [mode, setMode] = useState<'login' | 'register'>('login')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const abort = new AbortController()
    api.me(abort.signal).then(({ user }) => setUser(user)).catch((err) => {
      if (abort.signal.aborted) return
      if (!(err instanceof ApiError && err.status === 401)) setError('无法读取登录状态，请检查网络。')
      setUser(null)
    })
    const expired = () => { setUser(null); setError('登录已过期，请重新登录。') }
    const changed = (event: StorageEvent) => { if (event.key === sessionUpdate) window.location.reload() }
    window.addEventListener('session-expired', expired)
    window.addEventListener('storage', changed)
    return () => {
      abort.abort()
      window.removeEventListener('session-expired', expired)
      window.removeEventListener('storage', changed)
    }
  }, [])

  async function authenticate(action: 'login' | 'register' | 'demo' | 'logout') {
    setBusy(true)
    setError('')
    try {
      if (action === 'logout') {
        try { await api.logout() } catch (err) {
          if (!(err instanceof ApiError && err.status === 401)) throw err
        }
        setUser(null)
      }
      else {
        const session = action === 'demo' ? await api.demo() : await api.signIn(action, username, password)
        setUser(session.user)
      }
      setPassword('')
      setUsername('')
      setMode('login')
      try { localStorage.setItem(sessionUpdate, String(Date.now())) } catch { /* Storage is optional. */ }
    } catch (err) {
      setError(err instanceof ApiError && err.message ? err.message : '请求失败，请重试。')
    } finally { setBusy(false) }
  }

  if (user) return <App key={user.id} user={user} sessionBusy={busy} sessionError={error}
    onLogout={() => void authenticate('logout')} />
  if (user === undefined) return <main className="session-screen" role="status">正在读取登录状态…</main>

  function submit(event: FormEvent) {
    event.preventDefault()
    void authenticate(mode)
  }

  const registering = mode === 'register'
  return <main className="session-screen">
    <section className="session-card" aria-labelledby="session-title">
      <div className="brand"><img src="/workbench.svg" alt="" />文档研读台</div>
      <h1 id="session-title">{registering ? '注册账号' : '登录工作台'}</h1>
      <form onSubmit={submit}>
        <label>用户名<input required maxLength={64} value={username} autoComplete="username"
          onChange={(event) => setUsername(event.target.value)} /></label>
        {registering && <p className="list-hint">用户名为 3–64 位英文字母、数字或下划线，可含点和短横线。密码为 8–128 个字符。</p>}
        <label>密码<input required minLength={registering ? 8 : undefined} maxLength={128} type="password" value={password}
          autoComplete={registering ? 'new-password' : 'current-password'}
          onChange={(event) => setPassword(event.target.value)} /></label>
        {error && <p role="alert">{error}</p>}
        <button className="button primary" disabled={busy}>{registering ? '注册并登录' : '登录'}</button>
      </form>
      <button type="button" className="button secondary" disabled={busy}
        onClick={() => void authenticate('demo')}>一键体验 Demo</button>
      <button type="button" className="text-button" disabled={busy} onClick={() => {
        setError(''); setPassword(''); setMode(registering ? 'login' : 'register')
      }}>{registering ? '已有账号，去登录' : '创建账号'}</button>
    </section>
  </main>
}
