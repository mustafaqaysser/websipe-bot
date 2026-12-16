"""Websipe Multi-Provider Free AI Load Balancer (Zero-Limit Pool).

Splits workload cleanly across free tiers so no single key ever exhausts:
  1. Groq Free (14,400 req/day, ~0.3s latency): Telegram chat, ideas, outreach pitches.
  2. Google Gemini Free: backup for text, primary reserved for Video Factory Vision & TTS.
  3. OpenRouter Free: secondary fallback.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _post_json(url: str, payload: dict, headers: dict, timeout: int = 30) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ai_chat(
    messages: list[dict],
    *,
    system: str = "",
    json_mode: bool = False,
    temperature: float = 0.7,
    timeout: int = 30,
) -> str:
    """Call the fastest available free AI provider with automatic fallback.
    `messages`: list of {"role": "user"|"assistant", "content": "..."}.
    """
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    or_key = os.environ.get("OPENROUTER_API_KEY", "").strip()

    full_msgs = ([{"role": "system", "content": system}] if system else []) + messages
    last_err: Exception | None = None

    # 1. Groq Free (14,400 req/day, ultra-fast 2026 models!)
    if groq_key:
        for model_id in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b"):
            payload: dict = {"model": model_id, "messages": full_msgs, "temperature": temperature}
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                res = _post_json(GROQ_URL, payload, {"Authorization": f"Bearer {groq_key}"}, timeout=timeout)
                txt = str(res["choices"][0]["message"]["content"]).strip()
                if txt:
                    return txt
            except Exception as e:
                last_err = e
                if "429" in str(e):
                    time.sleep(2)
                continue

    # 2. Google Gemini Free fallback
    if gemini_key:
        contents = []
        if system:
            contents.append({"role": "user", "parts": [{"text": f"[SYSTEM INSTRUCTIONS]\n{system}"}]})
            contents.append({"role": "model", "parts": [{"text": "Understood."}]})
        for m in messages:
            role = "model" if m.get("role") == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": str(m.get("content", ""))}]})
        gen_cfg: dict = {"temperature": temperature}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        body = {"contents": contents, "generationConfig": gen_cfg}
        for model_id in ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-flash-latest"):
            try:
                res = _post_json(
                    f"{GEMINI_BASE}/models/{model_id}:generateContent?key={gemini_key}",
                    body, {}, timeout=timeout,
                )
                txt = str(res["candidates"][0]["content"]["parts"][0]["text"]).strip()
                if txt:
                    return txt
            except Exception as e:
                last_err = e
                continue

    # 3. OpenRouter Free fallback
    if or_key:
        for model_id in ("openrouter/free", "nvidia/nemotron-3-ultra-550b-a55b:free"):
            payload = {"model": model_id, "messages": full_msgs, "temperature": temperature}
            try:
                res = _post_json(OPENROUTER_URL, payload, {"Authorization": f"Bearer {or_key}"}, timeout=timeout)
                txt = str(res["choices"][0]["message"]["content"]).strip()
                if txt:
                    return txt
            except Exception as e:
                last_err = e
                continue

    raise RuntimeError(f"All free AI providers failed: {last_err}")
