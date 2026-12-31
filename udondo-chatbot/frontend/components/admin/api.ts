// 管理画面の API とのやり取り。ログインの印は HttpOnly の Cookie に入り、画面のコードからは見えない

export type InboxStatus = "open" | "answered" | "dismissed"

export type Group = {
  key: string
  question: string
  count: number
  last_at: string
  reasons: ("out_of_knowledge" | "not_resolved")[]
  reply: string
  sources: string[]
}

export type Item = {
  id: string
  question: string
  answer: string
  kind: "added" | "edited" | "base"
  active: boolean
  updated_at: string | null
}

export type Draft = { id: string; question: string; answer: string; replaces?: string }
export type Preview = { text: string; out_of_knowledge: boolean }

export class AdminError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

const TENANT = process.env.NEXT_PUBLIC_TENANT_ID ?? "udondo"

async function call<T>(path: string, body?: unknown): Promise<T> {
  let r: Response
  try {
    r = await fetch(`/api/v1/t/${TENANT}/admin${path}`, {
      method: body === undefined ? "GET" : "POST",
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
    })
  } catch {
    throw new AdminError(0, "通信できませんでした。電波を確かめて、もう一度試してください")
  }
  if (!r.ok) {
    const detail = (await r.json().catch(() => null))?.detail
    throw new AdminError(r.status, detail?.message ?? "うまくいきませんでした。もう一度試してください")
  }
  return (r.status === 204 ? undefined : await r.json()) as T
}

export const login = (password: string) => call<void>("/login", { password })
export const logout = () => call<void>("/logout", {})
export const getInbox = async (status: InboxStatus) => (await call<{ groups: Group[] }>(`/inbox?status=${status}`)).groups
export const setStatus = (key: string, status: "open" | "dismissed") => call<void>(`/inbox/${key}/status`, { status })
export const getItems = async () => (await call<{ items: Item[] }>("/knowledge")).items
export const saveItem = (draft: Draft, inboxKeys: string[]) => call<{ id: string }>("/knowledge", { ...draft, inbox_keys: inboxKeys })
export const setActive = (id: string, active: boolean) => call<void>(`/knowledge/${id}/active`, { active })
export const preview = (ask: string, draft: Draft) => call<Preview>("/preview", { ask, ...draft })
