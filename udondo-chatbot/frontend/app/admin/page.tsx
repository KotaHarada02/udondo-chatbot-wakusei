import type { Metadata } from "next"

import { AdminApp } from "@/components/admin/admin-app"
import "@/components/admin/admin.css"

export const metadata: Metadata = {
  title: "答えの管理 | 惑星のウドンド",
  description: "店の人が、届いた質問に答えを書き足す画面です。",
  robots: { index: false, follow: false },
}

export default function AdminPage() {
  return <AdminApp />
}
