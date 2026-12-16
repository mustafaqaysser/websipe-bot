"""Websipe Automated Outreach Engine (24/7 Cloud + Telegram Control Panel).

- Finds up to 50 Gulf/Iraq companies daily (Serper), studies their website,
  writes a concise Arabic value pitch with your WhatsApp link, and:
  1. Auto-sends Emails via Resend (websipe@adeolearning.com).
  2. Builds organized CSV tables (`leads_instagram.csv` and `leads_whatsapp.csv`)
     with 1-click links & tailored short Arabic pitches for Mustafa to contact
     directly from Telegram.
- Resilient multi-model retry (gemini-3.5-flash -> gemini-2.5-flash -> gemini-2.5-pro)
  so it NEVER stops on AI overload.
"""
from __future__ import annotations

import csv
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

socket.setdefaulttimeout(10)

ROOT = Path(__file__).resolve().parent
STATE_PATH = ROOT / "outreach_state.json"
FOLLOWERS_DIR = ROOT / "followers_import"
IG_CSV = ROOT / "leads_instagram.csv"
WA_CSV = ROOT / "leads_whatsapp.csv"

DEFAULT_STATE = {
    "paused": False,
    "daily_cap": 50,
    "seen_domains": [],
    "sent_emails": [],
    "ig_queue": [],
    "wa_queue": [],
    "last_run": None,
    "last_summary": "",
}

QUERIES = [
    "عيادة اسنان دبي تواصل معنا",
    "شركة عقارات الرياض info@",
    "شركة سياحة وسفر الدوحة تواصل",
    "شركة تصميم داخلي الكويت",
    "مطعم فاخر ابوظبي تواصل معنا",
    "عيادة تجميل جدة info@",
    "شركة مقاولات الدمام تواصل",
    "شركة عقارات بغداد تواصل معنا",
    "مركز طبي مسقط info@",
    "شركة شحن ولوجستيات دبي تواصل",
]

BLOCKED_DOMAINS = (
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "wikipedia.org", "yellowpages", "yelp.com",
    "tripadvisor", "booking.com",
)


def load_outreach_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            for k, v in DEFAULT_STATE.items():
                data.setdefault(k, v if not isinstance(v, list) else list(v))
            return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_STATE))


def save_outreach_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    _export_csv_tables(state)


def _export_csv_tables(state: dict) -> None:
    """Write clean UTF-8-SIG (Excel/Arabic-friendly) CSV tables for IG & WhatsApp leads."""
    with IG_CSV.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Company", "Instagram Handle", "Profile URL", "Website", "Short Pitch (Arabic)", "Date"])
        for it in state.get("ig_queue", []):
            h = it.get("handle", "")
            w.writerow([
                it.get("company", h), f"@{h}", f"https://instagram.com/{h}",
                it.get("website", ""), it.get("pitch", ""), it.get("added_at", "")[:10],
            ])
    with WA_CSV.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["Company", "WhatsApp Number", "1-Click WhatsApp Link", "Website", "Short Pitch (Arabic)", "Date"])
        for it in state.get("wa_queue", []):
            num = it.get("phone", "")
            pitch = it.get("pitch", "")
            wa_url = f"https://wa.me/{num}?text={urllib.parse.quote(pitch)}" if num else ""
            w.writerow([
                it.get("company", ""), num, wa_url,
                it.get("website", ""), pitch, it.get("added_at", "")[:10],
            ])


def _http_json(url: str, payload: dict | None = None, headers: dict | None = None, timeout: int = 30) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": "WebsipeOutreach/2.0"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _fetch_text(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(200_000).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _extract_contacts(html: str) -> tuple[str | None, str | None, str | None]:
    # 1. Email
    email = None
    bad = re.compile(r"(example\.com|sentry|wixpress|wordpress|noreply|no-reply|\.png|\.jpg|\.webp)", re.I)
    for m in re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", html):
        if not bad.search(m):
            email = m.lower()
            break
    # 2. Instagram handle
    ig = None
    m_ig = re.search(r"https?://(?:www\.)?instagram\.com/([a-zA-Z0-9_.]+)", html, re.I)
    if m_ig and m_ig.group(1).lower() not in ("p", "reel", "explore", "accounts", "stories"):
        ig = m_ig.group(1)
    # 3. WhatsApp number (for Mustafa's manual table — NEVER auto-messaged!)
    wa = None
    m_wa = re.search(r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=)\+?(\d{9,15})", html, re.I)
    if m_wa:
        wa = m_wa.group(1)
    return email, ig, wa


def _clean_text(html: str) -> str:
    txt = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    txt = re.sub(r"<style[\s\S]*?</style>", " ", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()[:2000]


def _gemini_pitch(title: str, url: str, site_text: str, whatsapp_link: str, is_follower: bool = False) -> dict | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    follower_note = (
        "This business ALREADY follows our Instagram @websipe.iq — mention that warmly in line 1! "
        if is_follower else ""
    )
    prompt = (
        f"You are Mustafa, founder of Websipe (@websipe.iq), a web & digital agency. {follower_note}"
        f"Study this company and return ONLY valid JSON with keys: company_name, email_subject, email_body_html, short_pitch.\n\n"
        f"Company: {title}\nURL: {url}\nHas working site: {len(site_text) > 150}\nSite Text: {site_text}\n"
        f"My WhatsApp Contact Link: {whatsapp_link}\n\n"
        "RULES:\n"
        "- Clean, executive Modern Standard Arabic (الفصحى السلسة), max 4-5 short sentences. NEVER spammy.\n"
        "- Subject line: personal and curious using their company name (e.g. 'ملاحظة سريعة بخصوص موقع {company_name}') — NEVER put 'خصم' or '$' in the subject line so it lands in Primary Inbox.\n"
        "- Body: mention 1 real improvement spotted in their site, then offer our exclusive weekly slot for 3 companies: a $1,000-value upgrade/automation feature included free within their website/app build in exchange for featuring the project in our new portfolio.\n"
        "- End with a direct clickable link to my WhatsApp (" + whatsapp_link + ") OR inviting them to reply with a convenient time for a quick 5-minute call (NEVER say 'رد بكلمة تفاصيل').\n"
        "- Sign as: مصطفى — Websipe (@websipe.iq)."
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    for model_id in ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-flash-latest"):
        for attempt in range(3):
            try:
                res = _http_json(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}",
                    body, timeout=35,
                )
                raw = res["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(raw)
            except Exception as e:
                if any(c in str(e) for c in ("429", "500", "502", "503", "504")) and attempt < 2:
                    time.sleep(10 * (attempt + 1))
                    continue
                break
    return None


def _send_resend_email(to_email: str, subject: str, html_body: str) -> bool:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        print("[outreach] RESEND_API_KEY missing!", flush=True)
        return False
    payload = {
        "from": "Mustafa - Websipe <websipe@adeolearning.com>",
        "to": [to_email],
        "subject": subject,
        "html": html_body,
    }
    try:
        _http_json("https://api.resend.com/emails", payload, headers={"Authorization": f"Bearer {api_key}"})
        print(f"[outreach] EMAIL SENT -> {to_email}", flush=True)
        return True
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="ignore")[:250]
        print(f"[outreach] RESEND HTTP {e.code} for {to_email}: {err_body}", flush=True)
        return False
    except Exception as e:
        print(f"[outreach] RESEND ERR for {to_email}: {e}", flush=True)
        return False


def _notify_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id:
        try:
            bs = json.loads((ROOT / "bot_state.json").read_text(encoding="utf-8"))
            chat_id = str(bs.get("chat_id") or bs.get("owner_chat_id") or "").strip()
        except Exception:
            pass
    if not token or not chat_id:
        return
    try:
        _http_json(
            f"https://api.telegram.org/bot{token}/sendMessage",
            {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        )
    except Exception:
        pass


def _ddg_search(query: str, limit: int = 10) -> list[dict]:
    """Zero-API-key DuckDuckGo HTML fallback when SERPER_API_KEY is not set."""
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    html = _fetch_text(url, timeout=15)
    results = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>([^<]+)<', html):
        href, title = m.group(1), m.group(2).strip()
        if "uddg=" in href:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
            href = qs.get("uddg", [href])[0]
        if href.startswith("http"):
            results.append({"link": href, "title": title})
            if len(results) >= limit:
                break
    return results


def _gemini_batch_follower_pitches(handles: list[str], whatsapp_link: str) -> list[dict]:
    """Generate tailored short Arabic pitches for up to 15 follower handles in ONE fast Gemini call."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not handles:
        return []
    prompt = (
        "You are Mustafa, founder of Websipe (@websipe.iq). These Instagram business accounts ALREADY follow @websipe.iq:\n"
        + "\n".join(f"- @{h}" for h in handles)
        + f"\n\nMy WhatsApp link: {whatsapp_link}\n"
        "Return ONLY a JSON array of objects: [{\"handle\": \"...\", \"company_name\": \"...\", \"short_pitch\": \"...\"}].\n"
        "Each short_pitch must be 2-3 crisp sentences in Modern Standard Arabic mentioning they follow @websipe.iq, "
        "suggesting 1 specific way a modern website or motion-graphics reel would grow their clients, and ending with my WhatsApp link."
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    for model_id in ("gemini-3.5-flash", "gemini-3-flash-preview", "gemini-flash-latest"):
        try:
            res = _http_json(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}",
                body, timeout=30,
            )
            arr = json.loads(res["candidates"][0]["content"]["parts"][0]["text"])
            if isinstance(arr, list):
                return arr
        except Exception:
            continue
    return []


def process_followers_import(state: dict) -> int:
    """Reads official Instagram export (followers_1.json or .txt) in followers_import/."""
    if not FOLLOWERS_DIR.exists():
        return 0
    whatsapp_link = os.environ.get("WHATSAPP_LINK", "https://wa.me/9647738901404")
    existing = {x.get("handle") for x in state.get("ig_queue", [])}
    handles: list[str] = []

    for f in FOLLOWERS_DIR.iterdir():
        if f.suffix == ".json":
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("relationships_followers", [])
                for it in items:
                    for s in it.get("string_list_data", []):
                        h = (s.get("value") or "").strip().lstrip("@")
                        if h:
                            handles.append(h)
            except Exception:
                pass
        elif f.suffix in (".txt", ".csv"):
            for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
                h = line.split(",")[0].strip().lstrip("@")
                if h and not h.startswith("#"):
                    handles.append(h)

    biz_re = re.compile(r"(clinic|dental|realty|realestate|estate|studio|agency|cafe|coffee|restaurant|hotel|travel|tourism|tours|shop|store|medical|pharmacy|design|architect|interior|decor|furniture|motors|auto|jewelry|beauty|salon|spa|academy|institute|school|center|market|mall|brand|company|group|marketing|media|print|tech|soft|solutions|trading|logistics|shipping|flowers|bakery|sweets|optics|watches|perfume)", re.I)
    batch = [h for h in handles if h not in existing and biz_re.search(h)][:15]
    if not batch:
        return 0

    results = _gemini_batch_follower_pitches(batch, whatsapp_link)
    now_iso = datetime.now(timezone.utc).isoformat()
    added = 0
    if results:
        for item in results:
            h = str(item.get("handle") or "").strip().lstrip("@")
            pitch = str(item.get("short_pitch") or "").strip()
            if h and pitch and h not in existing:
                state["ig_queue"].append({
                    "handle": h,
                    "company": str(item.get("company_name") or h),
                    "website": "",
                    "pitch": pitch,
                    "added_at": now_iso,
                })
                existing.add(h)
                added += 1
    else:
        for h in batch:
            state["ig_queue"].append({
                "handle": h,
                "company": h,
                "website": "",
                "pitch": f"مرحباً فريق {h}، لاحظت متابعتكم لحسابنا @websipe.iq — نساعد الشركات على مضاعفة عملائها عبر مواقع حديثة وريلز موشن غرافيك احترافية. للتفاصيل تواصلوا معنا مباشرة: {whatsapp_link}",
                "added_at": now_iso,
            })
            existing.add(h)
            added += 1
    return added


def run_daily_outreach() -> dict:
    state = load_outreach_state()
    if state.get("paused"):
        _notify_telegram("⏸️ الإرسال اليومي للعملاء موقوف حالياً من لوحة التحكم.")
        return {"status": "paused"}

    serper_key = os.environ.get("SERPER_API_KEY", "").strip()
    whatsapp_link = os.environ.get("WHATSAPP_LINK", "https://wa.me/YOUR_NUMBER")
    cap = int(state.get("daily_cap", 50))
    sent_now = 0
    new_ig = 0
    new_wa = 0
    checked = 0
    existing_ig = {x.get("handle") for x in state.get("ig_queue", [])}
    existing_wa = {x.get("phone") for x in state.get("wa_queue", [])}

    day = datetime.now(timezone.utc).weekday()
    deadline = time.time() + 360  # hard 6-minute budget so job never hangs
    for i in range(5):
        if sent_now >= cap or time.time() > deadline:
            break
        q = QUERIES[(day * 2 + i) % len(QUERIES)]
        organic = []
        if serper_key:
            try:
                res = _http_json(
                    "https://google.serper.dev/search",
                    {"q": q, "gl": "ae", "hl": "ar", "num": 10},
                    headers={"X-API-KEY": serper_key},
                )
                organic = res.get("organic", [])
            except Exception:
                organic = []
        if not organic:
            organic = _ddg_search(q, limit=10)
        for item in organic:
                if sent_now >= cap:
                    break
                url = item.get("link", "")
                m = re.match(r"https?://(?:www\.)?([^/]+)", url)
                domain = m.group(1).lower() if m else ""
                if not domain or any(b in domain for b in BLOCKED_DOMAINS):
                    continue
                if domain in state["seen_domains"]:
                    continue
                state["seen_domains"].append(domain)
                checked += 1
                html = _fetch_text(url)
                snippet = str(item.get("snippet") or "")
                email, ig, wa = _extract_contacts(snippet + "\n" + html)
                if not email or not wa:
                    base_origin = f"https://{domain}"
                    for sub in ("/contact", "/contact-us", "/اتصل-بنا"):
                        c_html = _fetch_text(base_origin + sub, timeout=6)
                        if c_html:
                            e2, ig2, wa2 = _extract_contacts(c_html)
                            email = email or e2
                            ig = ig or ig2
                            wa = wa or wa2
                            if email and wa:
                                break
                if not (email or ig or wa):
                    continue
                comp_title = item.get("title", domain).split("|")[0].split("-")[0].strip() or domain
                pitch = _gemini_pitch(comp_title, url, _clean_text(html) or snippet, whatsapp_link)
                if not pitch:
                    # Zero-fail executive fallback pitch if Gemini is rate-limited
                    pitch = {
                        "company_name": comp_title,
                        "email_subject": f"ملاحظة سريعة بخصوص موقع {comp_title}",
                        "email_body_html": (
                            f"<div dir='rtl' style='font-family:Arial,sans-serif;line-height:1.8;font-size:15px'>"
                            f"<p>مرحباً فريق <b>{comp_title}</b>،</p>"
                            f"<p>راجعت موقعكم اليوم ولاحظت إمكانية تحسين تجربة الحجز وسرعة الموقع على الموبايل لمضاعفة طلبات العملاء.</p>"
                            f"<p>هذا الأسبوع نختار <b>3 شركات فقط</b> ونقدّم لها <b>ميزة تطويرية بقيمة 1,000$ مجاناً</b> ضمن باقة بناء أو تحديث الموقع والنظام مقابل عرض المشروع في معرض أعمالنا الجديد.</p>"
                            f"<p>للاطلاع على الفكرة خلال دقيقتين، تواصلوا معي مباشرة عبر واتساب: "
                            f"<a href='{whatsapp_link}'>{whatsapp_link}</a> أو ردّوا على هذا الإيميل بوقت مناسب لمكالمة سريعة من 5 دقائق.</p>"
                            f"<p>مع التحية،<br><b>مصطفى — Websipe (@websipe.iq)</b></p></div>"
                        ),
                        "short_pitch": (
                            f"مرحباً فريق {comp_title}، راجعت حضوركم الرقمي اليوم وعندي فكرة عملية لمضاعفة طلبات العملاء عبر تحديث الموقع والريلز — "
                            f"نقدّم هذا الأسبوع ميزة تطويرية بقيمة 1,000$ مجاناً لـ 3 شركات فقط. للتواصل السريع: {whatsapp_link}"
                        ),
                    }
                now_iso = datetime.now(timezone.utc).isoformat()
                comp = pitch.get("company_name", comp_title)
                short_p = pitch.get("short_pitch", "")

                if email and pitch.get("email_body_html"):
                    if _send_resend_email(email, pitch.get("email_subject", "فكرة لتطوير موقعكم الإلكتروني"), pitch["email_body_html"]):
                        sent_now += 1
                        state["sent_emails"].append({"company": comp, "email": email, "domain": domain, "sent_at": now_iso})
                        time.sleep(10)
                if ig and ig not in existing_ig and short_p:
                    state["ig_queue"].append({"handle": ig, "company": comp, "website": url, "pitch": short_p, "added_at": now_iso})
                    existing_ig.add(ig)
                    new_ig += 1
                if wa and wa not in existing_wa and short_p:
                    state["wa_queue"].append({"phone": wa, "company": comp, "website": url, "pitch": short_p, "added_at": now_iso})
                    existing_wa.add(wa)
                    new_wa += 1

    new_ig += process_followers_import(state)
    state["last_run"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    state["last_summary"] = f"فُحصت {checked} | إيميلات {sent_now} | انستا +{new_ig} | واتساب +{new_wa}"
    save_outreach_state(state)

    _notify_telegram(
        "📊 تقرير مصنع العملاء اليومي (Websipe)\n\n"
        f"🔍 شركات فُحصت اليوم: {checked}\n"
        f"📧 إيميلات أُرسلت تلقائياً: {sent_now}\n"
        f"📸 جدول شركات إنستغرام: {len(state['ig_queue'])} (+{new_ig} اليوم)\n"
        f"💬 جدول شركات واتساب: {len(state['wa_queue'])} (+{new_wa} اليوم)\n\n"
        "اضغط /outreach لتحميل الجداول (CSV) وعرض الرسائل الجاهزة 👇"
    )
    return {"checked": checked, "sent": sent_now, "new_ig": new_ig, "new_wa": new_wa}


if __name__ == "__main__":
    print(json.dumps(run_daily_outreach(), ensure_ascii=False))
