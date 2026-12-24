import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import type { Components } from 'react-markdown'
import { ApiError, streamChat } from '../lib/api'
import type { SourceItem } from '../types'
import {
  dialogTitleFromText,
  loadActiveDialogId,
  loadDialogs,
  makeMessage,
  newDialog,
  saveActiveDialogId,
  saveDialogs,
} from '../lib/storage'
import type { ChatMessage, Dialog, User } from '../types'
import { Logo } from '../components/Logo'
import { VoiceOverlay } from '../components/VoiceOverlay'

interface Props {
  user: User
  onLogout: () => void
}

const SUGGESTIONS = [
  'Как найти свой избирательный участок?',
  'Что такое «Мобильный избиратель»?',
  'Как проголосовать по месту пребывания?',
  'Какие документы нужны для голосования?',
]

const mdComponents: Components = {
  // Disallow raw HTML by default (react-markdown doesn't render it unless rehypeRaw is used).
  a: ({ children }) => <span className="md-link">{children}</span>,
}

function formatTime(ts: number): string {
  try {
    return new Date(ts).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' })
  } catch {
    return ''
  }
}

function sourceHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 0) return 'П'
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase()
  return (parts[0][0] + parts[1][0]).toUpperCase()
}

export function ChatPage({ user, onLogout }: Props) {
  const [dialogs, setDialogs] = useState<Dialog[]>(() => loadDialogs(user.username))
  const [activeId, setActiveId] = useState<string | null>(() => {
    const stored = loadActiveDialogId(user.username)
    const ds = loadDialogs(user.username)
    if (stored && ds.some((d) => d.id === stored)) return stored
    return ds[0]?.id ?? null
  })
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [input, setInput] = useState('')
  const [isStreaming, setIsStreaming] = useState(false)
  const [statusText, setStatusText] = useState('Готов к работе')
  const [toast, setToast] = useState<string | null>(null)
  const [voiceOpen, setVoiceOpen] = useState(false)
  const [searchingMsgId, setSearchingMsgId] = useState<string | null>(null)
  const [lastFailedUserText, setLastFailedUserText] = useState<string | null>(null)

  const abortRef = useRef<AbortController | null>(null)
  const threadRef = useRef<HTMLDivElement | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const streamDoneRef = useRef(false)

  // Ensure there is at least one dialog
  useEffect(() => {
    if (dialogs.length === 0) {
      const d = newDialog()
      setDialogs([d])
      setActiveId(d.id)
    }
  }, [dialogs.length])

  const activeDialog = useMemo(
    () => dialogs.find((d) => d.id === activeId) ?? dialogs[0] ?? null,
    [dialogs, activeId],
  )

  // Persist
  useEffect(() => {
    saveDialogs(user.username, dialogs)
  }, [dialogs, user.username])

  useEffect(() => {
    saveActiveDialogId(user.username, activeId)
  }, [activeId, user.username])

  // Auto-scroll on messages change
  useEffect(() => {
    const el = threadRef.current
    if (!el) return
    el.scrollTop = el.scrollHeight
  }, [activeDialog?.messages.length, isStreaming])

  // Toast auto-hide
  useEffect(() => {
    if (!toast) return
    const t = window.setTimeout(() => setToast(null), 2600)
    return () => window.clearTimeout(t)
  }, [toast])

  const updateDialog = useCallback((id: string, updater: (d: Dialog) => Dialog) => {
    setDialogs((prev) => {
      const next = prev.map((d) => (d.id === id ? updater(d) : d))
      next.sort((a, b) => b.updatedAt - a.updatedAt)
      return next
    })
  }, [])

  const createNewDialog = () => {
    if (isStreaming) return
    const d = newDialog()
    setDialogs((prev) => [d, ...prev])
    setActiveId(d.id)
    setLastFailedUserText(null)
    setSidebarOpen(false)
    setInput('')
  }

  const deleteDialog = (id: string) => {
    if (isStreaming) return
    setDialogs((prev) => {
      const next = prev.filter((d) => d.id !== id)
      if (activeId === id) {
        const fallback = next[0]?.id ?? null
        setActiveId(fallback)
      }
      return next
    })
  }

  const selectDialog = (id: string) => {
    if (isStreaming) return
    setActiveId(id)
    setSidebarOpen(false)
  }

  const growTextarea = () => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = Math.min(el.scrollHeight, 160) + 'px'
  }

  useEffect(() => {
    growTextarea()
  }, [input])

  const sendText = async (text: string) => {
    const trimmed = text.trim()
    if (!trimmed || isStreaming || !activeDialog) return
    if (trimmed.length > 4000) {
      setToast('Сообщение слишком длинное (максимум 4000 символов).')
      return
    }

    const dialogId = activeDialog.id
    const lastMsg = activeDialog.messages[activeDialog.messages.length - 1]
    const isRetry = lastFailedUserText === trimmed && lastMsg?.role === 'user' && lastMsg.content === trimmed

    setLastFailedUserText(null)
    const assistantMsg = makeMessage('assistant', '')

    let historyForRequest: { role: 'user' | 'assistant'; content: string }[]
    if (isRetry) {
      historyForRequest = activeDialog.messages.map((m) => ({ role: m.role, content: m.content }))
      updateDialog(dialogId, (d) => ({
        ...d,
        updatedAt: Date.now(),
        messages: [...d.messages, assistantMsg],
      }))
    } else {
      const userMsg = makeMessage('user', trimmed)
      historyForRequest = [...activeDialog.messages, userMsg].map((m) => ({
        role: m.role,
        content: m.content,
      }))
      updateDialog(dialogId, (d) => {
        const isFirst = d.messages.length === 0
        return {
          ...d,
          title: isFirst ? dialogTitleFromText(trimmed) : d.title,
          updatedAt: Date.now(),
          messages: [...d.messages, userMsg, assistantMsg],
        }
      })
    }

    setInput('')
    setIsStreaming(true)
    setSearchingMsgId(null)
    setStatusText('Формируется ответ…')
    streamDoneRef.current = false

    const controller = new AbortController()
    abortRef.current = controller

    try {
      await streamChat(
        historyForRequest,
        {
          onDelta: (delta) => {
            updateDialog(dialogId, (d) => {
              const msgs = [...d.messages]
              const last = msgs[msgs.length - 1]
              if (last && last.role === 'assistant') {
                msgs[msgs.length - 1] = { ...last, content: last.content + delta }
              }
              return { ...d, updatedAt: Date.now(), messages: msgs }
            })
          },
          onStatus: (state) => {
            setSearchingMsgId(state === 'searching' ? assistantMsg.id : null)
          },
          onSources: (items) => {
            updateDialog(dialogId, (d) => {
              const msgs = [...d.messages]
              const last = msgs[msgs.length - 1]
              if (last && last.role === 'assistant') {
                const seen = new Set<string>()
                const merged: typeof items = []
                for (const s of [...(last._sources || []), ...items]) {
                  if (s.url && !seen.has(s.url)) {
                    seen.add(s.url)
                    merged.push(s)
                  }
                }
                msgs[msgs.length - 1] = { ...last, _sources: merged }
              }
              return { ...d, updatedAt: Date.now(), messages: msgs }
            })
          },
          onDone: () => {
            streamDoneRef.current = true
            setSearchingMsgId(null)
          },
          onError: (message) => {
            streamDoneRef.current = true // handled
            updateDialog(dialogId, (d) => {
              // remove empty assistant placeholder
              const msgs = d.messages.filter((m, idx) => !(idx === d.messages.length - 1 && m.role === 'assistant' && !m.content))
              return { ...d, updatedAt: Date.now(), messages: msgs }
            })
            setLastFailedUserText(trimmed)
            setToast(message || 'Не удалось получить ответ.')
          },
        },
        controller.signal,
      )

      // If stream ended without done and without explicit error event
      if (!streamDoneRef.current && !controller.signal.aborted) {
        updateDialog(dialogId, (d) => {
          const msgs = [...d.messages]
          const last = msgs[msgs.length - 1]
          if (last && last.role === 'assistant' && !last.content) {
            msgs.pop()
          }
          return { ...d, updatedAt: Date.now(), messages: msgs }
        })
        setLastFailedUserText(trimmed)
        setToast('Соединение прервано. Попробуйте ещё раз.')
      }
    } catch (err) {
      if ((err as any)?.name === 'AbortError') {
        // user stopped: keep partial answer if any, otherwise remove empty
        updateDialog(dialogId, (d) => {
          const msgs = [...d.messages]
          const last = msgs[msgs.length - 1]
          if (last && last.role === 'assistant' && !last.content) {
            msgs.pop()
          }
          return { ...d, updatedAt: Date.now(), messages: msgs }
        })
      } else if (err instanceof ApiError) {
        if (err.status === 401) {
          setToast('Сессия истекла. Войдите снова.')
          onLogout()
          return
        }
        updateDialog(dialogId, (d) => {
          const msgs = d.messages.filter((m, idx) => !(idx === d.messages.length - 1 && m.role === 'assistant' && !m.content))
          return { ...d, updatedAt: Date.now(), messages: msgs }
        })
        setLastFailedUserText(trimmed)
        setToast(err.message)
      } else {
        updateDialog(dialogId, (d) => {
          const msgs = d.messages.filter((m, idx) => !(idx === d.messages.length - 1 && m.role === 'assistant' && !m.content))
          return { ...d, updatedAt: Date.now(), messages: msgs }
        })
        setLastFailedUserText(trimmed)
        setToast('Ошибка соединения. Попробуйте ещё раз.')
      }
    } finally {
      setIsStreaming(false)
      setSearchingMsgId(null)
      setStatusText('Готов к работе')
      abortRef.current = null
    }
  }

  const onStop = () => {
    abortRef.current?.abort()
  }

  const onRetry = () => {
    if (lastFailedUserText && !isStreaming) {
      void sendText(lastFailedUserText)
    }
  }

  const onComposerKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      void sendText(input)
    }
  }

  const copyToClipboard = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setToast('Скопировано')
    } catch {
      // fallback
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      try {
        document.execCommand('copy')
        setToast('Скопировано')
      } catch {
        setToast('Не удалось скопировать')
      } finally {
        document.body.removeChild(ta)
      }
    }
  }

  const showEmpty = !activeDialog || activeDialog.messages.length === 0

  return (
    <section className="app-layout">
      <aside className={`sidebar ${sidebarOpen ? 'open' : ''}`}>
        <div className="side-brand">
          <Logo className="logo on-navy" />
          <div>
            <b>AI-ассистент</b>
            <span>ЦИК России · демо</span>
          </div>
        </div>

        <button className="new-chat" onClick={createNewDialog} disabled={isStreaming}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
            <path d="M12 5v14M5 12h14" />
          </svg>
          Новый диалог
        </button>

        <div className="side-label">История</div>
        <div className="chat-list">
          {dialogs.map((d) => (
            <div key={d.id} className={`chat-item-row ${d.id === activeDialog?.id ? 'active' : ''}`}>
              <button className="chat-item" onClick={() => selectDialog(d.id)} title={d.title}>
                <span className="chat-item-title">{d.title}</span>
              </button>
              <button
                className="chat-item-del"
                aria-label="Удалить диалог"
                title="Удалить"
                onClick={(e) => {
                  e.stopPropagation()
                  deleteDialog(d.id)
                }}
                disabled={isStreaming}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                  <path d="M3 6h18M8 6V4h8v2M7 6l1 14h8l1-14" />
                </svg>
              </button>
            </div>
          ))}
        </div>

        <div className="side-bottom">
          <div className="avatar" aria-hidden="true">{initials(user.display_name || user.username)}</div>
          <div className="who">
            <b>{user.display_name || user.username}</b>
            <span>Демо-доступ</span>
          </div>
          <button className="icon-btn" onClick={onLogout} aria-label="Выйти" title="Выйти">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              <path d="M9 21H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3M16 17l5-5-5-5M21 12H9" />
            </svg>
          </button>
        </div>
      </aside>

      {sidebarOpen && <button className="sidebar-overlay" aria-label="Закрыть меню" onClick={() => setSidebarOpen(false)} />}

      <div className="main">
        <header className="topbar">
          <button className="burger" onClick={() => setSidebarOpen((v) => !v)} aria-label="Меню">
            <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              <path d="M4 7h16M4 12h16M4 17h16" />
            </svg>
          </button>
          <h2>AI-ассистент ЦИК России</h2>
          <span className="badge">Демо-стенд</span>
          <div className="status">
            <span className={`dot ${isStreaming ? 'busy' : ''}`} aria-hidden="true" />
            <span>{statusText}</span>
          </div>
        </header>

        <div className="scroll" ref={threadRef}>
          <div className="thread">
            {showEmpty && (
              <div className="empty">
                <div className="mark" aria-hidden="true">
                  <svg width="40" height="40" viewBox="0 0 32 32" fill="none">
                    <rect x="5" y="14" width="22" height="13" rx="2.5" fill="currentColor" />
                    <rect x="12" y="18" width="8" height="2" rx="1" fill="#EEF3FE" />
                    <g transform="rotate(-8 16 9)">
                      <rect x="11" y="3" width="10" height="12" rx="1.5" fill="#fff" stroke="currentColor" strokeWidth="1.4" />
                      <path d="M13.5 8.5l2 2 3.5-4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
                    </g>
                  </svg>
                </div>
                <h3>Здравствуйте! Чем могу помочь?</h3>
                <p>Я отвечу на вопросы об избирательном процессе. Выберите тему или задайте вопрос своими словами.</p>
                <div className="chips">
                  {SUGGESTIONS.map((s) => (
                    <button key={s} className="chip" onClick={() => void sendText(s)}>
                      {s}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {activeDialog?.messages.map((m, idx) => {
              const isLast = idx === activeDialog.messages.length - 1
              const isEmptyAssistant = m.role === 'assistant' && !m.content
              return (
                <div key={m.id} className={`msg ${m.role === 'user' ? 'user' : 'bot'}`}>
                  {m.role === 'assistant' && (
                    <div className="bot-ava" aria-hidden="true">
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                        <path d="M12 2l2.2 6.6L21 11l-6.8 2.4L12 20l-2.2-6.6L3 11l6.8-2.4z" />
                      </svg>
                    </div>
                  )}
                  <div className="bubble">
                    {m.role === 'assistant' && <div className="meta">AI-ассистент · {formatTime(m.ts)}</div>}
                    {isStreaming && searchingMsgId === m.id ? (
                      <div className="typing searching-row" aria-live="polite">
                        <i /><i /><i />
                        <span>Ищу в интернете…</span>
                      </div>
                    ) : isEmptyAssistant && isStreaming && isLast ? (
                      <div className="typing" aria-label="Ассистент печатает">
                        <i /><i /><i />
                      </div>
                    ) : m.role === 'assistant' ? (
                      <>
                        <div className="md">
                          <ReactMarkdown components={mdComponents}>{m.content}</ReactMarkdown>
                        </div>
                        {m._sources && m._sources.length > 0 && (
                          <div className="src-row" aria-label="Источники">
                            {m._sources.map((s) => (
                              <a
                                key={s.url}
                                className="src"
                                href={s.url}
                                target="_blank"
                                rel="noopener noreferrer"
                                title={s.title || sourceHost(s.url)}
                              >
                                <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                                  <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
                                  <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
                                </svg>
                                <span>{sourceHost(s.url)}</span>
                              </a>
                            ))}
                          </div>
                        )}
                      </>
                    ) : (
                      <div className="user-text">{m.content}</div>
                    )}
                    {m.role === 'assistant' && m.content && (
                      <button className="copy" onClick={() => void copyToClipboard(m.content)} aria-label="Копировать ответ">
                        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                          <rect x="9" y="9" width="11" height="11" rx="2" />
                          <path d="M5 15V5a2 2 0 0 1 2-2h10" />
                        </svg>
                        Копировать
                      </button>
                    )}
                  </div>
                </div>
              )
            })}

            {lastFailedUserText && !isStreaming && (
              <div className="retry-row">
                <button className="retry-btn" onClick={onRetry}>Повторить ответ</button>
              </div>
            )}
          </div>
        </div>

        <div className="composer-zone">
          <div className="composer">
            <button className="mic" onClick={() => setVoiceOpen(true)} aria-label="Открыть голосовой режим" title="Голосовой режим">
              <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <rect x="9" y="3" width="6" height="11" rx="3" />
                <path d="M5 11a7 7 0 0 0 14 0M12 18v3" />
              </svg>
            </button>
            <textarea
              ref={textareaRef}
              rows={1}
              placeholder="Задайте вопрос об избирательном процессе"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={onComposerKeyDown}
              disabled={isStreaming}
              aria-label="Сообщение"
            />
            {isStreaming ? (
              <button className="send stop" onClick={onStop} aria-label="Остановить генерацию" title="Стоп">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                  <rect x="6" y="6" width="12" height="12" rx="2" />
                </svg>
              </button>
            ) : (
              <button className="send" onClick={() => void sendText(input)} aria-label="Отправить" title="Отправить" disabled={!input.trim()}>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
                  <path d="M5 12h13M13 6l6 6-6 6" />
                </svg>
              </button>
            )}
          </div>
          <p className="disclaimer">
            Ответы формируются ИИ и могут содержать неточности. Официальная информация — cikrf.ru
          </p>
        </div>
      </div>

      {voiceOpen && (
        <VoiceOverlay
          onClose={() => setVoiceOpen(false)}
          initialMessages={activeDialog?.messages.map((m) => ({ role: m.role, content: m.content })) || []}
          onTurnComplete={(userText, assistantText, sources) => {
            if (!activeDialog) return
            const dialogId = activeDialog.id
            updateDialog(dialogId, (d) => {
              const isFirst = d.messages.length === 0
              const userMsg = makeMessage('user', userText)
              const assistantMsg = makeMessage('assistant', assistantText)
              assistantMsg._sources = sources
              return {
                ...d,
                title: isFirst ? dialogTitleFromText(userText) : d.title,
                updatedAt: Date.now(),
                messages: [...d.messages, userMsg, assistantMsg],
              }
            })
          }}
        />
      )}

      {toast && <div className="toast show" role="status" aria-live="polite">{toast}</div>}
    </section>
  )
}
