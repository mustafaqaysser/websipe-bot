"""Websipe Multi-Provider Free AI Load Balancer (Zero-Limit Pool).

Splits workload cleanly across free tiers so no single key ever exhausts:
  1. Groq Free (14,400 req/day, ~0.3s latency): Telegram chat, ideas, outreach pitches.
  2. Google Gemini Free: backup for text, primary reserved for Video Factory Vision & TTS.
  3. OpenRouter Free: secondary fallback.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _strip_json_fences(txt: str) -> str:
    s = txt.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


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
                raw_c = res["choices"][0]["message"].get("content")
                txt = raw_c.strip() if isinstance(raw_c, str) else ""
                if txt:
                    return _strip_json_fences(txt) if json_mode else txt
            except Exception as e:
                last_err = e
                if "429" in str(e):
                    time.sleep(2)
                continue

    # 2. Google Gemini Free fallback (key in header, never URL!)
    if gemini_key:
        contents = []
        for m in messages:
            role = "model" if m.get("role") == "assistant" else "user"
            txt_m = str(m.get("content", ""))
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"][0]["text"] += "\n" + txt_m
            else:
                contents.append({"role": role, "parts": [{"text": txt_m}]})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": "Hello"}]}]
        gen_cfg: dict = {"temperature": temperature}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        body: dict = {"contents": contents, "generationConfig": gen_cfg}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        for model_id in ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-flash-latest"):
            try:
                res = _post_json(
                    f"{GEMINI_BASE}/models/{model_id}:generateContent",
                    body, {"x-goog-api-key": gemini_key}, timeout=timeout,
                )
                cands = res.get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                txt = str(parts[0].get("text") or "").strip() if parts else ""
                if txt:
                    return _strip_json_fences(txt) if json_mode else txt
            except Exception as e:
                last_err = e
                continue

    # 3. OpenRouter Free fallback
    if or_key:
        for model_id in ("openrouter/free", "nvidia/nemotron-3-ultra-550b-a55b:free"):
            payload = {"model": model_id, "messages": full_msgs, "temperature": temperature}
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                res = _post_json(OPENROUTER_URL, payload, {"Authorization": f"Bearer {or_key}"}, timeout=timeout)
                raw_c = res["choices"][0]["message"].get("content")
                txt = raw_c.strip() if isinstance(raw_c, str) else ""
                if txt:
                    return _strip_json_fences(txt) if json_mode else txt
            except Exception as e:
                last_err = e
                continue

    raise RuntimeError(f"All free AI providers failed: {last_err}")
