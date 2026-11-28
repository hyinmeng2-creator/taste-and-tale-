"""LLM drafting with a cheap, pluggable provider.

Design notes (also for the report):
- Corpus first. The LLM is only called when a dish is not in the project corpus.
- Retrieval is used as grounding: three similar corpus entries are quoted in the prompt so
  the model writes in the same register and does not invent history.
- Responses are cached per (provider, model, dish) so repeated clicks cost nothing.
- The prompt forbids invented facts and asks for an empty string when unsure.
- Every draft is marked source="llm" and must be signed off by the owner.
"""
import json
import os
import sqlite3
import time
import urllib.request
from typing import List, Optional

import db

# Cheapest first. Prices change; check the provider's page before quoting them in a report.
PROVIDERS = {
    "deepseek": {
        "base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "note": "Very cheap chat model, good Chinese, OpenAI-compatible.",
    },
    "siliconflow": {
        "base": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "note": "Small open model, low cost per call, fine for short menu copy.",
    },
    "doubao": {
        "base": "https://ark.cn-beijing.volces.com/api/v3",
        "model": os.environ.get("TASTE_LLM_MODEL", "doubao-seed-1-6-flash"),
        "note": "Ark / Doubao; use the flash or lite endpoint id for the lowest price.",
    },
    "openai": {
        "base": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "note": "Most expensive of the four; keep as a fallback only.",
    },
}


def config():
    provider = os.environ.get("TASTE_LLM_PROVIDER", "deepseek").strip().lower()
    preset = PROVIDERS.get(provider, PROVIDERS["deepseek"])
    return {
        "provider": provider,
        "key": os.environ.get("TASTE_LLM_KEY", "").strip(),
        "base": (os.environ.get("TASTE_LLM_BASE") or preset["base"]).rstrip("/"),
        "model": os.environ.get("TASTE_LLM_MODEL") or preset["model"],
    }


def available() -> bool:
    return bool(config()["key"])


def _cache_get(cfg, name):
    con = db.connect()
    row = con.execute(
        "SELECT response FROM llm_cache WHERE key = ?", (f"{cfg['provider']}|{cfg['model']}|{name}",)
    ).fetchone()
    con.close()
    return json.loads(row["response"]) if row else None


def _cache_put(cfg, name, payload, tokens):
    con = db.connect()
    con.execute(
        "INSERT OR REPLACE INTO llm_cache (key, response, model, tokens, created_at) VALUES (?,?,?,?,?)",
        (f"{cfg['provider']}|{cfg['model']}|{name}", json.dumps(payload, ensure_ascii=False),
         cfg["model"], tokens, time.strftime("%Y-%m-%dT%H:%M:%S")),
    )
    con.commit()
    con.close()


SYSTEM = (
    "You write short English menu notes for small Chinese restaurants in Hong Kong. "
    "Your reader has never seen the dish and does not read Chinese. "
    "Be plain and concrete. Never invent history, dates, brands or health claims. "
    "If you are not sure where a name comes from, return an empty string for origin."
)

SCHEMA_HINT = (
    'Return JSON only, no prose, with exactly these keys: '
    '"name_en" (natural English name, not a literal gloss), '
    '"what" (one sentence, at most 18 words, ingredients and cooking method), '
    '"eat" (one sentence, at most 18 words, how a guest eats it), '
    '"origin" (one sentence, at most 22 words, why it has this name; "" if unknown), '
    '"allergens" (comma-separated common allergens, or "").'
)


def build_prompt(name_zh: str, refs: List[dict]) -> str:
    lines = [f"Dish to describe: {name_zh}"]
    if refs:
        lines.append("Reference entries from the same menu, for register and level of detail only:")
        for r in refs:
            lines.append(f"- {r['name_zh']} / {r['name_en']}: {r['what']} | eaten: {r['eat']} | name: {r['origin'] or 'n/a'}")
        lines.append("Do not copy these entries and do not reuse their facts.")
    lines.append(SCHEMA_HINT)
    return "\n".join(lines)


def _clean(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        text = text.rsplit("```", 1)[0]
    return text.strip()


def _validate(data: dict) -> Optional[dict]:
    if not isinstance(data, dict):
        return None
    fields = {}
    limits = {"name_en": 6, "what": 26, "eat": 26, "origin": 32, "allergens": 10}
    for k, limit in limits.items():
        v = str(data.get(k, "") or "").strip()
        if len(v.split()) > limit:
            v = " ".join(v.split()[:limit])
        fields[k] = v
    if not fields["name_en"] or not fields["what"]:
        return None
    return fields


def draft(name_zh: str, refs: List[dict]) -> Optional[dict]:
    cfg = config()
    if not cfg["key"]:
        return None
    cached = _cache_get(cfg, name_zh)
    if cached:
        return dict(cached, cached=True, model=cfg["model"], provider=cfg["provider"])

    body = json.dumps({
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": build_prompt(name_zh, refs)},
        ],
        "temperature": 0.2,
        "max_tokens": 260,
        "response_format": {"type": "json_object"},
    }).encode()
    req = urllib.request.Request(
        cfg["base"] + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['key']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.loads(resp.read().decode())
        content = _clean(payload["choices"][0]["message"]["content"])
        data = json.loads(content)
        fields = _validate(data)
        if not fields:
            return None
        tokens = int(payload.get("usage", {}).get("total_tokens", 0))
        _cache_put(cfg, name_zh, fields, tokens)
        return dict(fields, cached=False, model=cfg["model"], provider=cfg["provider"], tokens=tokens)
    except Exception as exc:  # network, quota, bad JSON
        print("[llm] draft failed:", repr(exc)[:200])
        return None
