"""Shared helpers for the Websipe Autonomous Factory.
Stdlib only. Works identically on macOS and Ubuntu Linux.
Secrets are read from the real environment first, then from a local
`.env` file in the factory root (never printed, never committed).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"

TEXT_MODEL = "gemini-3.5-flash-lite"  # gemini-2.5-flash retired for new users (404)
TTS_MODEL = "gemini-2.5-flash-preview-tts"
VISION_MODEL = "gemini-3.5-flash"  # 3.8-flash: 503 high-demand; retry logic in 04
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _load_env_file() -> None:
    env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_env_file()


def get(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip() or default


def has_key() -> bool:
    return bool(get("GEMINI_API_KEY") or get("GOOGLE_API_KEY"))


def api_key() -> str:
    return get("GEMINI_API_KEY") or get("GOOGLE_API_KEY")


def read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path: Path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def title_hash(title: str) -> str:
    norm = " ".join(title.lower().split())[:120]
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def log(msg: str) -> None:
    print(f"[factory] {msg}", flush=True)


def run(cmd, cwd=None, check: bool = True) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True)
    if check and r.returncode != 0:
        tail = (r.stderr or r.stdout or "")[-1500:]
        raise RuntimeError(f"command failed ({r.returncode}): {cmd[0]}...\n{tail}")
    return r


def compress_mp4(path: Path, max_mb: float = 20.0) -> Path:
    """Re-encode oversize renders (lemo mux can emit ~250MB) to ~10-20MB."""
    if not path.exists() or path.stat().st_size <= max_mb * 1024 * 1024:
        return path
    tmp = path.with_suffix(".tmp.mp4")
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-c:v", "libx264",
         "-preset", "medium", "-crf", "21", "-pix_fmt", "yuv420p",
         "-vf", "scale=1080:1920", "-c:a", "copy", "-movflags", "+faststart",
         str(tmp)], capture_output=True, text=True)
    if r.returncode == 0 and tmp.exists():
        tmp.replace(path)
        log(f"compressed {path.name} -> {path.stat().st_size // 1024}KB")
    return path


def http_json(url: str, payload=None, headers=None, timeout: int = 60,
              method: str | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json", "User-Agent": "websipe-factory/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs,
                                 method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[-800:]
        raise RuntimeError(f"HTTP {e.code} {url.split('?')[0]}: {body}") from e


def http_get_text(url: str, timeout: int = 30, headers=None) -> str:
    hdrs = {"User-Agent": "websipe-factory/1.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def gemini_generate(model: str, parts, *, json_mode: bool = False,
                    temperature: float = 0.7, timeout: int = 120) -> str:
    """One generateContent call. `parts` is a list of Gemini part dicts."""
    key = api_key()
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing")
    gen: dict = {"temperature": temperature}
    if json_mode:
        gen["responseMimeType"] = "application/json"
    body = {"contents": [{"parts": parts}], "generationConfig": gen}
    last_err = None
    for attempt in range(3):
        try:
            resp = http_json(f"{GEMINI_BASE}/models/{model}:generateContent", body,
                             headers={"x-goog-api-key": key}, timeout=timeout)
            break
        except RuntimeError as e:
            last_err = e
            if "503" in str(e) and attempt < 2:  # transient high-demand
                import time as _t
                _t.sleep(20 * (attempt + 1))
                continue
            raise
    else:
        raise last_err  # type: ignore[misc]
    try:
        return resp["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as e:
        raise RuntimeError(f"Gemini response missing text: {str(resp)[:400]}") from e


def b64_inline(data: bytes, mime: str) -> dict:
    return {"inlineData": {"mimeType": mime,
                            "data": base64.b64encode(data).decode("ascii")}}
