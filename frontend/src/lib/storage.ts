import type { ChatMessage, Dialog } from '../types'

const PREFIX = 'cik_demo_v1'

function key(user: string, suffix: string) {
  return `${PREFIX}:${user}:${suffix}`
}

function safeParse<T>(raw: string | null, fallback: T): T {
  if (!raw) return fallback
  try {
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}

export function loadDialogs(user: string): Dialog[] {
  const dialogs = safeParse<Dialog[]>(localStorage.getItem(key(user, 'dialogs')), [])
  if (!Array.isArray(dialogs)) return []
  return dialogs
    .filter((d) => d && typeof d.id === 'string')
    .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
}

export function saveDialogs(user: string, dialogs: Dialog[]) {
  localStorage.setItem(key(user, 'dialogs'), JSON.stringify(dialogs))
}

export function loadActiveDialogId(user: string): string | null {
  return localStorage.getItem(key(user, 'activeDialogId'))
}

export function saveActiveDialogId(user: string, id: string | null) {
  const k = key(user, 'activeDialogId')
  if (id) localStorage.setItem(k, id)
  else localStorage.removeItem(k)
}

export function newDialog(): Dialog {
  const now = Date.now()
  return {
    id: `dlg_${now}_${Math.random().toString(36).slice(2, 8)}`,
    title: 'Новый диалог',
    createdAt: now,
    updatedAt: now,
    messages: [],
  }
}

export function makeMessage(role: 'user' | 'assistant', content: string): ChatMessage {
  return {
    id: `msg_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`,
    role,
    content,
    ts: Date.now(),
  }
}

export function dialogTitleFromText(text: string): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (!clean) return 'Новый диалог'
  return clean.length > 48 ? clean.slice(0, 48).trimEnd() + '…' : clean
}
