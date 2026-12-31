"""緊急時の質問を見分け、確認済みの定型文を返す。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Tenant


@dataclass
class SafetyAnswer:
    template_id: str
    title: str
    text: str
    note: str


class SafetyRouter:
    def __init__(self, tenant: Tenant):
        self.templates = tenant.safety.get("templates", {})
        self._patterns = {tid: re.compile("|".join(f"(?:{p})" for p in t["patterns"]), re.I)
                          for tid, t in self.templates.items()}
        self.note = tenant.safety.get("note", {})
        self.default_language = tenant.config.get("default_language", "ja")

    def detect(self, text: str) -> str | None:
        """言い回しで緊急の種類を探す。見つからなければ None を返し、残りは LLM のメタ行に任せる。"""
        return next((tid for tid, p in self._patterns.items() if p.search(text)), None)

    def answer(self, template_id: str, language: str) -> SafetyAnswer:
        t = self.templates[template_id]

        def pick(d: dict[str, str]) -> str:
            return d.get(language) or d.get(self.default_language) or next(iter(d.values()))

        return SafetyAnswer(template_id, pick(t["title"]), pick(t["text"]), pick(self.note))


_D = r"[0-9０-９]"
_SEP = r"[-\s\u3000ー−－‐]"
INTL_PHONE = re.compile(rf"(?<!\d)(?:\+|＋){_D}{{1,3}}{_SEP}?{_D}{{1,4}}{_SEP}?{_D}{{1,4}}{_SEP}?{_D}{{3,4}}(?!{_D})")
PHONE = re.compile(rf"(?<!{_D})[0０]{_D}{{1,4}}{_SEP}?{_D}{{1,4}}{_SEP}?{_D}{{3,4}}(?!{_D})")
EMAIL = re.compile(r"[\w.+-]+[@＠][\w-]+[.．][\w.．-]+")
CARD = re.compile(rf"(?<!{_D}){_D}(?:{_SEP}?{_D}){{12,18}}(?!{_D})")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def mask_pii(text: str) -> str:
    """電話番号、メールアドレス、カード番号を伏せ字にする。注文番号のような短い数字は残す。"""
    text = EMAIL.sub("[メール]", text)
    text = CARD.sub("[番号]", text)
    text = INTL_PHONE.sub("[電話番号]", text)
    text = PHONE.sub("[電話番号]", text)
    return text


def clean_input(text: str, max_chars: int) -> str:
    return CONTROL.sub("", text).strip()[:max_chars]
