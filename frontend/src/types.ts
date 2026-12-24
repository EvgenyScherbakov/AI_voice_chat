export type Role = 'user' | 'assistant'

export interface SourceItem {
  url: string
  title: string
}

export interface ChatMessage {
  id: string
  role: Role
  content: string
  ts: number
  _sources?: SourceItem[]
}

export interface Dialog {
  id: string
  title: string
  createdAt: number
  updatedAt: number
  messages: ChatMessage[]
}

export interface User {
  username: string
  display_name: string
}
