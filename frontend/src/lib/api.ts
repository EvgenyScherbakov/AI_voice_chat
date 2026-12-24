import type { SourceItem, User } from '../types'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function parseJsonSafe(res: Response): Promise<any> {
  try {
    return await res.json()
  } catch {
    return null
  }
}

export async function login(username: string, password: string): Promise<User> {
  const res = await fetch('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  const data = await parseJsonSafe(res)
  if (!res.ok) {
    throw new ApiError(res.status, data?.detail || 'Ошибка входа')
  }
  return data.user as User
}

export async function logout(): Promise<void> {
  await fetch('/api/auth/logout', { method: 'POST' })
}

export async function me(): Promise<User | null> {
  const res = await fetch('/api/auth/me')
  if (res.status === 401) return null
  const data = await parseJsonSafe(res)
  if (!res.ok) return null
  return data as User
}

export interface ChatPayloadMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface ChatStreamHandlers {
  onDelta: (text: string) => void
  onDone: () => void
  onError: (message: string) => void
  onStatus?: (state: 'searching' | 'answering') => void
  onSources?: (items: SourceItem[]) => void
}

/**
 * Stream chat via POST SSE. Returns an AbortController-like abort function.
 */
export async function streamChat(
  messages: ChatPayloadMessage[],
  handlers: ChatStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Accept': 'text/event-stream' },
    body: JSON.stringify({ messages }),
    signal,
  })

  if (!res.ok) {
    const data = await parseJsonSafe(res)
    const msg = data?.detail || (res.status === 401 ? 'Требуется авторизация' : 'Не удалось получить ответ')
    throw new ApiError(res.status, msg)
  }

  if (!res.body) {
    throw new ApiError(500, 'Пустой ответ сервера')
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let eventName = 'message'
  let dataLines: string[] = []

  const dispatch = () => {
    if (dataLines.length === 0) return
    const dataStr = dataLines.join('\n')
    dataLines = []
    let payload: any = null
    try {
      payload = JSON.parse(dataStr)
    } catch {
      payload = { raw: dataStr }
    }
    if (eventName === 'delta') {
      if (payload?.text) handlers.onDelta(payload.text)
    } else if (eventName === 'status') {
      const state = payload?.state
      if ((state === 'searching' || state === 'answering') && handlers.onStatus) {
        handlers.onStatus(state)
      }
    } else if (eventName === 'sources') {
      const items = Array.isArray(payload?.items) ? payload.items : []
      const clean = items
        .filter((s: any) => s && typeof s.url === 'string' && s.url)
        .map((s: any) => ({ url: s.url as string, title: typeof s.title === 'string' ? s.title : '' }))
      if (handlers.onSources) handlers.onSources(clean)
    } else if (eventName === 'done') {
      handlers.onDone()
    } else if (eventName === 'error') {
      handlers.onError(payload?.message || 'Ошибка при получении ответа')
    }
    eventName = 'message'
  }

  while (true) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    // Normalize line endings
    const lines = buffer.split(/\r?\n/)
    buffer = lines.pop() ?? ''
    for (const line of lines) {
      if (line === '') {
        dispatch()
        continue
      }
      if (line.startsWith('event:')) {
        eventName = line.slice(6).trim()
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trimStart())
      } else if (line.startsWith(':')) {
        // comment/heartbeat, ignore
      }
    }
  }
  // flush tail
  if (buffer.length > 0) {
    const line = buffer
    if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart())
  }
  if (dataLines.length > 0) dispatch()
}
