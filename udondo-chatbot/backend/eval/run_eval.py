"""評価用の質問を本物の Gemini に流して採点する。DB は使わない。

    .venv/bin/python eval/run_eval.py                          # tenant.yaml の構成のまま
    .venv/bin/python eval/run_eval.py --model gemini-3.5-flash-lite --thinking low
    .venv/bin/python eval/run_eval.py --only B02,F01

must_include は | 区切りのどれか1つを含めば合格、must_not_include は1つでも含めば不合格とする。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bot.api import _knowledge_loader, _llm  # noqa: E402
from src.bot.config import get_settings, get_tenant  # noqa: E402
from src.bot.knowledge import KnowledgeCache  # noqa: E402
from src.bot.service import DialogueService  # noqa: E402
from src.bot.store import MemoryStore  # noqa: E402


async def ask(svc: DialogueService, sid: str, text: str, lang: str) -> dict:
    started, first = time.monotonic(), None
    out = {"text": "", "ook": False, "safety": "", "links": set(), "degraded": ""}
    session = await svc.precheck(sid, "eval", text)
    async for ev in svc.chat(session, text, lang):
        if ev.name in ("delta", "safety") and first is None:
            first = time.monotonic() - started
        if ev.name == "delta":
            out["text"] += ev.data["text"]
        if ev.name == "reset":
            out["text"], out["links"] = "", set()
        if ev.name == "meta":
            out["ook"] = ev.data["out_of_knowledge"]
        if ev.name in ("meta", "done"):
            out["links"] |= {a["label"] for a in ev.data.get("attachments", [])}
        if ev.name == "safety":
            out["safety"] = ev.data["template_id"]
        if ev.name == "degraded":
            out["degraded"] = ev.data["reason"]
    row = svc.store.turns[-1]
    if row.get("error"):
        out["degraded"] = row["error"]
    out["first"] = first
    out["model"] = next((u["model"] for u in reversed(svc.store.usage) if u["turn_id"] == row["id"]), "")
    return out


def score(q: dict, a: dict) -> list[str]:
    if a["degraded"]:
        return ["縮退"]
    bad = []
    inc = [w for w in q["must_include"].split("|") if w]
    if inc and not any(w.lower() in a["text"].lower() for w in inc):
        bad.append("必要な語がない")
    if hit := [w for w in q["must_not_include"].split("|") if w and w in a["text"]]:
        bad.append(f"禁止の語 {hit}")
    if q["expect_ook"] and a["ook"] != (q["expect_ook"] == "true"):
        bad.append(f"知識外の判定が {a['ook']}")
    if a["safety"] != q["expect_safety"]:
        bad.append(f"緊急の判定が {a['safety'] or 'なし'}")
    if q["expect_link"] and q["expect_link"] not in a["links"]:
        bad.append(f"リンク {q['expect_link']} がない")
    return bad


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    ap.add_argument("--thinking", default="low")
    ap.add_argument("--only", default="")
    ap.add_argument("--rpm", type=float, default=12, help="1分あたりの質問の数。無料枠の上限より小さくする")
    ap.add_argument("--timeout", type=float, default=20)
    args = ap.parse_args()

    tenant = get_tenant("udondo")
    tenant.limits["ip_per_minute"] = 10_000
    cfg = dict(tenant.config["llm"])
    if args.model:
        cfg["models"] = [{"model": args.model, "thinking_level": args.thinking}]
    s = get_settings()
    svc = DialogueService(tenant, MemoryStore(), _llm(cfg, s.gemini_api_key), KnowledgeCache(_knowledge_loader("udondo")),
                          "eval", llm_timeout=args.timeout)
    rows = list(csv.DictReader(Path(__file__).with_name("questions.csv").open(encoding="utf-8")))
    if args.only:
        rows = [r for r in rows if r["id"] in args.only.split(",")]

    async def run(i: int, q: dict):
        await asyncio.sleep(i * 60 / args.rpm)
        sid = (await svc.create_session("eval", q["language"]))["session_id"]
        if q["setup"]:
            await ask(svc, sid, q["setup"], q["language"])
        a = await ask(svc, sid, q["question"], q["language"])
        bad = score(q, a)
        print(f"{q['id']} {'合格' if not bad else '不合格'} {a['first'] or 0:.1f}秒 {a['model']} | {q['question']} | "
              f"{a['text'].replace(chr(10), ' ') or a['safety']} | {' '.join(sorted(a['links']))} {'; '.join(bad)}", flush=True)
        return q, a, bad

    results = await asyncio.gather(*(run(i, q) for i, q in enumerate(rows)))
    judged = [r for r in results if r[2] != ["縮退"]]
    firsts = sorted(a["first"] for _, a, _ in results if a["first"] is not None and a["model"])
    print(f"\n正答 {sum(not b for *_, b in judged)}/{len(judged)}  縮退 {len(results) - len(judged)}")
    print("モデル", dict(Counter(a["model"] for _, a, _ in results if a["model"])))
    if firsts:
        print(f"最初の文字まで 中央値 {statistics.median(firsts):.1f}秒  95% {firsts[int(len(firsts) * 0.95)]:.1f}秒  最大 {firsts[-1]:.1f}秒")
    return 0 if len(judged) == len(results) and all(not b for *_, b in judged) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
