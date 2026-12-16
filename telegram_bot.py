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
from factory_lib import OUT, ROOT, get, http_json, log, read_json, write_json  # noqa: E402

STATE_PATH = ROOT / "bot_state.json"
GRAPH = "https://graph.facebook.com/v27.0"
VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede", "Leda", "Orus", "Zephyr"]
REPO = get("GITHUB_REPOSITORY") or "mustafaqaysser/websipe-autonomous-factory"
MODEL_URL = "https://pomf2.lain.la/f/c81j6z2y.mp4"  # V2 motion model preview

DEFAULT_STATE = {
    "offset": 0,
    "settings": {
        "auto_publish": True,
        "notify": True,
        "voice": "Charon",
        "next_topic": "",
        "awaiting_topic_for": "",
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


def tg_send_video(chat_id, path: Path, caption: str = "") -> bool:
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


def menu_keyboard() -> dict:
    rows = [
        [("🎬 آخر فيديو جاهز", "last_video"), ("🏭 شغّل المصنع الآن", "run_now")],
        [("📊 حالة التشغيلات", "status"), ("📅 جدول النشر", "schedule")],
        [("💡 أفكار ريلز", "ideas"), ("🎞️ سجل المنشورات", "history")],
        [("🎙️ صوت التعليق", "voice"), ("✍️ موضوع الريل الجاي", "topic")],
        [("💰 الباقات والأسعار", "prices"), ("🖼️ معرض الأعمال", "portfolio")],
        [("📱 حالة إنستغرام", "insta"), ("🔔 تنبيهات تيليغرام", "notify_toggle")],
        [("🚀 النشر التلقائي", "publish_toggle"), ("🆘 مساعدة", "help")],
    ]
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                for row in rows]}


def send(chat_id, text: str, keyboard: dict | None = None) -> None:
    payload: dict = {"chat_id": chat_id, "text": text,
                     "disable_web_page_preview": True}
    if keyboard:
        payload["reply_markup"] = keyboard
    try:
        tg("sendMessage", payload)
    except Exception as e:  # noqa: BLE001
        log(f"bot send failed: {e}")


def menu_text(state: dict) -> str:
    s = state["settings"]
    return (
        "🎬 بوت مصنع Websipe — مركز التحكم\n\n"
        "المصنع يولّد ريل + تعليق صوتي + نشر تلقائي مرتين باليوم، "
        "وبعد كل تشغيل يوصلك الفيديو هنا مباشرة 🎬\n\n"
        f"🚀 النشر التلقائي: {'شغّال ✅' if s['auto_publish'] else 'موقوف ⏸️'}\n"
        f"🔔 التنبيهات: {'شغّالة ✅' if s['notify'] else 'موقوفة ⏸️'}\n"
        f"🎙️ الصوت الحالي: {s['voice']}\n\n"
        "اختر وحدة من القائمة 👇"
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
             if str(a.get("name", "")).startswith("reel-") and not a.get("expired")]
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
    if path and tg_send_video(chat_id, path, "🎬 آخر ريل من مصنع Websipe"):
        send(chat_id, "✅ هذا آخر فيديو. تريد تولّد واحد جديد؟ اضغط «شغّل المصنع الآن» 🏭",
             menu_keyboard())
    else:
        send(chat_id, "⚠️ ما لگيت فيديو جاهز بعد. شغّل المصنع أولاً من زر «شغّل المصنع الآن» 🏭",
             menu_keyboard())


def act_run_now(chat_id, state: dict) -> None:
    try:
        gh("POST", f"/repos/{REPO}/actions/workflows/websipe-factory.yml/dispatches",
           {"ref": "main"})
        send(chat_id, "🏭 انطلق المصنع! توليد + تعليق + QA… "
                      "وبعدها يوصلك الفيديو هنا مباشرة 🎬", menu_keyboard())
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
    cur = state["settings"].get("voice", "Charon")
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
    send(chat_id, "📅 جدول المصنع التلقائي:\n"
                  "• يومياً 11:00 UTC (2:00 ظهراً بغداد)\n"
                  "• يومياً 17:00 UTC (8:00 مساءً بغداد)\n"
                  "ريلين باليوم، وبعد كل واحد يوصلك الفيديو هنا 🎬\n"
                  "وتگدر تشغّل المصنع بأي وقت من زر «شغّل المصنع الآن» 🏭",
         menu_keyboard())


def act_ideas(chat_id, state: dict) -> None:
    send(chat_id, "💡 أفكار ريلز جاهزة للتنفيذ:\n"
                  "١) «أكبر غلطة تخسرك زبائن بالإنستغرام»\n"
                  "٢) «قبل/بعد: فيديو عادي × موشن احترافي»\n"
                  "٣) «٣ ثواني تخلي الزبون يوقف»\n"
                  "٤) «عرض نهاية الأسبوع لمتجرك»\n"
                  "٥) «منو يسوي لك ريلز مثل هاي؟»\n\n"
                  "عجبك واحد؟ اكتبه بزر «موضوع الريل الجاي» ✍️",
         menu_keyboard())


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
                  "/help — هذه القائمة", menu_keyboard())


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
    "/topic": "topic", "/price": "prices", "/help": "help",
}


def dispatch(chat_id, key: str, state: dict) -> None:
    if key == "menu":
        send(chat_id, menu_text(state), menu_keyboard())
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
        dispatch(chat_id, "menu", state)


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


def poll_once(state: dict, wait: int = 5) -> int:
    sync_used_topic(state)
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
