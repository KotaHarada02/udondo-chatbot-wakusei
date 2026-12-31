"""店の知識を読み込み、全件をプロンプトに入れる形に整える。"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

from .config import TENANTS_DIR

VIDEO_HOSTS = ("youtu.be", "youtube.com")


def _safe_url(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    s = url.strip()
    p = urlparse(s)
    return s if p.scheme in ("https", "http") and bool(p.netloc) else None


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


@dataclass
class KnowledgeItem:
    id: str
    question: str
    answer: str
    category: str = ""
    step_no: int | None = None
    video_url: str | None = None
    link_url: str | None = None
    priority: str | None = None
    mention_keywords: list[str] = field(default_factory=list)

    def attachments(self) -> list[dict[str, str]]:
        out = []
        if v := _safe_url(self.video_url):
            out.append({"kind": "video", "url": v, "label": link_label(v)})
        if l := _safe_url(self.link_url):
            out.append({"kind": "link", "url": l, "label": link_label(l)})
        return out


def link_label(url: str) -> str:
    """リンクのボタンの名前。行き先のホスト名とパスから決める。画面側で言語ごとの文言に置き換える。"""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    path = p.path
    if _host_matches(host, "line.me"):
        return "line"
    if host == "maps.app.goo.gl" or (_host_matches(host, "google.com") and path.startswith("/maps")):
        return "map"
    if _host_matches(host, "youtu.be") or _host_matches(host, "youtube.com"):
        return "video"
    if "マンガ" in path:
        return "manga"
    return "link"


def from_supabase_row(row: dict[str, Any]) -> KnowledgeItem:
    """Supabase の knowledge_base の1行を標準の形に変える。"""
    meta = row.get("metadata") or {}
    video = link = None
    url = _safe_url(meta.get("youtube_url"))
    if url:
        host = (urlparse(url).hostname or "").lower()
        # 漫画のページの URL が youtube_url に入った行があるので、動画以外はリンクに回す
        if any(_host_matches(host, h) for h in VIDEO_HOSTS):
            video = url
        else:
            link = url
    link = link or _safe_url(meta.get("line_url")) or _safe_url(meta.get("google_maps_url"))
    return KnowledgeItem(
        id=str(row["id"]),
        question=row.get("title") or "",
        answer=row.get("content") or "",
        category=row.get("category") or "",
        video_url=video,
        link_url=link,
        priority=meta.get("priority"),
    )


def load_bundled(tenant_id: str) -> KnowledgeBase:
    """リポジトリの knowledge.csv を読む。外部の DB が止まっていても、いつも同じ知識で答えられる。"""
    path = TENANTS_DIR / tenant_id / "knowledge.csv"
    with path.open(encoding="utf-8", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["is_active"].lower() == "true"]
    items = [from_supabase_row(r | {"metadata": json.loads(r["metadata"] or "{}")}) for r in rows]
    version = max((r["updated_at"] for r in rows), default="0")
    return KnowledgeBase(items, version=version[:19])


def _mentioned_link(base: KnowledgeBase, answer: str) -> str | None:
    """店が書いた答えに「漫画」や「LINE」とあれば、そのリンクを返す。返事の言い回しに関係なくボタンを付けるため。"""
    text = answer.lower()
    found = [(text.index(w.lower()), k.link_url) for k in base.items for w in k.mention_keywords if w.lower() in text]
    return min(found)[1] if found else None


def merge_answers(base: KnowledgeBase, rows: list[dict[str, Any]]) -> KnowledgeBase:
    """管理画面で書いた答えを、リポジトリの知識に重ねる。replaces がある行は、その ID の知識の文を差し替える。"""
    rows = [r for r in rows if r["is_active"]]
    if not rows:
        return base
    items = {k.id: k for k in base.items}
    for r in rows:
        target = (r.get("metadata") or {}).get("replaces")
        if target in items:
            # 動画やリンクのボタンは元の知識のものを残す
            old = items[target]
            items[target] = replace(old, question=r["title"], answer=r["content"],
                                    link_url=old.link_url or _mentioned_link(base, r["content"]))
        elif not target:
            items[r["id"]] = KnowledgeItem(id=r["id"], question=r["title"], answer=r["content"], category="about",
                                           link_url=_mentioned_link(base, r["content"]))
    # 版が変わると、使い回していた前の答えも使われなくなる
    digest = hashlib.sha256(json.dumps([[r["id"], r["title"], r["content"]] for r in rows]).encode()).hexdigest()[:8]
    return KnowledgeBase(list(items.values()), version=f"{base.version}-{digest}")


def bigrams(text: str) -> Counter[str]:
    """表記の揺れをならし、2文字ずつに区切る。"""
    t = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).lower())
    return Counter(t[i:i + 2] for i in range(len(t) - 1))


@dataclass
class KnowledgeBase:
    items: list[KnowledgeItem]
    version: str
    by_id: dict[str, KnowledgeItem] = field(init=False)
    short_ids: dict[str, str] = field(init=False)

    def __post_init__(self) -> None:
        self.items = sorted(
            self.items,
            key=lambda k: (k.step_no if k.step_no is not None else 99, k.category, k.id),
        )
        # プロンプトでは長い UUID の代わりに K1、K2 の短い ID を使う
        self.short_ids = {f"K{i + 1}": k.id for i, k in enumerate(self.items)}
        self.by_id = {k.id: k for k in self.items}
        self._grams = {k.id: (set(bigrams(k.question)), set(bigrams(k.answer))) for k in self.items}
        df = Counter(g for q, a in self._grams.values() for g in q | a)
        self._idf = {g: math.log((len(self.items) + 1) / (n + 0.5)) for g, n in df.items()}

    def search(self, text: str, threshold: float = 0.3) -> KnowledgeItem | None:
        """LLM が使えないときのために、文字の重なりで一番近い知識を探す。近いものがなければ None を返す。"""
        grams = set(bigrams(text))
        rare = math.log(len(self.items) + 1) + 0.7
        total = sum(self._idf.get(g, rare) for g in grams)
        if not total:
            return None

        def score(k: KnowledgeItem) -> float:
            q, a = self._grams[k.id]
            return sum(self._idf[g] * (1.0 if g in q else 0.5) for g in grams & (q | a)) / total

        best = max(self.items, key=score, default=None)
        return best if best and score(best) >= threshold else None

    def prompt_block(self) -> str:
        lines = [f'<knowledge version="{self.version}">']
        for short, kid in self.short_ids.items():
            k = self.by_id[kid]
            head = f"[{short}] category={k.category}"
            if k.step_no is not None:
                head += f" step={k.step_no}"
            if k.video_url:
                head += " 動画あり"
            lines += [head, f"Q: {k.question}", f"A: {k.answer}"]
        lines.append("</knowledge>")
        return "\n".join(lines)

    def resolve(self, refs: list[str]) -> list[KnowledgeItem]:
        out = []
        for r in refs:
            kid = self.short_ids.get(r)
            if kid and kid in self.by_id:
                out.append(self.by_id[kid])
        return out


class KnowledgeCache:
    """知識を1分だけ手元に持ち、毎回の読み込みを避ける。店が書いた答えは、遅くとも1分で全部のサーバーに届く。"""

    def __init__(self, loader: Callable[[], KnowledgeBase], ttl_seconds: int = 60):
        self._loader = loader
        self._ttl = ttl_seconds
        self._value: KnowledgeBase | None = None
        self._at = 0.0

    def get(self) -> KnowledgeBase:
        # 別のスレッドが途中で clear しても None を返さないよう、手元の変数で受ける
        value = self._value
        if value is None or time.monotonic() - self._at > self._ttl:
            value = self._value = self._loader()
            self._at = time.monotonic()
        return value

    def clear(self) -> None:
        self._value = None
