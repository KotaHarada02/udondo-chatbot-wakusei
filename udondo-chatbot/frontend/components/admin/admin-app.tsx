"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import type { FormEvent } from "react"

import {
  AdminError, getInbox, getItems, login, logout, preview, saveItem, setActive, setStatus,
  type Draft, type Group, type InboxStatus, type Item, type Preview,
} from "./api"

type Tab = "inbox" | "items"
type Editing = { draft: Draft; group?: Group; item?: Item }
type Toast = { text: string; undo?: () => void }

const FILTERS: [InboxStatus, string][] = [["open", "未対応"], ["answered", "答えた"], ["dismissed", "見送った"]]
const REASON = { out_of_knowledge: "答えられなかった", not_resolved: "「まだ困っている」が押された" }
const KIND = { added: "足した答え", edited: "直した答え", base: "" }

const day = (iso: string) => new Date(iso).toLocaleDateString("ja-JP", { month: "numeric", day: "numeric", timeZone: "Asia/Tokyo" })

export function AdminApp() {
  const [phase, setPhase] = useState<"loading" | "login" | "ready">("loading")
  const [tab, setTab] = useState<Tab>("inbox")
  const [filter, setFilter] = useState<InboxStatus>("open")
  const [groups, setGroups] = useState<Group[] | null>(null)
  const [openGroups, setOpenGroups] = useState<Group[]>([])
  const [items, setItems] = useState<Item[]>([])
  const [editing, setEditing] = useState<Editing | null>(null)
  const [toast, setToast] = useState<Toast | null>(null)
  const [error, setError] = useState<string | null>(null)
  const latest = useRef(0)

  // ログインが切れていたら合言葉の画面に戻す。ほかの失敗は文で伝える
  const onError = useCallback((e: unknown) => {
    if (e instanceof AdminError && e.status === 401) setPhase("login")
    else setError(e instanceof Error ? e.message : "うまくいきませんでした")
  }, [])

  const load = useCallback(async (status: InboxStatus) => {
    const turn = ++latest.current
    try {
      const [shown, open, all] = await Promise.all([getInbox(status), status === "open" ? null : getInbox("open"), getItems()])
      if (turn !== latest.current) return
      setGroups(shown)
      setOpenGroups(open ?? shown)
      setItems(all)
      setError(null)
      setPhase("ready")
    } catch (e) {
      if (turn !== latest.current) return
      onError(e)
      setPhase((p) => (p === "loading" ? "ready" : p))
    }
  }, [onError])

  useEffect(() => {
    void load("open")
  }, [load])

  useEffect(() => {
    if (!toast) return
    const t = setTimeout(() => setToast(null), 7000)
    return () => clearTimeout(t)
  }, [toast])

  function show(status: InboxStatus) {
    setFilter(status)
    setGroups(null)
    void load(status)
  }

  function open(e: Editing) {
    setEditing(e)
    window.scrollTo(0, 0)
  }

  async function move(g: Group, status: "open" | "dismissed") {
    setGroups((gs) => gs?.filter((x) => x.key !== g.key) ?? null)
    try {
      await setStatus(g.key, status)
      setToast(status === "dismissed"
        ? { text: `「${g.question}」を見送りました`, undo: () => void move(g, "open") }
        : { text: `「${g.question}」を未対応に戻しました` })
    } catch (e) {
      onError(e)
    }
    void load(filter)
  }

  async function toggle(item: Item, active: boolean, text: string) {
    try {
      await setActive(item.id, active)
      setEditing(null)
      setToast({ text })
      void load(filter)
    } catch (e) {
      onError(e)
    }
  }

  const byId = new Map(items.map((i) => [i.id, i]))
  const edit = (item: Item, group?: Group) =>
    open({
      item, group,
      draft: {
        id: item.kind === "added" ? item.id : crypto.randomUUID(),
        question: item.question,
        answer: item.answer,
        replaces: item.kind === "added" ? undefined : item.id,
      },
    })

  if (phase === "loading") return <Shell><p className="ad-empty">読み込んでいます</p></Shell>
  if (phase === "login") return <Shell><Login onDone={() => { setPhase("loading"); void load(filter) }} /></Shell>

  if (editing) {
    return (
      <Shell>
        <Editor
          key={editing.draft.id}
          {...editing}
          others={openGroups.filter((g) => g.key !== editing.group?.key)}
          onClose={() => setEditing(null)}
          onUnauthorized={() => setPhase("login")}
          onSaved={() => {
            setEditing(null)
            setToast({ text: "保存しました。1分ほどで客への答えに反映されます" })
            void load(filter)
          }}
          onToggle={toggle}
        />
      </Shell>
    )
  }

  return (
    <Shell onLogout={() => { void logout().catch(() => {}); setPhase("login") }}>
      <nav className="ad-tabs" aria-label="表示の切り替え">
        <button type="button" aria-current={tab === "inbox"} onClick={() => setTab("inbox")}>届いた質問<b>{openGroups.length}</b></button>
        <button type="button" aria-current={tab === "items"} onClick={() => setTab("items")}>ウドンドの知識<b>{items.filter((i) => i.active).length}</b></button>
      </nav>
      {error && (
        <div className="ad-error" role="alert">
          <p>{error}</p>
          <button type="button" className="ad-btn" onClick={() => void load(filter)}>読み直す</button>
        </div>
      )}
      {tab === "inbox" ? (
        <>
          <div className="ad-filters">
            {FILTERS.map(([id, name]) => (
              <button key={id} type="button" aria-pressed={filter === id} onClick={() => show(id)}>{name}</button>
            ))}
          </div>
          {groups === null && !error && <p className="ad-empty">読み込んでいます</p>}
          {groups?.length === 0 && (
            <p className="ad-empty">{filter === "open" ? "未対応の質問はありません。ウドンドが答えられなかった質問が、ここに届きます。" : "まだありません。"}</p>
          )}
          <ul className="ad-list">
            {groups?.map((g) => {
              // もとの答えを直すのは、答えたのに役に立たなかったとき。答えられなかった質問には、新しい答えが要る
              const sources = filter === "open" && g.reasons.includes("not_resolved") ? g.sources.map((id) => byId.get(id)).filter((i): i is Item => !!i).slice(0, 2) : []
              return (
              <li key={g.key} className="ad-card">
                <p className="ad-question">{g.question}</p>
                <p className="ad-meta">{g.count > 1 && <b>{g.count}回　</b>}{day(g.last_at)}　{g.reasons.map((r) => REASON[r]).join("、")}</p>
                {g.reply && <details><summary>ウドンドの返事を見る</summary><p>{g.reply}</p></details>}
                <div className="ad-actions">
                  {sources.map((i) => (
                    <button key={i.id} type="button" className="ad-btn ad-main ad-wide" onClick={() => edit(i, g)}>もとの答えを直す：{i.question}</button>
                  ))}
                  {filter === "open" ? (
                    <>
                      <button type="button" className={`ad-btn${sources.length ? "" : " ad-main"}`} onClick={() => open({ group: g, draft: { id: crypto.randomUUID(), question: g.question, answer: "" } })}>{sources.length ? "別の答えを足す" : "答えを書く"}</button>
                      <button type="button" className="ad-btn" onClick={() => void move(g, "dismissed")}>見送る</button>
                    </>
                  ) : (
                    <button type="button" className="ad-btn" onClick={() => void move(g, "open")}>未対応に戻す</button>
                  )}
                </div>
              </li>
              )
            })}
          </ul>
        </>
      ) : (
        <Items items={items} onEdit={(i) => edit(i)} onAdd={() => open({ draft: { id: crypto.randomUUID(), question: "", answer: "" } })} />
      )}
      {toast && (
        <div className="ad-toast" role="status">
          <span>{toast.text}</span>
          {toast.undo && <button type="button" onClick={() => { toast.undo?.(); setToast(null) }}>取り消す</button>}
        </div>
      )}
    </Shell>
  )
}

function Shell({ children, onLogout }: { children: React.ReactNode; onLogout?: () => void }) {
  return (
    <div className="ad-root">
      <header className="ad-header">
        <h1>答えの管理</h1>
        <a href="/" target="_blank" rel="noopener noreferrer">チャットを開く</a>
        {onLogout && <button type="button" onClick={onLogout}>ログアウト</button>}
      </header>
      <main className="ad-page">{children}</main>
    </div>
  )
}

function Login({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    setError(null)
    try {
      await login(password)
      onDone()
    } catch (err) {
      setError(err instanceof Error ? err.message : "うまくいきませんでした")
      setBusy(false)
    }
  }

  return (
    <form className="ad-form ad-login" onSubmit={submit}>
      <p>店の人のための画面です。合言葉を入れてください。この端末では30日間、入れ直さずに使えます。</p>
      {/* パスワードの保存機能が、どの画面の合言葉か見分けられるようにする */}
      <input type="text" name="username" autoComplete="username" value="udondo-admin" readOnly hidden />
      <label htmlFor="ad-password">合言葉</label>
      <input id="ad-password" type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} required autoFocus />
      {error && <p className="ad-error" role="alert">{error}</p>}
      <button type="submit" className="ad-btn ad-main" disabled={busy || !password}>{busy ? "確かめています" : "開く"}</button>
    </form>
  )
}

function Items({ items, onEdit, onAdd }: { items: Item[]; onEdit: (i: Item) => void; onAdd: () => void }) {
  const [query, setQuery] = useState("")
  const words = query.normalize("NFKC").toLowerCase().split(/\s+/).filter(Boolean)
  const shown = items.filter((i) => {
    const text = `${i.question} ${i.answer}`.normalize("NFKC").toLowerCase()
    return words.every((w) => text.includes(w))
  })
  return (
    <>
      <div className="ad-search">
        <input type="search" aria-label="知識を探す" placeholder="言葉で探す" value={query} onChange={(e) => setQuery(e.target.value)} />
        <button type="button" className="ad-btn ad-main" onClick={onAdd}>新しく足す</button>
      </div>
      {shown.length === 0 && <p className="ad-empty">見つかりません。</p>}
      <ul className="ad-list">
        {shown.map((i) => (
          <li key={i.id}>
            <button type="button" className={`ad-card ad-item${i.active ? "" : " ad-off"}`} onClick={() => onEdit(i)}>
              <span className="ad-question">{i.question}</span>
              <span className="ad-answer">{i.answer}</span>
              {(KIND[i.kind] || !i.active) && <span className="ad-tag">{i.active ? KIND[i.kind] : "使っていない"}</span>}
            </button>
          </li>
        ))}
      </ul>
    </>
  )
}

function Editor({ draft: initial, group, item, others, onClose, onSaved, onToggle, onUnauthorized }: Editing & {
  others: Group[]
  onClose: () => void
  onSaved: () => void
  onToggle: (item: Item, active: boolean, text: string) => void
  onUnauthorized: () => void
}) {
  const [question, setQuestion] = useState(initial.question)
  const [answer, setAnswer] = useState(initial.answer)
  const [also, setAlso] = useState<string[]>([])
  const [busy, setBusy] = useState<"save" | "try" | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [tried, setTried] = useState<{ ask: string; result: Preview } | null>(null)

  const triedRef = useRef<HTMLElement>(null)

  useEffect(() => {
    triedRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" })
  }, [tried])

  const draft: Draft = { ...initial, question: question.trim(), answer: answer.trim() }
  const dirty = question !== initial.question || answer !== initial.answer
  const ready = !!draft.question && !!draft.answer
  // 文を変えずに保存すると、答えられないままの質問が「答えた」に移ってしまう
  const unchanged = !!item && !dirty
  const ask = group?.question ?? draft.question

  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => e.preventDefault()
    window.addEventListener("beforeunload", warn)
    return () => window.removeEventListener("beforeunload", warn)
  }, [dirty])

  async function run(kind: "save" | "try", work: () => Promise<void>) {
    setBusy(kind)
    setError(null)
    try {
      await work()
    } catch (e) {
      if (e instanceof AdminError && e.status === 401) onUnauthorized()
      else setError(e instanceof Error ? e.message : "うまくいきませんでした")
      setBusy(null)
    }
  }

  const tryIt = () => run("try", async () => {
    setTried({ ask, result: await preview(ask, draft) })
    setBusy(null)
  })
  const save = (e: FormEvent) => {
    e.preventDefault()
    void run("save", async () => {
      await saveItem(draft, [...(group ? [group.key] : []), ...also])
      onSaved()
    })
  }

  return (
    <form className="ad-form" onSubmit={save}>
      <button type="button" className="ad-back" onClick={() => { if (!dirty || window.confirm("書きかけの答えを捨てて戻りますか？")) onClose() }}>← 戻る</button>

      <label htmlFor="ad-q">質問</label>
      <textarea id="ad-q" rows={2} maxLength={200} value={question} onChange={(e) => setQuestion(e.target.value)} required />

      <label htmlFor="ad-a">答え</label>
      <p className="ad-hint" id="ad-a-hint">ふつうの説明文で書いてください。ウドンドが自分の口調に直し、外国語の質問にはその言語で答えます。「漫画」や「LINE」と書くと、それを開くボタンが返事に付きます。</p>
      <textarea id="ad-a" rows={6} maxLength={600} aria-describedby="ad-a-hint" value={answer} onChange={(e) => setAnswer(e.target.value)} required autoFocus={!item} />

      {others.length > 0 && !(item && !group) && (
        <details className="ad-also">
          <summary>この答えで片付く質問がほかにもあれば選ぶ{also.length > 0 && `（${also.length}件）`}</summary>
          {others.map((g) => (
            <label key={g.key}>
              <input type="checkbox" checked={also.includes(g.key)} onChange={(e) => setAlso((ks) => (e.target.checked ? [...ks, g.key] : ks.filter((k) => k !== g.key)))} />
              {g.question}
            </label>
          ))}
        </details>
      )}

      {tried && (
        <section className="ad-tried" aria-live="polite" ref={triedRef}>
          <p className="ad-meta">「{tried.ask}」と聞かれたら</p>
          <div className="ad-says">
            <img src="/images/udondo-face.png" alt="ウドンド" width={48} height={48} />
            <p>{tried.result.text}</p>
          </div>
          {tried.result.out_of_knowledge && <p className="ad-hint">まだ「分からない」と答えています。質問の言葉を客の聞き方に近づけるか、答えを具体的に書いてください。</p>}
        </section>
      )}
      {error && <p className="ad-error" role="alert">{error}</p>}
      {unchanged && <p className="ad-hint">文を変えると保存できます。{group && "いまの答えのままでよければ、戻って「見送る」を押してください。"}</p>}

      <div className="ad-submit">
        <button type="button" className="ad-btn" disabled={!ready || busy !== null} onClick={() => void tryIt()}>{busy === "try" ? "考えています" : "返事を試す"}</button>
        <button type="submit" className="ad-btn ad-main" disabled={!ready || unchanged || busy !== null}>{busy === "save" ? "保存しています" : "保存して反映"}</button>
      </div>

      {item?.kind === "added" && (item.active
        ? <button type="button" className="ad-link" onClick={() => onToggle(item, false, "この答えを使うのをやめました")}>この答えを使うのをやめる</button>
        : <button type="button" className="ad-link" onClick={() => onToggle(item, true, "この答えをまた使います")}>この答えをまた使う</button>)}
      {item?.kind === "edited" && <button type="button" className="ad-link" onClick={() => onToggle(item, false, "元の文に戻しました")}>直す前の文に戻す</button>}
    </form>
  )
}
