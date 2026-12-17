"""Telegram control bot for the Websipe Autonomous Factory.

Stdlib only. Runs in two modes:
  python3 telegram_bot.py --once    # GitHub Actions poller: fetch queued
                                    # updates, act, advance offset in
                                    # bot_state.json (committed by workflow)
  python3 telegram_bot.py --serve   # local long-poll loop (optional)

Only the owner chat (TELEGRAM_CHAT_ID) is answered. The bot token comes
from the environment (GitHub secret in CI) and is never printed.
"""
from __future__ import annotations

import argparse
import base64
import re
from datetime import datetime, timedelta, timezone
import io
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_lib import OUT, ROOT, TEXT_MODEL, gemini_generate, get, has_key, \
    http_json, log, read_json, write_json  # noqa: E402

STATE_PATH = ROOT / "bot_state.json"
GRAPH = "https://graph.facebook.com/v27.0"
VOICES = ["Riko", "Charon", "Achernar", "Puck", "Kore", "Fenrir", "Aoede", "Leda", "Orus", "Zephyr"]
REPO = get("FACTORY_REPO") or "mustafaqaysser/websipe-autonomous-factory"
BOT_REPO = get("GITHUB_REPOSITORY") or "mustafaqaysser/websipe-bot"
MODEL_URL = "https://pomf2.lain.la/f/c81j6z2y.mp4"  # V2 motion model preview

DEFAULT_STATE = {
    "offset": 0,
    "settings": {
        "auto_publish": False,
        "notify": True,
        "voice": "Riko",
        "next_topic": "",
        "awaiting_topic_for": "",
        "selected": [],
        "candidates_run": "",
        "candidates_map": {},
        "extra_sources": [],
        "publish_times_baghdad": ["17:00", "21:00"],
        "voice_speed": 1.2,
        "daily_count": 5,
        "qa_threshold": 9.7,
        "last_slots": {},
        "last_candidate_id": "",
    },
}


def load_state() -> dict:
    state = read_json(STATE_PATH, {})
    if not isinstance(state, dict) or "settings" not in state:
        return json.loads(json.dumps(DEFAULT_STATE))
    state.setdefault("offset", 0)
    for k, v in DEFAULT_STATE["settings"].items():
        state["settings"].setdefault(k, v)
    return state


def save_state(state: dict) -> None:
    write_json(STATE_PATH, state)


# ---------------------------------------------------------------- Telegram --
def tg(method: str, payload: dict | None = None, timeout: int = 30):
    token = get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN missing")
    return http_json(f"https://api.telegram.org/bot{token}/{method}",
                     payload, timeout=timeout)


def tg_send_video(chat_id, path: Path, caption: str = "",
                  keyboard: dict | None = None) -> bool:
    token = get("TELEGRAM_BOT_TOKEN")
    if not token or not Path(path).exists():
        return False
    boundary = "----ws" + uuid.uuid4().hex
    data = Path(path).read_bytes()
    parts = []
    for name, val in (("chat_id", str(chat_id)),
                      ("supports_streaming", "true")):
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                      f"{val}\r\n").encode())
    if caption:
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="caption"\r\n\r\n'
                      f"{caption[:1024]}\r\n").encode())
    if keyboard:
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="reply_markup"\r\n\r\n'
                      f"{json.dumps(keyboard)}\r\n").encode())
    parts.append((f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="video"; '
                  f'filename="{Path(path).name}"\r\n'
                  f"Content-Type: video/mp4\r\n\r\n").encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendVideo",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read().decode()).get("ok", False)
    except Exception as e:  # noqa: BLE001
        log(f"bot sendVideo failed: {e}")
        return False


def tg_send_document(chat_id, path: Path, caption: str = "",
                     keyboard: dict | None = None) -> bool:
    """Send as a file (document): keeps the original portrait file intact —
    Telegram serves it without the squeeze/re-encode video playback can add."""
    token = get("TELEGRAM_BOT_TOKEN")
    if not token or not Path(path).exists():
        return False
    boundary = "----ws" + uuid.uuid4().hex
    data = Path(path).read_bytes()
    parts = []
    parts.append((f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
                  f"{chat_id}\r\n").encode())
    if caption:
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="caption"\r\n\r\n'
                      f"{caption[:1024]}\r\n").encode())
    if keyboard:
        parts.append((f"--{boundary}\r\n"
                      f'Content-Disposition: form-data; name="reply_markup"\r\n\r\n'
                      f"{json.dumps(keyboard)}\r\n").encode())
    parts.append((f"--{boundary}\r\n"
                  f'Content-Disposition: form-data; name="document"; '
                  f'filename="{Path(path).name}"\r\n'
                  f"Content-Type: video/mp4\r\n\r\n").encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return json.loads(resp.read().decode()).get("ok", False)
    except Exception as e:  # noqa: BLE001
        log(f"bot sendDocument failed: {e}")
        return False


def menu_keyboard() -> dict:
    rows = [
        [("🏢 لوحة العملاء", "outreach_menu"), ("🚀 تشغيل دفعة الآن", "outreach_run")],
        [("📊 ملخص العملاء", "outreach_stats"), ("📧 معاينة الإيميلات", "outreach_emails")],
        [("📋 شركات إنستغرام", "outreach_ig_list"), ("📥 تحميل الجداول CSV", "outreach_csv")],
        [("⏸️ إيقاف / تشغيل الإرسال", "outreach_toggle"), ("💰 الباقات والأسعار", "prices")],
        [("📱 حالة إنستغرام", "insta"), ("🔔 تنبيهات تيليغرام", "notify_toggle")],
        [("🎬 عينات فيديو (يدوي)", "last_video"), ("🏭 تشغيل يدوي", "run_now")],
        [("🆘 مساعدة", "help")],
    ]
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                for row in rows]}


def outreach_keyboard() -> dict:
    rows = [
        [("📊 ملخص العملاء", "outreach_stats"), ("🚀 تشغيل دفعة الآن", "outreach_run")],
        [("📋 شركات إنستغرام", "outreach_ig_list"), ("📥 تحميل الجداول CSV", "outreach_csv")],
        [("📧 معاينة الإيميلات", "outreach_emails"), ("⏸️ إيقاف / تشغيل", "outreach_toggle")],
        [("🔙 القائمة الرئيسية", "menu")],
    ]
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                for row in rows]}


def _load_live_outreach_state() -> dict:
    """Always fetch the freshest outreach_state.json directly from GitHub so the
    long-running bot runner never displays stale local disk data."""
    import base64
    import outreach_engine as oe
    try:
        resp = gh("GET", f"/repos/{BOT_REPO}/contents/outreach_state.json")
        if isinstance(resp, dict) and resp.get("content"):
            raw = base64.b64decode(resp["content"]).decode("utf-8")
            data = json.loads(raw)
            for k, v in oe.DEFAULT_STATE.items():
                data.setdefault(k, v if not isinstance(v, list) else list(v))
            return data
    except Exception:
        pass
    return oe.load_outreach_state()


def _rows(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in rows if r]}


def send(chat_id, text: str, keyboard: dict | None = None) -> None:
    chunks = [text[i:i + 3900] for i in range(0, max(1, len(text)), 3900)]
    for idx, ch in enumerate(chunks):
        payload: dict = {"chat_id": chat_id, "text": ch,
                         "disable_web_page_preview": True}
        if keyboard and idx == len(chunks) - 1:
            payload["reply_markup"] = keyboard
        try:
            tg("sendMessage", payload)
        except Exception as e:  # noqa: BLE001
            log(f"bot send failed: {e}")


def send_photo(chat_id, photo_url: str, caption: str, keyboard: dict | None = None) -> None:
    payload: dict = {"chat_id": chat_id, "photo": photo_url, "caption": caption[:1024]}
    if keyboard:
        payload["reply_markup"] = keyboard
    try:
        tg("sendPhoto", payload)
    except Exception as e:  # noqa: BLE001
        log(f"bot sendPhoto failed ({e}); falling back to text")
        send(chat_id, caption, keyboard)


def _load_lemo_styles() -> list[dict]:
    data = read_json(ROOT / "lemo_styles.json", [])
    return [c for c in data if isinstance(c, dict) and not c.get("needs")]


def _style_poster_url(engine_hint: str) -> str:
    h = (engine_hint or "").strip()
    if h.startswith("lemo:"):
        slug = h[5:].strip()
        return f"https://raw.githubusercontent.com/lemomo-ai/lemo-opuscar/main/styles/{slug}/poster.jpg"
    if h == "michelin":
        return "https://raw.githubusercontent.com/lemomo-ai/lemo-opuscar/main/styles/chalkboard/poster.jpg"
    if h == "three3d":
        return "https://raw.githubusercontent.com/lemomo-ai/lemo-opuscar/main/styles/assembly-line-diagram/poster.jpg"
    return "https://raw.githubusercontent.com/lemomo-ai/lemo-opuscar/main/styles/blueprint/poster.jpg"


def _propose_styles_for_topic(topic_txt: str) -> dict:
    """Use Groq ai_pool to pick the #1 best style + 3 strong distinct alternatives
    from the 99-style lemo-opuscar library (+ michelin / three3d)."""
    import ai_pool
    styles = _load_lemo_styles()
    valid_slugs = {c["slug"] for c in styles}
    short_cat = "\n".join(
        f"- lemo:{c['slug']} ({c.get('en', c['slug'])} | {c.get('category', '')})"
        for c in styles[:96]
    )
    prompt = (
        "You are the Creative Director of @websipe.iq (studio-grade motion graphics Reels).\n"
        f"Topic: {topic_txt}\n\n"
        "Pick the SINGLE BEST visual style (`primary`) and 3 DISTINCT strong alternative styles (`alternatives`) "
        "from the list below (you may also pick `michelin` for ink-storybook storytelling or `three3d` for cinematic 3D).\n"
        "Every `hint` MUST be either `michelin`, `three3d`, or `lemo:<slug>` from the exact list below.\n"
        "Write `reason_ar` in crisp Arabic (1 short sentence explaining how the video will look).\n"
        "Return ONLY valid JSON: "
        "{\"primary\": {\"hint\": \"lemo:...\", \"name\": \"...\", \"reason_ar\": \"...\"}, "
        "\"alternatives\": [{\"hint\": \"lemo:...\", \"name\": \"...\", \"reason_ar\": \"...\"}, ... (3 items)]}\n\n"
        f"Available styles:\n{short_cat}"
    )
    fallback = {
        "primary": {"hint": "lemo:blueprint", "name": "Blueprint X-Ray", "reason_ar": "مخطط هندسي تقني يكشف التفاصيل الداخلية بدقة سينمائية."},
        "alternatives": [
            {"hint": "lemo:briefing-board", "name": "Briefing Board", "reason_ar": "لوحة تحقيق احترافية تعرض الأدلة والخطوات بشكل مشوّق."},
            {"hint": "lemo:chalkboard", "name": "Chalkboard Explainer", "reason_ar": "شرح بصري سريع وواضح على سبورة سينمائية متحركة."},
            {"hint": "lemo:caption-news", "name": "Caption News", "reason_ar": "أسلوب إخباري حديث سريع الإيقاع يجذب الانتباه من أول ثانية."},
        ],
    }
    try:
        raw = ai_pool.ai_chat([{"role": "user", "content": prompt}], json_mode=True, temperature=0.5, timeout=20)
        obj = json.loads(raw)
        def _clean(item):
            h = str(item.get("hint") or "").strip()
            if h not in ("michelin", "three3d"):
                if h.startswith("lemo:") and h[5:] in valid_slugs:
                    pass
                elif h in valid_slugs:
                    h = f"lemo:{h}"
                else:
                    return None
            return {
                "hint": h,
                "name": str(item.get("name") or h)[:50],
                "reason_ar": str(item.get("reason_ar") or "ستايل موشن غرافيك متناسق مع الفكرة.")[:160],
            }
        prim = _clean(obj.get("primary") or {})
        alts = [x for x in (_clean(a) for a in (obj.get("alternatives") or [])) if x]
        # Ensure uniqueness
        seen_h = {prim["hint"]} if prim else set()
        uniq_alts = []
        for a in alts:
            if a["hint"] not in seen_h:
                seen_h.add(a["hint"])
                uniq_alts.append(a)
        for fb in fallback["alternatives"]:
            if len(uniq_alts) >= 3:
                break
            if fb["hint"] not in seen_h:
                seen_h.add(fb["hint"])
                uniq_alts.append(fb)
        if prim:
            return {"primary": prim, "alternatives": uniq_alts[:3]}
    except Exception as e:
        log(f"style propose failed: {e}")
    return fallback


def menu_text(state: dict) -> str:
    s = state["settings"]
    return (
        "🏢 بوت Websipe — مركز جلب العملاء\n\n"
        "المصنع يبحث يومياً عن شركات جديدة، يدرس مواقعها، ويرسل لها إيميلات احترافية بعروض Websipe "
        "وينظم العملاء بقوائم إنستغرام وواتساب — وأنت تتحكم بكل شيء من هنا 🎯\n\n"
        f"🔔 التنبيهات: {'شغّالة ✅' if s['notify'] else 'موقوفة ⏸️'}\n"
        f"🎙️ صوت العينات اليدوية: {s['voice']} (سرعة {s.get('voice_speed', 1.2)}x)\n\n"
        "اكتبلي أي أمر بالعربي الحر (مثلاً: «شغّل دفعة إيميلات اليوم»، "
        "«الحد اليومي 30»، «شوف آخر الإيميلات») وأنا أنفّذه فوراً ✅"
    )


# ----------------------------------------------------------------- GitHub --
def gh(method: str, path: str, payload: dict | None = None):
    token = get("FACTORY_TOKEN") or get("GITHUB_TOKEN") or get("GH_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN missing (bot must run in Actions or with GH_TOKEN)")
    headers = {"Authorization": f"Bearer {token}",
               "Accept": "application/vnd.github+json"}
    return http_json(f"https://api.github.com{path}", payload,
                     headers=headers, timeout=60,
                     method=method)


def latest_video_path() -> Path | None:
    local = OUT / "final_reel.mp4"
    if local.exists() and local.stat().st_size > 10000:
        return local
    try:
        arts = gh("GET", f"/repos/{REPO}/actions/artifacts?per_page=20")
    except Exception as e:  # noqa: BLE001
        log(f"list artifacts failed: {e}")
        return None
    items = [a for a in arts.get("artifacts", [])
             if str(a.get("name", "")).startswith(("daily5-", "reel-")) and not a.get("expired")]
    if not items:
        return None
    art = items[0]
    token = get("FACTORY_TOKEN") or get("GITHUB_TOKEN") or get("GH_TOKEN")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/actions/artifacts/{art['id']}/zip",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            blob = resp.read()
    except Exception as e:  # noqa: BLE001
        log(f"download artifact failed: {e}")
        return None
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        for name in zf.namelist():
            if name.endswith("final_reel.mp4"):
                out = Path("/tmp/ws_last_reel.mp4")
                out.write_bytes(zf.read(name))
                return out
    return None


# ---------------------------------------------------------------- actions --
def act_last_video(chat_id, state: dict) -> None:
    send(chat_id, "🎬 جايبة آخر فيديو جاهز… لحظات")
    path = None
    url = state["settings"].get("model_url", "") or MODEL_URL
    if url:  # approved model preview hosted for review
        try:
            data = urllib.request.urlopen(url, timeout=120).read()
            p = Path("/tmp/ws_model.mp4")
            p.write_bytes(data)
            path = p
        except Exception as e:  # noqa: BLE001
            log(f"model download failed: {e}")
    if not path:
        path = latest_video_path()
    if path and tg_send_document(chat_id, path, "🎬 آخر ريل من مصنع Websipe"):
        send(chat_id, "✅ هذا آخر فيديو. تريد تولّد واحد جديد؟ اضغط «شغّل المصنع الآن» 🏭",
             menu_keyboard())
    else:
        send(chat_id, "⚠️ ما لگيت فيديو جاهز بعد. شغّل المصنع أولاً من زر «شغّل المصنع الآن» 🏭",
             menu_keyboard())


def act_run_now(chat_id, state: dict) -> None:
    try:
        topic = (state.get("settings", {}).get("next_topic") or "").strip()
        inputs = {"count": "1", "topic": topic} if topic else {"count": "1"}
        gh("POST", f"/repos/{REPO}/actions/workflows/websipe-factory.yml/dispatches",
           {"ref": "main", "inputs": inputs})
        if topic:
            state["settings"]["next_topic"] = ""
            save_state(state)
            send(chat_id, f"🏭 انطلق المصنع فوراً (فيديو واحد سريع) على موضوعك:\n📌 {topic[:120]}\n"
                          "🎙️ بصوت Riko + فحص الجودة… سيصلك هنا مباشرة 🎬", menu_keyboard())
        else:
            send(chat_id, "🏭 انطلق المصنع الآن (فيديو واحد سريع)!\n"
                          "🎙️ بصوت Riko + فحص الجودة… سيصلك هنا مباشرة 🎬", menu_keyboard())
    except Exception as e:  # noqa: BLE001
        send(chat_id, f"⚠️ تعذّر التشغيل: {str(e)[:200]}", menu_keyboard())


def act_status(chat_id, state: dict) -> None:
    lines = ["📊 حالة آخر التشغيلات:"]
    try:
        runs = gh("GET", f"/repos/{REPO}/actions/runs?per_page=3")
        for r in runs.get("workflow_runs", []):
            st = r.get("status")
            cc = r.get("conclusion") or "-"
            lines.append(f"• {r.get('name','factory')} — {st}/{cc} "
                         f"({str(r.get('created_at',''))[:16].replace('T',' ')})")
    except Exception as e:  # noqa: BLE001
        lines.append(f"• تعذّر جلب الحالة: {str(e)[:120]}")
    send(chat_id, "\n".join(lines), menu_keyboard())


def act_history(chat_id, state: dict) -> None:
    data = []
    try:
        import base64
        resp = gh("GET", f"/repos/{REPO}/contents/history.json")
        if isinstance(resp, dict) and resp.get("content"):
            data = json.loads(base64.b64decode(resp["content"]).decode("utf-8"))
    except Exception:
        data = read_json(ROOT / "history.json", [])
    entries = data if isinstance(data, list) else data.get("entries", [])
    if not entries:
        send(chat_id, "🎞️ السجل فارغ بعد — أول ريلات بالمشوار قريباً.", menu_keyboard())
        return
    lines = ["🎞️ آخر الريلز:"]
    for e in entries[-5:][::-1]:
        if isinstance(e, dict):
            topic = e.get("topic") or e.get("title") or e.get("idea") or "-"
            date = e.get("date") or e.get("ts") or ""
            lines.append(f"• {str(date)[:10]} — {str(topic)[:70]}")
        else:
            lines.append(f"• {str(e)[:70]}")
    send(chat_id, "\n".join(lines), menu_keyboard())


def act_voice(chat_id, state: dict) -> None:
    cur = state["settings"].get("voice", "Riko")
    nxt = VOICES[(VOICES.index(cur) + 1) % len(VOICES)] if cur in VOICES else VOICES[0]
    state["settings"]["voice"] = nxt
    send(chat_id, f"🎙️ تمام! صوت التعليق للريلز الجاية: *{nxt}*\n"
                  f"(الأصوات المتاحة: {', '.join(VOICES)})\n"
                  f"اضغط «صوت التعليق» مرة ثانية للتبديل.", menu_keyboard())


def act_topic_prompt(chat_id, state: dict) -> None:
    state["settings"]["awaiting_topic_for"] = str(chat_id)
    send(chat_id, "✍️ اكتب موضوع الريل الجاي بنص واحد (مثلاً: «عرض خاص لمتجر ملابس»)\n"
                  "والمصنع راح ينفذه بالتشغيل الجاي. اكتب /cancel للإلغاء.")


def act_prices(chat_id, state: dict) -> None:
    text = ("💰 باقات Websipe للموشن:\n\n"
            "١) باقة الانطلاق — ريل إعلاني واحد احترافي 🎬\n"
            "٢) باقة الأعمال — ٤ ريلز بالشهر + كابشن جاهز 📱\n"
            "٣) الباقة الشاملة — ٨ ريلز + إدارة محتوى كاملة 🚀\n\n"
            "للسعر الدقيق حسب مشروعك: علّق «سعر» بأي ريل "
            "أو راسلنا واتساب.")
    wa = get("WHATSAPP_LINK")
    if wa:
        text += f"\n📞 واتساب: {wa}"
    send(chat_id, text, menu_keyboard())


def act_portfolio(chat_id, state: dict) -> None:
    url = get("PORTFOLIO_URL")
    if url:
        send(chat_id, f"🖼️ معرض أعمالنا:\n{url}", menu_keyboard())
    else:
        send(chat_id, "🖼️ معرض الأعمال يُجهَّز حالياً — "
                      "أحدث النماذج توصلك هنا مع كل ريل 🎬", menu_keyboard())


def act_insta(chat_id, state: dict) -> None:
    token, ig = get("IG_ACCESS_TOKEN"), get("IG_BUSINESS_ID")
    if not (token and ig):
        send(chat_id, "📱 إنستغرام غير مربوط بعد (ننتظر توكن Graph API).",
             menu_keyboard())
        return
    try:
        info = http_json(f"{GRAPH}/{ig}?fields=username,followers_count,media_count",
                         headers={"Authorization": f"Bearer {token}"}, timeout=30)
        send(chat_id, f"📱 إنستغرام مربوط ✅\n"
                      f"الحساب: @{info.get('username','-')}\n"
                      f"المتابعون: {info.get('followers_count','-')}\n"
                      f"المنشورات: {info.get('media_count','-')}",
             menu_keyboard())
    except Exception as e:  # noqa: BLE001
        send(chat_id, f"⚠️ تعذّر جلب حالة إنستغرام: {str(e)[:160]}", menu_keyboard())


def act_schedule(chat_id, state: dict) -> None:
    s = state["settings"]
    times = s.get("publish_times_baghdad") or []
    ttxt = "، ".join(times) if times else "غير مضبوطة"
    send(chat_id, f"📅 مواعيد النشر الحالية (بتوقيت بغداد): {ttxt}\n"
                  f"• إنتاج اليوم: {s.get('daily_count', 5)} فيديوهات | سرعة الصوت {s.get('voice_speed', 1.2)}x | جودة ≥{s.get('qa_threshold', 9.7)}\n"
                  "البوت يشغّل المصنع تلقائياً بهالمواعيد 🎬\n"
                  "تريد تغيّر المواعيد؟ اكتبلي مثلاً: «النشر يكون ب٥ العصر و٩ بالليل» وأنا أعدّلها فوراً ✅",
         menu_keyboard())


def act_ideas(chat_id, state: dict) -> None:
    """Dynamically generate 5 fresh, non-cliché viral Reel ideas in Fusha via ai_pool
    (Groq 14,400/day -> Gemini -> OpenRouter) with 1-tap launch buttons."""
    import ai_pool
    ideas: list[dict] = []
    prompt = (
        "You are the Creative Director of @websipe.iq (high-craft faceless motion-graphics & X-Ray explainer Reels). "
        "Invent 5 FRESH, jaw-dropping, non-cliché viral Reel ideas in crisp Modern Standard Arabic (الفصحى السلسة). "
        "Style benchmark: how supermarket anti-theft gates work, how NFC card skimming works from centimeters away, "
        "hidden physical/digital engineering mechanics that look MIND-BLOWING in 3D/X-Ray motion graphics (30-45s). "
        "NEVER suggest generic marketing clichés (no 'أخطاء إنستغرام' or 'عرض نهاية الأسبوع'). "
        "Return ONLY a valid JSON object: {\"ideas\": [{\"title\": \"...\", \"hook\": \"...\", \"visual\": \"...\"}]}."
    )
    try:
        raw = ai_pool.ai_chat([{"role": "user", "content": prompt}], json_mode=True, temperature=0.95, timeout=25)
        parsed = json.loads(raw)
        arr = parsed.get("ideas") if isinstance(parsed, dict) else parsed
        if isinstance(arr, list) and len(arr) >= 3:
            ideas = arr[:5]
    except Exception as e:
        log(f"act_ideas ai_pool failed: {str(e)[:120]}")

    if not ideas:
        ideas = [
            {"title": "كيف تسرق بطاقتك البنكية داخل جيبك عبر NFC؟", "hook": "يُسحب المبلغ من بطاقتك وأنت واقف بالمول دون أن يلمس أحد جيبك!", "visual": "X-Ray لمحفظة وجهاز قارئ NFC"},
            {"title": "كيف تكشف بوابات المولات السرقة خلال جزء من الثانية؟", "hook": "ملصق ورقي صغير داخل العلبة هو ما يطلق صفارة الإنذار!", "visual": "تشريح مغناطيسي لبوابة الأمان"},
            {"title": "كيف تتعرف شاشة الصراف الآلي على النقود المزورة؟", "hook": "في 0.2 ثانية تفحص الماكينة 7 طبقات مخفية داخل الورقة النقدية!", "visual": "أشعة فوق بنفسجية ومغناطيسية للعملة"},
            {"title": "كيف يلتقط الرادار سرعتك من مسافة كيلومتر بالليل؟", "hook": "موجة غير مرئية ترتد عن سيارتك وتحسب سرعتك بدقة مليمترية!", "visual": "تأثير دوبلر ثلاثي الأبعاد على الطريق"},
            {"title": "كيف تحمي شريحة SIM بياناتك داخل هاتفك المغلق؟", "hook": "شريحة بحجم الظفر تحتوي معالجاً ونظام تشغيل سرياً لا تراه!", "visual": "تكبير ميكروسكوبي لطبقات شريحة SIM"},
        ]

    state["settings"]["last_ideas"] = ideas
    save_state(state)
    lines = ["💡 5 أفكار جديدة مولّدة بالذكاء الاصطناعي (مخصصة للموشن غرافيك):\n"]
    for idx, it in enumerate(ideas, 1):
        lines.append(
            f"{idx}) 🔥 {it.get('title', '')}\n"
            f"   🎯 الهوك: «{it.get('hook', '')}»\n"
            f"   🎬 المشهد: {it.get('visual', '')}"
        )
    lines.append("\nاختر رقم الفكرة من الأزرار جوه (أو اكتبلي «نفذ فكرة 2») حتى يشغّل المصنع عليها فوراً بصوت Riko 👇")
    rows = [
        [(f"🎬 نفّذ فكرة {i}", f"run_idea_{i-1}") for i in range(1, min(4, len(ideas) + 1))],
        [(f"🎬 نفّذ فكرة {i}", f"run_idea_{i-1}") for i in range(4, len(ideas) + 1)],
        [("🔄 ولّد 5 أفكار جديدة", "ideas"), ("🔙 القائمة الرئيسية", "menu")],
    ]
    kb = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}
    send(chat_id, "\n".join(lines), kb)


def act_help(chat_id, state: dict) -> None:
    send(chat_id, "🆘 أوامر البوت:\n"
                  "/start أو /menu — القائمة الرئيسية\n"
                  "/video — آخر فيديو جاهز 🎬\n"
                  "/run — تشغيل المصنع الآن 🏭\n"
                  "/status — حالة التشغيلات 📊\n"
                  "/schedule — جدول النشر 📅\n"
                  "/ideas — أفكار ريلز 💡\n"
                  "/voice — تبديل صوت التعليق 🎙️\n"
                  "/topic — تحديد موضوع الريل الجاي ✍️\n"
                  "/price — الباقات 💰\n"
                  "/help — هذه القائمة\n\n"
                  "🏢 البوت الآن مركز جلب عملاء: بحث وإيميلات وقوائم إنستغرام/واتساب يومياً.\n\n"
                  "💬 اكتبلي بأي صيغة حرة وأنا أنفذ:\n"
                  "«شغّل دفعة إيميلات اليوم»، «وقف الإرسال»، «شوف آخر الإيميلات»،\n"
                  "«الحد اليومي 30»، «لوحة العملاء»، «شو حالة التشغيل؟»\n"
                  "🎬 إنتاج الفيديو والعينات صار يدوياً فقط عند الطلب.", menu_keyboard())


ACTIONS = {
    "last_video": act_last_video,
    "run_now": act_run_now,
    "status": act_status,
    "history": act_history,
    "voice": act_voice,
    "topic": act_topic_prompt,
    "prices": act_prices,
    "portfolio": act_portfolio,
    "insta": act_insta,
    "schedule": act_schedule,
    "ideas": act_ideas,
    "help": act_help,
}

COMMANDS = {
    "/start": "menu", "/menu": "menu", "/video": "last_video",
    "/run": "run_now", "/status": "status", "/schedule": "schedule",
    "/ideas": "ideas", "/history": "history", "/voice": "voice",
    "/topic": "topic", "/price": "prices", "/outreach": "outreach_menu", "/help": "help",
}


def dispatch(chat_id, key: str, state: dict) -> None:
    if key == "menu":
        send(chat_id, menu_text(state), menu_keyboard())
        return
    if key == "outreach_menu":
        os_st = _load_live_outreach_state()
        status_lbl = "موقوف ⏸️" if os_st.get("paused") else "شغّال تلقائياً يومياً ✅"
        send(
            chat_id,
            "🏢 لوحة تحكم مصنع العملاء والعروض (Websipe)\n\n"
            f"⚙️ الحالة: {status_lbl}\n"
            f"📧 إجمالي الإيميلات المرسلة: {len(os_st.get('sent_emails', []))}\n"
            f"📸 شركات بجدول إنستغرام: {len(os_st.get('ig_queue', []))}\n"
            f"💬 شركات بجدول واتساب: {len(os_st.get('wa_queue', []))}\n"
            f"🕒 آخر تشغيل: {os_st.get('last_run') or 'لم يعمل بعد'}\n"
            f"📝 آخر ملخص: {os_st.get('last_summary') or '—'}\n\n"
            "اختر إجراء من الأزرار 👇",
            outreach_keyboard(),
        )
        return
    if key == "outreach_stats":
        os_st = _load_live_outreach_state()
        recent = os_st.get("sent_emails", [])[-5:]
        lines = [f"• {x.get('company')} ({x.get('email')})" for x in recent] or ["لا توجد إيميلات مرسلة بعد."]
        send(
            chat_id,
            f"📊 آخر 5 شركات تم مراسلتها بالإيميل (من أصل {len(os_st.get('sent_emails', []))}):\n\n"
            + "\n".join(lines),
            outreach_keyboard(),
        )
        return
    if key == "outreach_ig_list":
        os_st = _load_live_outreach_state()
        q = os_st.get("ig_queue", [])[:5]
        if not q:
            send(
                chat_id,
                "📋 قائمة شركات إنستغرام فاضية حالياً — اضغط 🚀 تشغيل دفعة الآن لتعبئتها فوراً!",
                outreach_keyboard(),
            )
            return
        chunks = []
        for idx, item in enumerate(q, 1):
            chunks.append(
                f"{idx}) 🏢 {item.get('company')}\n"
                f"📸 https://instagram.com/{item.get('handle')}\n"
                f"💬 الرسالة المختصرة:\n{item.get('pitch')}"
            )
        send(chat_id, f"📋 أول 5 شركات من أصل {len(os_st.get('ig_queue', []))} جاهزة للإرسال:\n\n" + "\n\n---\n\n".join(chunks), outreach_keyboard())
        return
    if key == "outreach_csv":
        import outreach_engine as oe
        os_st = _load_live_outreach_state()
        oe._export_csv_tables(os_st)
        sent_any = False
        for path, cap_txt, ctype in [
            (oe.DASH_HTML, f"✨ لوحة العملاء التفاعلية للموبايل (إنستغرام: {len(os_st.get('ig_queue', []))} | واتساب: {len(os_st.get('wa_queue', []))} | إيميلات: {len(os_st.get('sent_emails', []))}) — افتحها بـ Safari للنسخ والفتح بنقرة واحدة!", "text/html"),
            (oe.IG_CSV, f"📸 جدول CSV إنستغرام ({len(os_st.get('ig_queue', []))} شركة)", "text/csv"),
            (oe.WA_CSV, f"💬 جدول CSV واتساب ({len(os_st.get('wa_queue', []))} شركة)", "text/csv"),
        ]:
            if path.exists():
                token = get("TELEGRAM_BOT_TOKEN")
                if token:
                    boundary = "----WebsipeCsvBoundary"
                    body = (
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{cap_txt}\r\n"
                        f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{path.name}\"\r\n"
                        f"Content-Type: {ctype}\r\n\r\n"
                    ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")
                    req = urllib.request.Request(
                        f"https://api.telegram.org/bot{token}/sendDocument",
                        data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    )
                    try:
                        urllib.request.urlopen(req, timeout=30)
                        sent_any = True
                    except Exception as e:
                        log(f"sendDocument CSV failed: {e}")
        if not sent_any:
            send(chat_id, "⚠️ تعذّر إرسال ملفات CSV — اضغط 🚀 تشغيل دفعة الآن أولاً.", outreach_keyboard())
        return
    if key == "outreach_toggle":
        import outreach_engine as oe
        os_st = oe.load_outreach_state()
        os_st["paused"] = not os_st.get("paused", False)
        oe.save_outreach_state(os_st)
        send(
            chat_id,
            f"⚙️ الإرسال اليومي للعملاء الآن: {'موقوف ⏸️' if os_st['paused'] else 'شغّال يومياً ✅'}",
            outreach_keyboard(),
        )
        return
    if key == "outreach_run":
        try:
            gh("POST", f"/repos/{BOT_REPO}/actions/workflows/daily-outreach.yml/dispatches", {"ref": "main"})
            send(chat_id, "🚀 تم تشغيل دفعة فحص وإرسال الإيميلات على السحابة (GitHub Actions)! سيصلك التقرير هنا فور الانتهاء.", outreach_keyboard())
        except Exception as e:
            send(chat_id, f"⚠️ تعذّر تشغيل السحابة تلقائياً ({str(e)[:120]}) — تأكد من رفع `daily-outreach.yml` إلى GitHub.", outreach_keyboard())
        return
    if key == "outreach_emails":
        os_st = _load_live_outreach_state()
        sent = os_st.get("sent_emails", []) or []
        lines = [f"• {x.get('company')} ({x.get('email')}) — {str(x.get('sent_at', ''))[:10]}"
                 for x in sent[-5:]] or ["لا توجد إيميلات مرسلة بعد."]
        _wa = (os_st.get("wa_queue") or [{}])[0]
        sample = _wa.get("pitch") or "—"
        send(
            chat_id,
            "📧 إيميلات العملاء — كيف تُرسل؟\n\n"
            "القالب المعتمد: عنوان شخصي باسم الشركة (بدون كلمات خصم)، ثم 4-5 جمل فصحى راقية: "
            "ملاحظة حقيقية من موقع الشركة + عرض ميزة أتمتة مجانية ضمن بناء موقعها/تطبيقها "
            "مقابل إدراج المشروع بمعرض الأعمال + رابط واتساب مباشر، والتوقيع: «مصطفى — Websipe»."
            f"\n\n📬 آخر المُرسلين ({len(sent)} إيميل):\n" + "\n".join(lines)
            + f"\n\n💬 مثال رسالة واتساب مختصرة جاهزة من القوائم:\n{str(sample)[:300]}",
            outreach_keyboard(),
        )
        return
    if key == "notify_toggle":
        state["settings"]["notify"] = not state["settings"].get("notify", True)
        on = state["settings"]["notify"]
        send(chat_id, f"🔔 تنبيهات تيليغرام: {'شغّالة ✅' if on else 'موقوفة ⏸️'} "
                      f"(تقارير التشغيل {'توصلك' if on else 'ما توصلك'})",
             menu_keyboard())
        return
    if key == "publish_toggle":
        state["settings"]["auto_publish"] = not state["settings"].get("auto_publish", True)
        on = state["settings"]["auto_publish"]
        send(chat_id, f"🚀 النشر التلقائي على إنستغرام: {'شغّال ✅' if on else 'موقوف ⏸️'}",
             menu_keyboard())
        return
    if key.startswith("run_idea_"):
        try:
            idx = int(key.split("_")[-1])
            ideas = state["settings"].get("last_ideas") or []
            if not ideas:
                import base64
                try:
                    resp = gh("GET", f"/repos/{BOT_REPO}/contents/bot_state.json")
                    if isinstance(resp, dict) and resp.get("content"):
                        live_bs = json.loads(base64.b64decode(resp["content"]).decode("utf-8"))
                        ideas = (live_bs.get("settings") or {}).get("last_ideas") or []
                        state["settings"]["last_ideas"] = ideas
                except Exception:
                    pass
            if not (0 <= idx < len(ideas)):
                send(chat_id, "⚠️ اضغط 💡 أفكار ريلز أولاً لتوليد قائمة أفكار جديدة.", menu_keyboard())
                return
            idea = ideas[idx]
            topic_txt = f"{idea.get('title', '')} — {idea.get('hook', '')}"
            send(chat_id, "🎨 جاري اختيار أفضل ستايل بصري للفكرة وتجهيز صورة المعاينة…")
            proposal = _propose_styles_for_topic(topic_txt)
            state["settings"]["pending_style"] = {
                "topic": topic_txt,
                "title": idea.get("title", ""),
                "primary": proposal["primary"],
                "alternatives": proposal["alternatives"],
            }
            state["settings"]["next_topic"] = topic_txt
            save_state(state)
            p = proposal["primary"]
            cap = (
                f"🎨 الستايل المقترح للفيديو:\n"
                f"🔥 {idea.get('title', '')}\n\n"
                f"✨ الستايل: {p['name']} ({p['hint']})\n"
                f"💡 لماذا يناسبها: {p['reason_ar']}\n\n"
                f"شوف الصورة فوق 👆 — موافق نرندر بهالستايل لو تحب تشوف 3 ستايلات بديلة؟"
            )
            kb = _rows([
                [("✅ موافق — ابدأ الرندر فوراً", "style_go_primary")],
                [("🔄 غيّر الستايل (3 خيارات بديلة)", "style_show_alts")],
                [("⬅️ القائمة الرئيسية", "menu")],
            ])
            send_photo(chat_id, _style_poster_url(p["hint"]), cap, kb)
        except Exception as e:
            send(chat_id, f"⚠️ تعذّر تجهيز معاينة الستايل ({str(e)[:120]})", menu_keyboard())
        return
    if key == "style_show_alts":
        pend = state["settings"].get("pending_style") or {}
        alts = pend.get("alternatives") or []
        if not alts:
            send(chat_id, "⚠️ اختر فكرة من 💡 أفكار ريلز أولاً حتى أجهزلك خيارات الستايلات.", menu_keyboard())
            return
        send(chat_id, "🎨 تمام! هذه 3 ستايلات بديلة قوية — اضغط الزر تحت الصورة الي تعجبك حتى أبلّش الرندر فوراً 👇")
        for i, a in enumerate(alts[:3]):
            cap = (
                f"🎨 خيار بديل #{i+1}: {a['name']} ({a['hint']})\n"
                f"💡 {a['reason_ar']}"
            )
            kb = _rows([[
                (f"🎬 اختر ستايل #{i+1} وابدأ الرندر", f"style_go_alt_{i}"),
            ]])
            send_photo(chat_id, _style_poster_url(a["hint"]), cap, kb)
        return
    if key == "style_go_primary" or key.startswith("style_go_alt_"):
        pend = state["settings"].get("pending_style") or {}
        topic_txt = (pend.get("topic") or state["settings"].get("next_topic") or "").strip()
        if not topic_txt:
            send(chat_id, "⚠️ لا توجد فكرة محددة حالياً — اضغط 💡 أفكار ريلز أولاً.", menu_keyboard())
            return
        if key == "style_go_primary":
            chosen = pend.get("primary") or {"hint": "lemo:blueprint", "name": "Blueprint"}
        else:
            try:
                ai = int(key.split("_")[-1])
                chosen = (pend.get("alternatives") or [])[ai]
            except Exception:
                send(chat_id, "⚠️ تعذّر قراءة الخيار — جرّب الضغط على 💡 أفكار ريلز مرة ثانية.", menu_keyboard())
                return
        try:
            gh("POST", f"/repos/{REPO}/actions/workflows/websipe-factory.yml/dispatches",
               {"ref": "main", "inputs": {
                   "topic": topic_txt[:220],
                   "count": "1",
                   "style_hint": chosen["hint"],
               }})
            state["settings"]["next_topic"] = ""
            save_state(state)
            send(
                chat_id,
                f"🚀 انطلق المصنع فوراً على ستايلك المختار!\n"
                f"📌 الفكرة: {pend.get('title') or topic_txt[:90]}\n"
                f"🎨 الستايل: {chosen['name']} ({chosen['hint']})\n"
                f"🎙️ الصوت: Riko (فصحى)\n\n"
                f"⏳ خلال ~5–8 دقائق يوصلك الفيديو هنا مباشرة!",
                menu_keyboard(),
            )
        except Exception as e:
            send(chat_id, f"⚠️ تعذّر تشغيل المصنع ({str(e)[:140]})", menu_keyboard())
        return
    if key.startswith("pick_"):
        cid = key[5:]
        sel = state["settings"].setdefault("selected", [])
        if cid in (state["settings"].get("candidates_map") or {}):
            if cid not in sel:
                sel.append(cid)
            save_state(state)
            if len(sel) >= 2:
                _publish_selected(chat_id, state)
            else:
                send(chat_id, f"✅ اخترته ({len(sel)}/2) — اختر واحد بعد حتى أنشرهم 🚀")
        else:
            send(chat_id, "⚠️ هذا المرشح مو متوفر بعد (ربما إنتاج جديد نزل).")
        return
    if key.startswith("skip_"):
        cid = key[5:]
        sel = state["settings"].get("selected") or []
        if cid in sel:
            sel.remove(cid)
            state["settings"]["selected"] = sel
            save_state(state)
        send(chat_id, "⏭ تخطّيته.")
        return
    fn = ACTIONS.get(key)
    if fn:
        fn(chat_id, state)
    else:
        send(chat_id, menu_text(state), menu_keyboard())


def owner_ok(chat_id, state: dict | None = None) -> bool:
    allowed = get("TELEGRAM_CHAT_ID") or (state or {}).get("owner_chat_id", "")
    if allowed:
        return str(chat_id) == str(allowed)
    if state is not None:  # first-contact owner claim (separate bot repo)
        state["owner_chat_id"] = str(chat_id)
    return True


def process_update(u: dict, state: dict) -> None:
    if "callback_query" in u:
        cq = u["callback_query"]
        chat_id = cq.get("message", {}).get("chat", {}).get("id")
        if chat_id is None or not owner_ok(chat_id, state):
            return
        try:
            tg("answerCallbackQuery", {"callback_query_id": cq.get("id")})
        except Exception:  # noqa: BLE001
            pass
        dispatch(chat_id, str(cq.get("data", "")), state)
        return
    msg = u.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    text = str(msg.get("text") or "").strip()
    if chat_id is None or not owner_ok(chat_id, state) or not text:
        return
    s = state["settings"]
    if s.get("awaiting_topic_for") == str(chat_id) and not text.startswith("/"):
        s["next_topic"] = text[:200]
        s["awaiting_topic_for"] = ""
        send(chat_id, f"✅ تمام! موضوع الريل الجاي:\n«{text[:120]}»\n"
                      "راح يُنفذ بالتشغيل الجاي 🏭", menu_keyboard())
        return
    if text in ("/cancel",):
        s["awaiting_topic_for"] = ""
        send(chat_id, "تم إلغاء تحديد الموضوع.", menu_keyboard())
        return
    cmd = text.split()[0].split("@")[0].lower()
    key = COMMANDS.get(cmd)
    if key:
        dispatch(chat_id, key, state)
    else:
        handle_free_text(chat_id, text, state)


def _publish_selected(chat_id, state: dict) -> None:
    s = state["settings"]
    cmap = s.get("candidates_map") or {}
    chosen = [cmap[i] for i in (s.get("selected") or [])[:2] if i in cmap]
    payload = [{"id": c.get("id", ""), "url": c.get("url", ""),
                "caption": c.get("caption", "")} for c in chosen]
    if not payload:
        send(chat_id, "⚠️ ما لگيت المرشحين المختارين بعد.")
        return
    try:
        gh("POST", f"/repos/{REPO}/actions/workflows/publish-selected.yml/dispatches",
           {"ref": "main", "inputs": {"candidates": json.dumps(payload)}})
        send(chat_id, "🚀 انطلق النشر! أنشر الاثنين المختارين على @websipe.iq "
                      "وأوصلك النتيجة هنا فوراً 📲")
    except Exception as e:  # noqa: BLE001
        send(chat_id, f"⚠️ تعذّر النشر: {str(e)[:200]}")
    s["selected"] = []
    save_state(state)


_last_cand_sync = 0.0


def sync_candidates(state: dict) -> None:
    """Poll the factory repo candidates.json; send each new candidate
    video to the owner with pick/skip buttons (once per run_id)."""
    global _last_cand_sync
    now = time.time()
    if now - _last_cand_sync < 90:
        return
    _last_cand_sync = now
    s = state["settings"]
    chat_id = get("TELEGRAM_CHAT_ID") or s.get("owner_chat_id", "")
    if not chat_id:
        return
    try:
        data = gh("GET", f"/repos/{REPO}/contents/candidates.json")
        manifest = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        log(f"candidates sync skipped: {e}")
        return
    run_id = manifest.get("run_id", "")
    if not run_id or run_id == s.get("candidates_run"):
        return
    cands = manifest.get("candidates") or []
    s["selected"] = []
    save_state(state)
    if not cands:
        send(chat_id, "🏭 خلص تشغيل اليوم، لكن ما وصل أي مرشح بجودة ≥9.7. "
                      "جرّب «شغّل المصنع» أو ضيف مصادر ناجحة بروابط.")
        s["candidates_map"] = {}
        s["candidates_run"] = run_id
        save_state(state)
        return
    send(chat_id, f"🎬 إنتاج اليوم جاهز: {len(cands)} مرشح بجودة ≥9.7/10\n"
                  "شوف كل واحد واختر اثنين للنشر بأزرار الاختيار 👇")
    cmap: dict[str, dict] = {}
    for i, c in enumerate(cands, 1):
        cid = str(c.get("id") or f"c{i}")
        cmap[cid] = c
        kb = {"inline_keyboard": [[
            {"text": "✅ اختيار للنشر", "callback_data": f"pick_{cid}"},
            {"text": "⏭ تخطّي", "callback_data": f"skip_{cid}"}]]}
        caption = (f"#{i} — {c.get('engine_label', '')}\n"
                   f"QA {c.get('qa_score')}/10 | المصدر: {c.get('source_likes')} لايك "
                   f"({c.get('source_lang')})\n"
                   f"الهوك: {(c.get('hook') or '')[:90]}\n"
                   f"المصدر الأصلي: {c.get('source_url', '')}")
        sent = False
        url = c.get("url") or ""
        if url:
            try:
                blob = urllib.request.urlopen(url, timeout=180).read()
                if len(blob) < 49 * 1024 * 1024:
                    p = Path(f"/tmp/ws_cand_{cid}.mp4")
                    p.write_bytes(blob)
                    sent = tg_send_document(chat_id, p, caption, kb)
            except Exception as e:  # noqa: BLE001
                log(f"candidate send failed {cid}: {e}")
        if not sent:
            send(chat_id, caption + "\n(تعذر إرفاق الفيديو — الرابط بالمصنع)",
                 kb)
    s["candidates_map"] = cmap
    if cmap:
        s["last_candidate_id"] = list(cmap.keys())[-1]
    # mark the run consumed only after every candidate was delivered,
    # so a crash mid-loop re-sends instead of silently dropping reels
    s["candidates_run"] = run_id
    save_state(state)
    log(f"candidates synced: {len(cmap)} (run {run_id})")


_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_WORD_NUM = {"واحد": 1, "واحدة": 1, "اثنين": 2, "ثنين": 2, "ثلاثة": 3, "ثلاث": 3,
             "أربعة": 4, "أربع": 4, "خمسة": 5, "خمس": 5, "ستة": 6, "ست": 6,
             "سبعة": 7, "سبع": 7, "ثمانية": 8, "ثمان": 8, "تسعة": 9, "تسع": 9,
             "عشرة": 10, "عشر": 10}
_ORDINALS = {"الأول": 1, "الثاني": 2, "الثالث": 3, "الرابع": 4, "الخامس": 5}


def _ar_digits(t: str) -> str:
    return t.translate(_AR_DIGITS)


def _find_numbers(t: str) -> list[int]:
    out = []
    for m in re.finditer(r"\d+", t):
        out.append((m.start(), int(m.group())))
    for w, v in _WORD_NUM.items():
        for m in re.finditer(r"(?<![ء-ي])" + re.escape(w) + r"(?![ء-ي])", t):
            out.append((m.start(), v))
    return [v for _, v in sorted(out)]


def _apply_setting(state: dict, key: str, value) -> tuple[bool, str]:
    s = state["settings"]
    if key in ("publish_times_baghdad", "publish_times"):
        vals = value if isinstance(value, list) else [value]
        times = []
        for v in vals:
            m = re.match(r"^(\d{1,2}):(\d{2})$", str(v).strip())
            if m and int(m.group(1)) < 24:
                times.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        if not times:
            return False, "⚠️ ما فهمت المواعيد. گولّي مثلاً: «النشر ب٥ العصر و٩ بالليل»."
        s["publish_times_baghdad"] = sorted(set(times))
        return True, (f"✅ تم! مواعيد النشر (بغداد) صارت: {'، '.join(s['publish_times_baghdad'])}"
                      " — البوت يشغّل المصنع بهالمواعيد تلقائياً 🕔")
    if key == "voice_speed":
        try:
            v = max(0.5, min(2.5, float(value)))
        except Exception:
            return False, "⚠️ سرعة الصوت لازم رقم مثل 1.2"
        s["voice_speed"] = round(v, 2)
        return True, f"✅ تمام! سرعة الصوت للفيديوهات الجاية: {v}x 🎙️"
    if key == "daily_count":
        try:
            v = max(1, min(12, int(value)))
        except Exception:
            return False, "⚠️ عدد الفيديوهات لازم رقم بين 1 و12."
        s["daily_count"] = v
        return True, f"✅ تمام! إنتاج اليوم صار {v} فيديوهات/يوم 🎬"
    if key == "qa_threshold":
        try:
            v = max(8.0, min(10.0, float(value)))
        except Exception:
            return False, "⚠️ حد الجودة لازم رقم بين 8 و10."
        s["qa_threshold"] = v
        return True, f"✅ تمام! حد الجودة الأدنى صار ≥{v}/10"
    if key == "voice":
        if str(value) in VOICES:
            s["voice"] = str(value)
            return True, f"🎙️ تمام! صوت التعليق صار {value}"
        return False, f"⚠️ الصوت هذا ما عندي. المتاح: {', '.join(VOICES)}"
    if key in ("notify", "auto_publish"):
        s[key] = bool(value) if not isinstance(value, str) else value.lower() not in ("off", "0", "no", "false")
        lab = "التنبيهات" if key == "notify" else "النشر التلقائي"
        return True, f"{'✅' if s[key] else '⏸️'} {lab}: {'شغّال' if s[key] else 'موقوف'}"
    return False, ("⚠️ ما أعرف هذا الإعداد. أگدر أعدّل: مواعيد النشر، سرعة الصوت، "
                    "عدد الفيديوهات اليوم، حد الجودة، الصوت، التنبيهات، النشر التلقائي.")


def _parse_ops(text: str) -> dict:
    t = _ar_digits(text)
    ops: dict = {}
    m = (re.search(r"(\d+(?:\.\d+)?)\s*(?:x|×)", t)
         or re.search(r"سرعة\s*(?:الصوت\s*)?(\d+(?:\.\d+)?)", t)
         or re.search(r"(?:سرّع|تسريع|بنسبة)[^0-9]{0,24}(\d+(?:\.\d+)?)", t))
    if m:
        ops["speed"] = float(m.group(1))
    elif "سرّع" in t or "سرع" in t:
        ops["speed"] = 1.2
    m = re.search(r"(?:قص|احذف|ابدأ)\s*(?:من\s*)?(?:أول|اول)\s*(\d+)\s*(?:ثواني|ثانية|دقائق)", t)
    if m:
        ops["trim_start"] = float(m.group(1))
    m = re.search(r"(?:قص|احذف)\s*(?:من\s*)?(?:آخر|اخر)\s*(\d+)\s*(?:ثواني|ثانية|دقائق)", t)
    if m:
        ops["trim_end_from_end"] = float(m.group(1))
    if "بدون صوت" in t or "كتم" in t or "اسكت" in t:
        ops["mute"] = True
    if "ارفع الصوت" in t or "علّي الصوت" in t:
        ops["volume_db"] = 6.0
    if "خفض الصوت" in t or "نزّل الصوت" in t:
        ops["volume_db"] = -6.0
    return ops


def _apply_video_edit(chat_id, state: dict, params: dict) -> None:
    s = state["settings"]
    cmap = s.get("candidates_map") or {}
    cid = str(params.get("candidate_id") or "")
    if not cid and params.get("index") is not None:
        ids = list(cmap.keys())
        try:
            i = int(params["index"]) - 1
        except Exception:
            i = -1
        if 0 <= i < len(ids):
            cid = ids[i]
    if not cid:
        cid = str(s.get("last_candidate_id") or "")
    if not cid and cmap:
        cid = list(cmap.keys())[-1]
    cand = cmap.get(cid) or {}
    url = str(cand.get("url") or "")
    if not url:
        send(chat_id, "⚠️ ما عندي فيديو محفوظ أعدّل عليه حالياً. "
                      "شغّل المصنع أولاً أو اختر مرشحاً من إنتاج اليوم 🎬", menu_keyboard())
        return
    ops = params.get("ops") if isinstance(params.get("ops"), dict) else {}
    if not ops:
        ops = _parse_ops(str(params.get("instruction") or ""))
    if not ops:
        send(chat_id, "✂️ گولّي شنو أعدّل بالضبط على الفيديو؟ مثلاً: "
                      "«سرّع الفيديو 1.2x»، «قص أول 5 ثواني»، «بدون صوت».", menu_keyboard())
        return
    instr = str(params.get("instruction") or "")[:80]
    try:
        gh("POST", f"/repos/{REPO}/actions/workflows/edit-video.yml/dispatches",
           {"ref": "main", "inputs": {"url": url, "ops": json.dumps(ops),
                                      "caption": f"🎬 نسخة معدّلة: {instr}"}})
        send(chat_id, "✂️ تم! انطلق التعديل بالمصنع على الفيديو "
                      f"({json.dumps(ops, ensure_ascii=False)}) — يوصلك هنا كملف فور ما يخلص 🎬",
             menu_keyboard())
    except Exception as e:  # noqa: BLE001
        send(chat_id, f"⚠️ تعذّر تنفيذ التعديل: {str(e)[:180]}", menu_keyboard())


def _local_intent(text: str, state: dict) -> dict | None:
    """Deterministic fast-path for the owner's common edit commands."""
    t = _ar_digits(text)
    low = t.lower()
    s = state["settings"]
    cmap = s.get("candidates_map") or {}
    # 0) client-outreach commands (the factory's primary mission now)
    if any(w in t for w in ("ايميل", "إيميل")) and any(w in t for w in ("شوف", "معاينة", "شنو", "عرض", "ارسله", "أرسله")):
        return {"action": "outreach_emails", "params": {}, "reply": ""}
    if ("يومي" in t or "حد" in t) and ("ايميل" in t or "إيميل" in t or "ارسال" in t or "إرسال" in t):
        _nums = _find_numbers(t)
        if _nums:
            return {"action": "outreach_cap", "params": {"value": _nums[-1]}, "reply": ""}
    if any(w in t for w in ("وقف", "اوقف", "أوقف")) and any(w in t for w in ("ارسال", "إرسال", "ايميل", "إيميل", "دفعة")):
        return {"action": "outreach_toggle", "params": {}, "reply": ""}
    if any(w in t for w in ("ارسال", "إرسال", "ارسل", "أرسل", "شغل", "شغّل")) and any(w in t for w in ("ايميل", "إيميل", "دفعة", "اليوم", "اليومية")):
        return {"action": "outreach_run", "params": {}, "reply": ""}
    if "عملاء" in t or "لوحة" in t:
        return {"action": "outreach_menu", "params": {}, "reply": ""}
    # 1) video edits (explicit video context wins over settings)
    edit_words = any(w in t for w in ("عدّل", "عدل", "تعديل", "قص", "سرّع", "سرع",
                                      "كتم", "بدون صوت", "ارفع الصوت", "خفض الصوت"))
    video_ctx = any(w in t for w in ("فيديو", "مرشح", "المقطع"))
    _ops_pre = _parse_ops(t)
    _speed_is_setting = ("سرعة الصوت" in t or "سرعة صوت" in t
                         or ("الصوت" in t and set(_ops_pre.keys()) <= {"speed"}))
    if edit_words and (video_ctx or s.get("last_candidate_id") or cmap) and not _speed_is_setting:
        ops = _parse_ops(t)
        idx = None
        m = re.search(r"(?:مرشح|فيديو|مقطع)\s*(?:رقم|#)?\s*(\d+)(?!\.\d)", t)
        if m:
            idx = int(m.group(1))
        else:
            for w, v in _ORDINALS.items():
                if w in t:
                    idx = v
                    break
        return {"action": "edit_video",
                "params": {"index": idx, "ops": ops, "instruction": text}, "reply": ""}
    # 2) publish times
    if any(w in t for w in ("نشر", "موعد", "جدول")):
        nums = _find_numbers(t)
        if nums:
            pm = any(w in t for w in ("العصر", "المغرب", "الليل", "مساء", "بالليل")) or "pm" in low
            times = []
            for v in nums:
                h = v + 12 if (pm and 1 <= v <= 11) else v
                if 0 <= h <= 23:
                    times.append(f"{h:02d}:00")
            if times:
                return {"action": "edit_setting",
                        "params": {"key": "publish_times_baghdad", "value": sorted(set(times))},
                        "reply": ""}
    # 3) voice speed (settings)
    if "سرعة" in t or "سرّع" in t or re.search(r"\d+(?:\.\d+)?\s*(?:x|×)", t):
        m = (re.search(r"(\d+(?:\.\d+)?)\s*(?:x|×)", t)
             or re.search(r"سرعة\s*(\d+(?:\.\d+)?)", t)
             or re.search(r"بنسبة\s*(\d+(?:\.\d+)?)", t)
             or re.search(r"(\d+\.\d+)", t))
        val = float(m.group(1)) if m else 1.2
        return {"action": "edit_setting",
                "params": {"key": "voice_speed", "value": val}, "reply": ""}
    # 4) daily count
    m = re.search(r"(\d+)\s*(?:فيديوهات|مرشحين|ريلز)", t) or re.search(r"عدد[^\d]{0,20}(\d+)", t)
    if m and ("فيديو" in t or "عدد" in t):
        return {"action": "edit_setting",
                "params": {"key": "daily_count", "value": int(m.group(1))}, "reply": ""}
    # 5) QA threshold
    m = re.search(r"جودة\s*(?:≥|>=|الى|إلى|:)?\s*(\d+(?:\.\d+)?)", t)
    if m:
        return {"action": "edit_setting",
                "params": {"key": "qa_threshold", "value": float(m.group(1))}, "reply": ""}
    # 6) voice name mention
    for v in VOICES:
        if v.lower() in low and any(w in t for w in ("صوت", "خلي", "بدل", "غيّر", "غير")):
            return {"action": "set_voice", "params": {"voice": v}, "reply": ""}
    # 7) pick by number/ordinal
    if "اختر" in t or "اختار" in t:
        idx = None
        m = re.search(r"(?:مرشح|فيديو|رقم)\s*(?:رقم|#)?\s*(\d+)", t) or re.search(r"\d+", t)
        if m:
            idx = int(m.group(1) if m.lastindex else m.group(0))
        else:
            for w, v in _ORDINALS.items():
                if w in t:
                    idx = v
                    break
        if idx:
            return {"action": "pick", "params": {"index": idx}, "reply": ""}
    # 8) run / status phrases
    if "شغل" in t and "مصنع" in t:
        return {"action": "run_now", "params": {}, "reply": ""}
    if "حالة" in t and ("تشغيل" in t or "مصنع" in t):
        return {"action": "status", "params": {}, "reply": ""}
    return None


def handle_free_text(chat_id, text: str, state: dict) -> None:
    """Full Agentic Telegram Brain with 100-message persistent memory powered by ai_pool
    (Groq 14,400/day -> Gemini -> OpenRouter)."""
    import ai_pool
    s = state["settings"]
    hist: list[dict] = state.setdefault("chat_history", [])
    hist.append({"role": "user", "content": text})
    state["chat_history"] = hist[-100:]

    cmap = s.get("candidates_map") or {}
    cand_lines = "\n".join(
        f"{i}. id={cid} ({(c.get('engine_label') or '')}) {(c.get('hook') or '')[:60]}"
        for i, (cid, c) in enumerate(cmap.items(), 1)) or "(لا يوجد مرشحون حالياً)"
    ideas_list = s.get("last_ideas") or []
    ideas_lines = "\n".join(f"{i}. {it.get('title', '')}" for i, it in enumerate(ideas_list, 1)) or "(لا توجد أفكار حالية)"
    ctx = (
        f"الإعدادات: الصوت={s.get('voice')}، سرعة الصوت={s.get('voice_speed', 1.07)}x، "
        f"مواعيد النشر (بغداد)={s.get('publish_times_baghdad')}، إنتاج اليوم={s.get('daily_count', 5)}، "
        f"حد الجودة={s.get('qa_threshold', 9.7)}، التنبيهات={s.get('notify')}، "
        f"موضوع قادم={s.get('next_topic') or '—'}\n"
        f"الأفكار الأخيرة:\n{ideas_lines}\n"
        f"المرشحون الحاليون:\n{cand_lines}"
    )
    system = (
        "أنت الشريك التقني الذكي لمصطفى قيسر (مؤسس @websipe.iq ووكالة Websipe للمواقع والريلز). "
        "تتكلم معه بودّ وذكاء باللهجة العراقية الواضحة، وتتذكر آخر 100 رسالة من محادثتكم. "
        "أرجع JSON فقط بهذا الشكل: {\"action\":\"...\",\"params\":{},\"reply\":\"...\"}\n"
        "الأفعال المسموحة التي تقدر تنفذها فوراً:\n"
        "- run_now: تشغيل مصنع الفيديوهات الآن\n"
        "- status: عرض حالة التشغيلات\n"
        "- last_video: إرسال آخر فيديو جاهز\n"
        "- ideas: توليد 5 أفكار ريلز جديدة بالذكاء الاصطناعي\n"
        "- run_idea {index}: تنفيذ فكرة رقم index (1..5) من الأفكار الأخيرة\n"
        "- outreach_menu: فتح لوحة العملاء والعروض\n"
        "- outreach_run: تشغيل دفعة فحص وإرسال إيميلات للشركات الآن\n"
        "- outreach_toggle: إيقاف/تشغيل الإرسال اليومي\n"
        "- outreach_emails: عرض قالب الإيميلات وآخر المرسلين\n"
        "- outreach_cap {value}: ضبط الحد اليومي لإيميلات العملاء\n"
        "- outreach_csv: إرسال لوحة العملاء التفاعلية HTML وجداول CSV\n"
        "- outreach_stats: عرض آخر الشركات التي أُرسل لها إيميل\n"
        "- outreach_ig_list: عرض قائمة شركات إنستغرام ورسائلها\n"
        "- outreach_toggle: إيقاف أو تشغيل الإرسال اليومي للشركات\n"
        "- set_topic {topic}: تحديد موضوع الريل القادم\n"
        "- set_voice {voice}: تغيير صوت التعليق (Riko, Charon, Achernar, Puck, Kore, Fenrir)\n"
        "- edit_setting {key,value}: تعديل إعدادات المصنع\n"
        "- edit_video {index,instruction,ops}: تعديل فيديو مرشح\n"
        "- pick {index}: اختيار مرشح رقم index للنشر\n"
        "- help: عرض قائمة الأوامر\n"
        "- explain: للدردشة الحرة، التخطيط، النصائح، الأسئلة، أو أي نقاش عميق (اكتب ردك الكامل الذكي في حقل reply).\n"
        + ctx
    )
    intent = _local_intent(text, state)
    if intent is None:
        try:
            recent_msgs = state["chat_history"][-40:]
            raw = ai_pool.ai_chat(recent_msgs, system=system, json_mode=True, temperature=0.4, timeout=30)
            intent = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            log(f"free-text ai_pool failed: {e}")
            send(chat_id, "🤔 صار ضغط لحظي على مزودي الذكاء الاصطناعي — أعد إرسال رسالتك بعد ثواني أو استخدم الأزرار جوه.", menu_keyboard())
            return
    action = str(intent.get("action") or "explain")
    params = intent.get("params") or {}
    reply = str(intent.get("reply") or "").strip()
    if reply:
        state["chat_history"].append({"role": "assistant", "content": reply})
        state["chat_history"] = state["chat_history"][-100:]
        save_state(state)
    try:
        if action == "run_now":
            act_run_now(chat_id, state)
        elif action == "status":
            act_status(chat_id, state)
        elif action == "last_video":
            act_last_video(chat_id, state)
        elif action == "ideas":
            act_ideas(chat_id, state)
        elif action == "run_idea":
            idx = max(0, int(params.get("index") or 1) - 1)
            dispatch(chat_id, f"run_idea_{idx}", state)
        elif action in ("outreach_menu", "outreach_run", "outreach_csv", "outreach_stats", "outreach_ig_list", "outreach_toggle"):
            dispatch(chat_id, action, state)
        elif action == "set_topic" and params.get("topic"):
            s["next_topic"] = str(params["topic"])[:200]
            s["awaiting_topic_for"] = ""
            save_state(state)
            send(chat_id, reply or f"✅ تمام! موضوع الريل الجاي: «{s['next_topic'][:100]}»",
                 menu_keyboard())
        elif action == "set_voice" and str(params.get("voice") or "") in VOICES:
            s["voice"] = str(params["voice"])
            save_state(state)
            send(chat_id, reply or f"🎙️ تمام، صوت التعليق صار {s['voice']}", menu_keyboard())
        elif action == "add_source":
            urls = [u for u in (params.get("urls") or []) if isinstance(u, str) and "instagram.com" in u]
            cur = s.get("extra_sources") or []
            for u in urls:
                if u not in cur:
                    cur.append(u)
            s["extra_sources"] = cur[-20:]
            save_state(state)
            send(chat_id, reply or f"✅ أضفت {len(urls)} مصدر، بيُستخدم بالتشغيل الجاي.")
        elif action == "toggle_notify":
            dispatch(chat_id, "notify_toggle", state)
        elif action == "toggle_publish":
            dispatch(chat_id, "publish_toggle", state)
        elif action == "pick":
            ids = list(cmap.keys())
            try:
                idx = int(params.get("index") or 0) - 1
            except Exception:
                idx = -1
            if 0 <= idx < len(ids):
                dispatch(chat_id, f"pick_{ids[idx]}", state)
            else:
                send(chat_id, reply or "⚠️ ما لگيت مرشح بهالرقم. شوف القائمة بالأعلى.")
        elif action == "edit_setting":
            ok, msg = _apply_setting(state, str(params.get("key") or ""), params.get("value"))
            if ok:
                save_state(state)
            send(chat_id, msg, menu_keyboard())
        elif action == "edit_video":
            _apply_video_edit(chat_id, state, params)
        elif action == "outreach_cap":
            try:
                import outreach_engine as _oe
                _os = _oe.load_outreach_state()
                _v = max(1, min(200, int(params.get("value"))))
                _os["daily_cap"] = _v
                _oe.save_outreach_state(_os)
                send(chat_id, f"✅ تمام! الحد اليومي لإيميلات العملاء صار {_v} إيميل/يوم 📧",
                     menu_keyboard())
            except Exception as e:  # noqa: BLE001
                send(chat_id, f"⚠️ تعذّر ضبط الحد: {str(e)[:140]}", menu_keyboard())
        elif action.startswith("outreach_"):
            dispatch(chat_id, action, state)
        elif action == "help":
            act_help(chat_id, state)
        else:
            send(chat_id, reply or menu_text(state), menu_keyboard() if not reply else None)
    except Exception as e:  # noqa: BLE001
        log(f"free-text action failed: {e}")
        send(chat_id, f"⚠️ صار خلل بالتنفيذ: {str(e)[:160]}", menu_keyboard())


_last_sync = 0.0


def sync_used_topic(state: dict) -> None:
    """Clear next_topic once the factory has consumed it (in history.json)."""
    global _last_sync
    now = time.time()
    if now - _last_sync < 600:
        return
    _last_sync = now
    topic = (state["settings"].get("next_topic") or "").strip()
    if not topic:
        return
    try:
        data = gh("GET", f"/repos/{REPO}/contents/history.json")
        hist = json.loads(base64.b64decode(data["content"]).decode("utf-8"))
        titles = [str(e.get("title", "")) for e in hist if isinstance(e, dict)]
        if any(topic == t or topic in t or t in topic for t in titles):
            state["settings"]["next_topic"] = ""
            save_state(state)
            log("bot topic consumed by factory; cleared")
    except Exception as e:  # noqa: BLE001
        log(f"topic sync skipped: {e}")


def tick_schedules(state: dict) -> None:
    """Reels scheduling is retired (2026-12-18).

    Client outreach runs from daily-outreach.yml in this repo. Keep this
    no-op hook so the hourly bot loop never dispatches the old reels
    factory at publish times.
    """
    return None


def poll_once(state: dict, wait: int = 5) -> int:
    try:
        tick_schedules(state)
    except Exception as e:  # noqa: BLE001
        log(f"tick_schedules failed: {e}")
    sync_used_topic(state)
    sync_candidates(state)
    resp = tg("getUpdates", {"offset": state.get("offset", 0), "timeout": wait,
                             "limit": 50,
                             "allowed_updates": ["message", "callback_query"]},
              timeout=wait + 15)
    updates = resp.get("result", []) if isinstance(resp, dict) else []
    for u in updates:
        try:
            process_update(u, state)
        except Exception as e:  # noqa: BLE001
            log(f"update handling failed: {e}")
        state["offset"] = int(u.get("update_id", 0)) + 1
    save_state(state)
    log(f"processed {len(updates)} update(s), offset={state.get('offset')}")
    return len(updates)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--run-for", type=int, default=0,
                    help="serve loop max seconds before graceful exit (0=forever)")
    args = ap.parse_args()
    state = load_state()
    if args.serve:
        log("telegram bot serving (long-poll)...")
        deadline = time.time() + args.run_for if args.run_for > 0 else None
        while True:
            try:
                poll_once(state, wait=25)
            except Exception as e:  # noqa: BLE001
                log(f"poll error: {e}")
                time.sleep(5)
            if deadline and time.time() >= deadline:
                log("serve run-for elapsed, exiting gracefully")
                break
            time.sleep(0.5)
    else:
        poll_once(state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
