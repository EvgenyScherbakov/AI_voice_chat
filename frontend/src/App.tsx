import { useEffect, useState } from 'react'
import { Navigate, Route, Routes, useNavigate } from 'react-router-dom'
import { me as apiMe, logout as apiLogout } from './lib/api'
import type { User } from './types'
import { LoginPage } from './pages/LoginPage'
import { ChatPage } from './pages/ChatPage'

export function App() {
  const [user, setUser] = useState<User | null>(null)
  const [loading, setLoading] = useState(true)
  const navigate = useNavigate()

  useEffect(() => {
    let mounted = true
    apiMe()
      .then((u) => {
        if (mounted) setUser(u)
      })
      .finally(() => {
        if (mounted) setLoading(false)
      })
    return () => {
      mounted = false
    }
  }, [])

  const handleLoggedIn = (u: User) => {
    setUser(u)
    navigate('/', { replace: true })
  }

  const handleLogout = async () => {
    try {
      await apiLogout()
    } finally {
      setUser(null)
      navigate('/login', { replace: true })
    }
  }

  if (loading) {
    return (
      <div className="app-loading">
        <div className="app-loading-card">
          <div className="spinner" aria-hidden="true" />
          <div>Загрузка…</div>
        </div>
      </div>
    )
  }

  return (
    <Routes>
      <Route
        path="/login"
        element={user ? <Navigate to="/" replace /> : <LoginPage onLoggedIn={handleLoggedIn} />}
      />
      <Route
        path="/"
        element={user ? <ChatPage user={user} onLogout={handleLogout} /> : <Navigate to="/login" replace />}
      />
      <Route path="*" element={<Navigate to={user ? '/' : '/login'} replace />} />
    </Routes>
  )
}
