"""Synthèse facultative par une IA externe (désactivée par défaut sans clé API)."""
from __future__ import annotations

import json
import os
import urllib.request

DEFAULT_AI_BASE_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_AI_MODEL = "gpt-4o-mini"
FACTS_MAX_CHARS = 4000
MAX_AI_RESPONSE_CHARS = 2000

SYSTEM_PROMPT = (
    "Tu es l'assistant de gestion de Reglano. Tu expliques en français, de manière claire, "
    "brève et fidèle, les chiffres et faits fournis par l'application. Tu ne dois jamais "
    "inventer de montant, de nom, de date ou d'information absente des faits. Si une donnée "
    "n'est pas fournie, indique simplement qu'elle n'est pas disponible. Tu ne remplaces pas "
    "un conseil comptable, fiscal ou juridique et tu ne prétends pas avoir consulté d'autres "
    "données que celles fournies dans le message."
)


def summarize_with_llm(question, computed_summary, facts_json, timeout=8):
    """Retourne une synthèse courte si AI_API_KEY est configurée, sinon None sans réseau."""
    api_key = str(os.environ.get("AI_API_KEY") or "").strip()
    if not api_key:
        return None
    base_url = str(os.environ.get("AI_BASE_URL") or "").strip() or DEFAULT_AI_BASE_URL
    model = str(os.environ.get("AI_MODEL") or "").strip() or DEFAULT_AI_MODEL
    facts_text = str(facts_json or "")[:FACTS_MAX_CHARS]
    user_content = (
        f"Question : {str(question or '').strip()}\n\n"
        f"Résumé calculé (chiffres locaux) :\n{str(computed_summary or '').strip()}\n\n"
        f"Faits JSON (tronqués à {FACTS_MAX_CHARS} caractères) :\n{facts_text}"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.1,
        "max_tokens": 300,
    }
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            base_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
        content = parsed["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            return None
        text = content.strip()
        if not text or len(text) >= MAX_AI_RESPONSE_CHARS:
            return None
        return text
    except Exception:
        return None
