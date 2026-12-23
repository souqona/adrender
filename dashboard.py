"""Owner-only Arabic dashboard. Login is a one-time link sent by the bot to the owner chat.
No credential value is ever stored, rendered or logged here."""
import html
import json
import logging
import os
from xml.sax.saxutils import escape as _xml_escape
import secrets
import time
from datetime import datetime, timedelta, timezone
from threading import Lock
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, Body, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

OWNER_ID = os.environ.get("DASH_OWNER_CHAT_ID", "636757699")
BASE_URL = os.environ.get("DASH_BASE_URL", "https://souqona-adrender-kx72.onrender.com")
CODE_TTL = 300
SESSION_TTL = 8 * 3600
REAUTH_TTL = 600
router = APIRouter()
_codes = {}      # code -> (expires, purpose)
_used_codes = {} # consumed code -> (sid, expires): short grace for duplicate submits
_sessions = {}   # sid -> {"exp", "reauth", "csrf"}
_audit = []      # newest last; no secret values ever
_attempts = []   # recent login attempt timestamps

CONNECTORS = [
    {"id": "telegram", "name": "بوت تيليجرام", "mode": "قراءة فقط", "state": "connected",
     "scopes": ["قراءة حالة الـ webhook", "قراءة عدد الرسائل المعلقة"],
     "note": "مربوط. لا يعرض التوكن أبداً."},
    {"id": "google", "name": "Google Workspace (Standard)", "mode": "قراءة فقط", "state": "available",
     "scopes": ["قراءة الأحداث في التقويم", "قراءة اسم الملفات في Drive"],
     "note": "يحتاج موافقتك في شاشة Google. التوكنات تنحفظ منفصلة ولا يشوفها النموذج."},
    {"id": "gemini", "name": "Gemini (الطبقة المجانية)", "mode": "استدعاء", "state": "available",
     "scopes": ["إرسال نص للنموذج وقراءة الرد"],
     "note": "مجاني ضمن الحدود. لا يتم تفعيل شي مدفوع."},
]
DEMO_ADS = [
    {"title": "ساعة رجالية فاخرة", "price": "199 ريال", "status": "تم التسليم", "when": "بيانات تجريبية"},
    {"title": "عطر عود ملكي", "price": "149 ريال", "status": "قيد التجهيز", "when": "بيانات تجريبية"},
    {"title": "سماعة لاسلكية", "price": "89 ريال", "status": "تم التسليم", "when": "بيانات تجريبية"},
]


def log_audit(action, detail=""):
    _audit.append({"t": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()) + " UTC", "action": action, "detail": detail[:120]})
    del _audit[:-200]


def issue_code(purpose="login"):
    now = time.time()
    for c in [k for k, v in _codes.items() if v[0] < now]:
        _codes.pop(c, None)
    code = secrets.token_urlsafe(24)
    _codes[code] = (now + CODE_TTL, purpose)
    log_audit("link_issued", purpose)
    return f"{BASE_URL}/dash/login?code={code}"


def _session(request):
    sid = request.cookies.get("dash_sid", "")
    s = _sessions.get(sid)
    if s and s["exp"] > time.time():
        return sid, s
    return None, None


def _page(body, title="لوحة التحكم"):
    return HTMLResponse(f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,Tahoma,sans-serif;background:#0d4b3e;color:#faf6ee;margin:0;padding:16px}}
.c{{max-width:760px;margin:0 auto}}.card{{background:#093629;border:1px solid #d4af37;border-radius:12px;padding:14px;margin:12px 0}}
h1,h2{{color:#d4af37;margin:6px 0}}button{{background:#d4af37;color:#093629;border:0;border-radius:8px;padding:10px 16px;font-weight:700;font-size:16px}}
button.d{{opacity:.5}}li{{margin:4px 0}}.tag{{display:inline-block;background:#d4af37;color:#093629;border-radius:6px;padding:0 8px;font-size:13px}}
a{{color:#d4af37}}table{{width:100%;border-collapse:collapse}}td{{padding:6px;border-bottom:1px solid #1d6b58}}</style></head>
<body><div class="c">{body}</div></body></html>""", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"})


@router.get("/dash/login", response_class=HTMLResponse)
def login_page(request: Request, code: str = ""):
    # Already signed in: any login link just opens the dashboard.
    _, s0 = _session(request)
    if s0:
        return RedirectResponse("/dash", status_code=303)
    # Read-only: shows a confirm button. The code is only consumed by the POST below.
    valid = code in _codes and _codes[code][0] > time.time()
    if not valid:
        return _page("<h1>الرابط غير صالح</h1><p>أرسل /dash للبوت وخذ رابط جديد.</p>")
    return _page(f"""<h1>دخول لوحة التحكم</h1><div class="card"><p>الرابط صالح لمدة 5 دقائق ويُستخدم مرة وحدة.</p>
<form method="post" action="/dash/login"><input type="hidden" name="code" value="{html.escape(code)}">
<button type="submit">تأكيد الدخول</button></form></div>""")


def _login_redirect(sid):
    resp = RedirectResponse("/dash", status_code=303)
    resp.set_cookie("dash_sid", sid, max_age=SESSION_TTL, httponly=True, secure=True, samesite="strict", path="/")
    return resp


@router.post("/dash/login")
def login_submit(request: Request, code: str = Form("")):
    now = time.time()
    # Already signed in: nothing to do.
    _, s0 = _session(request)
    if s0:
        return _login_redirect(request.cookies["dash_sid"])
    for c in [k for k, v in _used_codes.items() if v[1] <= now]:
        _used_codes.pop(c, None)
    item = _codes.pop(code, None)
    if not item and code in _used_codes:
        # Duplicate submit of a code consumed moments ago (mobile double-tap):
        # re-join the session it created instead of showing "expired".
        log_audit("login_duplicate_ok")
        return _login_redirect(_used_codes[code][0])
    _attempts.append(now)
    del _attempts[:-50]
    if not item or item[0] < now:
        log_audit("login_rejected")
        return _page("<h1>الرابط منتهي أو مستخدم</h1><p>أرسل /dash للبوت.</p>")
    sid = secrets.token_urlsafe(32)
    _sessions[sid] = {"exp": now + SESSION_TTL, "reauth": now, "csrf": secrets.token_urlsafe(16)}
    _used_codes[code] = (sid, now + 60)
    log_audit("login_ok", item[1])
    return _login_redirect(sid)


def _webhook_status(tg_token):
    if not tg_token:
        return "غير متاح"
    try:
        j = requests.get(f"https://api.telegram.org/bot{tg_token}/getWebhookInfo", timeout=8).json().get("result", {})
        err = "فيه خطأ" if j.get("last_error_date") else "بدون أخطاء"
        return f"معلّق: {j.get('pending_update_count', 0)} | {err}"
    except Exception:
        return "تعذر الاتصال"


def _render_providers_card(engine):
    if not engine or not engine.get("providers"):
        return ""
    items = []
    for p in engine["providers"]():
        badge = "مفعّل ✓" if p.get("configured") else "غير مفعّل"
        if p.get("configured") and not p.get("healthy"):
            badge = "تهدئة مؤقتة"
        m = p.get("models") or {}
        detail = f"سريع: {html.escape(m.get('fast',''))} | متوازن: {html.escape(m.get('balanced',''))} | عميق: {html.escape(m.get('deep',''))}"
        items.append(f'<li><b>{html.escape(p.get("label",""))}</b> <span class="tag">{badge}</span><br><small>{detail}</small></li>')
    return '<div class="card"><h2>مزوّدو الذكاء الاصطناعي</h2><ul>' + "".join(items) + '</ul><p><small>تقدر تفعّل أي مزوّد بإضافة مفتاحه في متغيرات البيئة على Render بدون تعديل الكود.</small></p></div>'


def _render_metrics_card(engine):
    if not engine or not engine.get("snapshot"):
        return ""
    snap = engine["snapshot"]()
    db = snap.get("db") or {}
    cache = snap.get("cache") or {}
    chat_m = (db.get("metrics") or {}).get("chat") or {}
    stream_m = (db.get("metrics") or {}).get("chat_stream") or {}
    stt_m = (db.get("metrics") or {}).get("transcribe") or {}
    avg_chat = chat_m.get("avg_ms") or stream_m.get("avg_ms") or 0
    return (
        f'<div class="card"><h2>الأداء والذاكرة (مباشر)</h2>'
        f'<p>الإصدار: <bdi>{html.escape(str(snap.get("version","2.0")))}</bdi> | المحادثات: <b>{db.get("conversations",0)}</b> | الرسائل: <b>{db.get("messages",0)}</b> | الحقائق المحفوظة: <b>{db.get("facts",0)}</b></p>'
        f'<p>الإعلانات المنفّذة: <b>{db.get("ads_rendered",0)}</b> | متوسط رد المحادثة: <b>{avg_chat} ms</b> | متوسط تفريغ الصوت: <b>{stt_m.get("avg_ms",0)} ms</b> | الكاش: <b>{cache.get("hits",0)}</b> إصابة</p></div>'
    )


def make_dashboard(tg_token, engine=None):
    def dash(request: Request):
        sid, s = _session(request)
        if not s:
            return _page("<h1>لوحة التحكم</h1><div class='card'><p>أرسل /dash للبوت في تيليجرام وافتح الرابط.</p></div>")
        fresh = time.time() - s["reauth"] < REAUTH_TTL
        conns = ""
        for c in CONNECTORS:
            state = "مربوط" if c["state"] == "connected" else "متاح"
            scopes = "".join(f"<li>{html.escape(x)}</li>" for x in c["scopes"])
            btn = ""
            if c["state"] != "connected":
                btn = (f'<form method="post" action="/dash/connect/{c["id"]}"><input type="hidden" name="csrf" value="{s["csrf"]}">'
                       f'<label><input type="checkbox" name="confirm" value="yes"> أوافق على الصلاحيات أعلاه</label><br>'
                       f'<button type="submit">{"طلب الربط" if fresh else "يحتاج تأكيد دخول جديد"}</button></form>')
            conns += (f'<div class="card"><b>{html.escape(c["name"])}</b> <span class="tag">{state}</span> '
                      f'<span class="tag">{html.escape(c["mode"])}</span><ul>{scopes}</ul>'
                      f'<p>{html.escape(c["note"])}</p>{btn}</div>')
        real_ads = []
        if engine and engine.get("db"):
            try:
                real_ads = engine["db"].recent_ads(limit=8)
            except Exception:
                real_ads = []
        if real_ads:
            ads_title = "آخر الإعلانات (سجل فعلي)"
            rows = "".join(
                f"<tr><td>{html.escape(a['title'])}</td><td>{html.escape(a['price'])}</td><td>{html.escape(a['status'])}</td><td>{html.escape(a['when'])}</td></tr>"
                for a in real_ads
            )
        else:
            ads_title = "آخر الإعلانات (بيانات تجريبية)"
            rows = "".join(
                f"<tr><td>{html.escape(a['title'])}</td><td>{html.escape(a['price'])}</td><td>{html.escape(a['status'])}</td></tr>"
                for a in DEMO_ADS
            )
        aud = "".join(f"<li>{html.escape(a['t'])} - {html.escape(a['action'])} {html.escape(a['detail'])}</li>" for a in reversed(_audit[-15:]))
        log_audit("dashboard_view")
        chat_cta = ""
        if engine:
            gh_state = "مصرّح به (GITHUB_TOKEN)" if (engine.get("github_auth") and engine["github_auth"]()) else "عام فقط (أضف GITHUB_TOKEN للخاص)"
            mcp_cnt = len(engine["mcp_list"]()) if engine.get("mcp_list") else 0
            chat_cta = (
                '<div class="card"><h2>الوكيل الذكي (ويب + GitHub + MCP + صوت)</h2>'
                '<p>يبحث في الويب تلقائياً، يقرأ روابط المواقع، يفحص GitHub والمصادر المفتوحة (ويكيبيديا وarXiv)، ويستدعي أدوات MCP المتصلة بدون أوامر خاصة.</p>'
                f'<p>GitHub: <b>{gh_state}</b> | خوادم MCP المسجّلة: <b>{mcp_cnt}</b></p>'
                '<p><a href="/dash/chat"><button type="button">فتح الوكيل الذكي ←</button></a> '
                '<a href="/dash/mcp"><button type="button" style="background:#093629;color:#d4af37;border:1px solid #d4af37">إدارة MCP</button></a></p></div>'
            )
        return _page(f"""<h1>استوديو سوقنا الذكي</h1>
<div class="card"><h2>الحالة</h2><p>المحرك: يعمل</p><p>تيليجرام: {html.escape(_webhook_status(tg_token))}</p>
<p>تأكيد الدخول الأخير: {"ساري" if fresh else "منتهي (للإجراءات الحساسة أرسل /dash)"}</p></div>
{chat_cta}
{_render_metrics_card(engine)}
{_render_providers_card(engine)}
<div class="card"><h2>{ads_title}</h2><table>{rows}</table></div>
<h2>الموصّلات</h2>{conns}
{call_card(s, fresh)}
<div class="card"><h2>خزانة كلمات المرور</h2><p>نستخدم مدير كلمات مرور معروف، لا خزانة مخصصة. الأسرار ما تظهر هنا ولا يشوفها النموذج.</p>
<p><a href="https://instinct.com/session/vault">فتح مدير كلمات المرور</a></p></div>
<div class="card"><h2>سجل العمليات</h2><ul>{aud}</ul><p>السجل ما يحتوي أي قيمة سرية.</p></div>""")
    return dash


def make_connect():
    def connect(connector_id: str, request: Request, csrf: str = Form(""), confirm: str = Form("")):
        sid, s = _session(request)
        if not s or not secrets.compare_digest(csrf or "x", s["csrf"]):
            return _page("<h1>غير مصرح</h1>")
        if time.time() - s["reauth"] >= REAUTH_TTL:
            log_audit("connect_blocked_reauth", connector_id)
            return _page("<h1>يحتاج تأكيد دخول جديد</h1><p>أرسل /dash للبوت وافتح الرابط الجديد، ثم عيد الطلب.</p>")
        if confirm != "yes" or connector_id not in {c["id"] for c in CONNECTORS}:
            return _page("<h1>لازم توافق على الصلاحيات</h1><p><a href='/dash'>رجوع</a></p>")
        log_audit("connect_requested", connector_id)
        return _page("<h1>تم تسجيل الطلب</h1><p>الربط الفعلي يحتاج موافقتك في شاشة Google ولم يبدأ بعد.</p><p><a href='/dash'>رجوع</a></p>")
    return connect


# ---- Owner-only test call (Twilio trial). Destination is fixed by env; nothing else can be dialed. ----
_call_times = []
_call_lock = Lock()
_CALL_TZ = timezone(timedelta(hours=3), "Saudi Arabia")
_VOICE_PATH = "/voice/instructions/"
_VOICE_TTL = 600
_voice_scripts = {}
_call_log = logging.getLogger("uvicorn.error")


class _HideVoiceAccess(logging.Filter):
    def filter(self, record):
        # Uvicorn's access record includes the path; never log the capability URL.
        return not (isinstance(record.args, tuple) and len(record.args) >= 3
                    and str(record.args[2]).startswith(_VOICE_PATH))


def _voice_url(token):
    base = urlsplit(BASE_URL)
    if base.scheme != "https" or not base.hostname or base.username or base.password:
        return None
    return f"https://{base.netloc}{_VOICE_PATH}{token}"


def voice_instructions(token: str):
    headers = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer"}
    if len(token) != 43:
        return Response(status_code=404, headers=headers)
    with _call_lock:
        item = _voice_scripts.get(token)
        if not item or item[0] <= time.time():
            _voice_scripts.pop(token, None)
            return Response(status_code=404, headers=headers)
        script = item[1]
    return Response(script, media_type="application/xml", headers=headers)


def _provider_failure(response):
    # Keep only fixed categories and a numeric code: upstream detail may contain PII.
    try:
        result = response.json()
    except ValueError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    code = str(result.get("code", ""))
    code = code if code.isascii() and code.isdigit() and len(code) <= 8 else "unknown"
    detail = str(result.get("message", "")).lower()
    if "disallowed parameter" in detail or "limited parameter access" in detail:
        reason = "trial_parameter_restriction"
    elif response.status_code in (401, 403):
        reason = "authentication_or_permission"
    elif "geographic" in detail or "geo permission" in detail or "permission to call" in detail:
        reason = "destination_permission"
    elif "verified" in detail or "caller id" in detail:
        reason = "number_verification_or_caller_id"
    else:
        reason = "unspecified_provider_rejection"
    return code, reason


def _call_cfg():
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    key = os.environ.get("TWILIO_CALL_KEY_SID", "")
    secret = os.environ.get("TWILIO_CALL_KEY_SECRET", "")
    frm = os.environ.get("TWILIO_FROM", "")
    to = os.environ.get("CALL_TARGET", "")
    return (sid, key, secret, frm, to) if all((sid, key, secret, frm, to)) else None


def _mask(num):
    return ("*" * max(0, len(num) - 4)) + num[-4:]


def make_call():
    def call(request: Request, csrf: str = Form(""), confirm: str = Form(""), message: str = Form("")):
        sid_, s = _session(request)
        if not s or not secrets.compare_digest(csrf or "x", s["csrf"]):
            return _page("<h1>غير مصرح</h1>")
        if time.time() - s["reauth"] >= REAUTH_TTL:
            log_audit("call_blocked_reauth")
            return _page("<h1>يحتاج تأكيد دخول جديد</h1><p>أرسل /dash للبوت وافتح الرابط الجديد ثم عيد الطلب.</p>")
        if confirm != "yes":
            return _page("<h1>لازم تأكد الموافقة على المكالمة</h1><p><a href='/dash'>رجوع</a></p>")
        cfg = _call_cfg()
        if not cfg:
            log_audit("call_blocked_not_configured")
            return _page("<h1>خدمة الاتصال غير مفعّلة</h1><p><a href='/dash'>رجوع</a></p>")
        if not 9 <= datetime.now(_CALL_TZ).hour < 22:
            log_audit("call_blocked_hours")
            return _page("<h1>الاتصال متاح من 9 صباحًا إلى 10 مساءً بتوقيت السعودية</h1><p><a href='/dash'>رجوع</a></p>")
        token = secrets.token_urlsafe(32)
        instructions_url = _voice_url(token)
        if not instructions_url:
            log_audit("call_blocked_bad_webhook_origin")
            return _page("<h1>رابط تعليمات المكالمة غير متاح</h1>")
        text = " ".join((message or "").split())[:200] or "هذه مكالمة تجريبية من مساعدك."
        # Remove characters XML 1.0 cannot represent before escaping user text.
        text = "".join(c for c in text if 0x20 <= ord(c) <= 0xD7FF or 0xE000 <= ord(c) <= 0xFFFD or ord(c) >= 0x10000)
        twiml = '<Response><Say voice="Polly.Hala-Neural" language="ar-AE">' + _xml_escape(text) + "</Say></Response>"
        now = time.time()
        with _call_lock:
            _call_times[:] = [t for t in _call_times if now - t < 86400]
            for expired, _ in tuple(_voice_scripts.items()):
                if _voice_scripts[expired][0] <= now:
                    _voice_scripts.pop(expired, None)
            if len(_call_times) >= 3:
                log_audit("call_blocked_daily_limit")
                return _page("<h1>وصلت الحد اليومي (3 محاولات اتصال)</h1><p><a href='/dash'>رجوع</a></p>")
            # Reserve the attempt before sending; a timeout does not prove a call failed.
            _call_times.append(now)
            _voice_scripts[token] = (now + _VOICE_TTL, twiml)
        sid, key, secret, frm, to = cfg
        try:
            r = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", auth=(key, secret),
                              data={"To": to, "From": frm, "Url": instructions_url}, timeout=20, allow_redirects=False)
        except requests.RequestException:
            log_audit("call_status_unknown", "transport")
            _call_log.warning("studio_voice_call outcome=unknown reason=transport")
            return _page("<h1>ما قدرنا نتأكد من حالة الطلب</h1><p>انتظر شوي قبل ما تجرب مرة ثانية.</p><p><a href='/dash'>رجوع</a></p>")
        if r.status_code not in (200, 201):
            if 400 <= r.status_code < 500:
                with _call_lock:
                    _voice_scripts.pop(token, None)
            code, reason = _provider_failure(r)
            log_audit("call_rejected", f"http {r.status_code} code {code} {reason}")
            _call_log.warning("studio_voice_call outcome=rejected http=%s code=%s reason=%s", r.status_code, code, reason)
            return _page(f"<h1>رفضت الخدمة المكالمة</h1><p>حالة Twilio: <bdi>HTTP {r.status_code}</bdi> | رمز الخطأ: <bdi>{code}</bdi></p><p><a href='/dash'>رجوع</a></p>")
        log_audit("call_requested", f"to {_mask(to)} http {r.status_code}")
        _call_log.info("studio_voice_call outcome=requested http=%s", r.status_code)
        return _page("<h1>تم إرسال طلب المكالمة</h1><p>Twilio قبل الطلب. هذا ما يؤكد أن الجوال رن أو أن المكالمة تمت.</p><p><a href='/dash'>رجوع</a></p>")
    return call


def call_card(s, fresh):
    cfg = _call_cfg()
    if not cfg:
        return '<div class="card"><h2>اتصال تجريبي</h2><p>غير مفعّل بعد (يحتاج حساب Twilio التجريبي).</p></div>'
    btn = "اتصل بي الآن" if fresh else "يحتاج تأكيد دخول جديد"
    return (f'<div class="card"><h2>اتصال تجريبي</h2><p>يتصل فقط على رقمك المنتهي بـ <bdi dir="ltr">{cfg[4][-4:]}</bdi>. حتى 3 محاولات كل 24 ساعة. من 9 صباحًا إلى 10 مساءً بتوقيت السعودية. حساب تجريبي: تسبقها رسالة Twilio.</p>'
            f'<form method="post" action="/dash/call"><input type="hidden" name="csrf" value="{s["csrf"]}">'
            f'<input name="message" maxlength="200" placeholder="نص الرسالة (اختياري)" style="width:100%;box-sizing:border-box;padding:8px;margin:6px 0"><br>'
            f'<label><input type="checkbox" name="confirm" value="yes" required> أوافق على إجراء هذه المكالمة الآن</label><br>'
            f'<button type="submit">{btn}</button></form></div>')


def _dash_auth_json(request: Request, check_csrf=True):
    sid, s = _session(request)
    if not s:
        return None, JSONResponse({"error": "unauthorized"}, status_code=401)
    if check_csrf:
        hdr = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(hdr or "x", s["csrf"]):
            return None, JSONResponse({"error": "bad csrf"}, status_code=403)
    return s, None


def _chat_page_html(csrf_token, providers_list, has_stt=True):
    prov_opts = ['<option value="">تلقائي (الأفضل)</option>']
    for p in providers_list:
        if p.get("configured"):
            prov_opts.append(f'<option value="{html.escape(p["id"])}">{html.escape(p["label"])}</option>')
    opts_html = "".join(prov_opts)
    stt_disabled = "" if has_stt else " disabled title='يتطلب GROQ_API_KEY'"
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>مساعد سوقنا الذكي</title>
<style>
:root{{--bg:#082e26;--panel:#0d4b3e;--panel2:#06241d;--gold:#d4af37;--ivory:#faf6ee;--muted:#b9cdc7;--user:#145c4c;--err:#ffb4b4}}
*{{box-sizing:border-box}}
body{{margin:0;font-family:system-ui,-apple-system,Tahoma,sans-serif;background:var(--bg);color:var(--ivory);display:flex;flex-direction:column;height:100dvh}}
header{{background:var(--panel2);border-bottom:1px solid rgba(212,175,55,.4);padding:10px 14px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between}}
.brand{{display:flex;align-items:center;gap:10px;font-weight:700;color:var(--gold);font-size:17px}}
.brand a{{color:var(--muted);text-decoration:none;font-size:14px;font-weight:400}}
.controls{{display:flex;flex-wrap:wrap;gap:6px;align-items:center}}
select,button.ctrl{{background:var(--panel);color:var(--ivory);border:1px solid rgba(212,175,55,.5);border-radius:8px;padding:6px 10px;font-size:13px;cursor:pointer}}
button.ctrl.active{{background:var(--gold);color:var(--panel2);font-weight:700}}
main{{flex:1;overflow-y:auto;padding:14px;max-width:860px;width:100%;margin:0 auto;display:flex;flex-direction:column;gap:10px}}
.msg{{max-width:86%;padding:10px 14px;border-radius:14px;line-height:1.6;white-space:pre-wrap;word-wrap:break-word;font-size:15px}}
.msg.user{{align-self:flex-start;background:var(--user);border:1px solid rgba(212,175,55,.25)}}
.msg.assistant{{align-self:flex-end;background:var(--panel2);border:1px solid rgba(212,175,55,.35)}}
.meta{{font-size:11px;color:var(--muted);margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}}
.meta button{{background:transparent;color:var(--gold);border:1px solid rgba(212,175,55,.4);border-radius:6px;padding:2px 8px;font-size:11px;cursor:pointer}}
.sources{{margin-top:6px;display:flex;flex-wrap:wrap;gap:6px}}
.sources a{{font-size:11px;color:var(--gold);background:rgba(212,175,55,.1);border:1px solid rgba(212,175,55,.35);border-radius:6px;padding:2px 8px;text-decoration:none;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.empty{{text-align:center;color:var(--muted);margin:auto 0;padding:20px}}
.chips{{display:flex;flex-wrap:wrap;gap:8px;justify-content:center;margin-top:12px}}
.chip{{background:var(--panel);color:var(--ivory);border:1px solid rgba(212,175,55,.4);border-radius:20px;padding:7px 14px;font-size:13px;cursor:pointer}}
footer{{background:var(--panel2);border-top:1px solid rgba(212,175,55,.35);padding:10px 14px}}
.composer{{max-width:860px;margin:0 auto;display:flex;gap:8px;align-items:flex-end}}
textarea{{flex:1;min-height:44px;max-height:140px;resize:none;border-radius:12px;border:1px solid rgba(212,175,55,.5);background:var(--panel);color:var(--ivory);padding:10px 12px;font-size:15px;font-family:inherit;outline:none}}
button.send{{background:var(--gold);color:var(--panel2);border:0;border-radius:12px;padding:10px 16px;font-weight:700;font-size:15px;cursor:pointer;height:44px}}
button.icon{{background:var(--panel);color:var(--ivory);border:1px solid rgba(212,175,55,.45);border-radius:12px;padding:0 12px;font-size:16px;cursor:pointer;height:44px}}
button.icon.rec{{background:#a93226;border-color:#ff7961}}
button:disabled{{opacity:.5;cursor:not-allowed}}
.status{{max-width:860px;margin:4px auto 0;font-size:12px;color:var(--muted);min-height:16px}}
.panel{{position:fixed;inset:0;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;padding:16px;z-index:20}}
.panel.open{{display:flex}}
.pbox{{background:var(--panel2);border:1px solid var(--gold);border-radius:14px;padding:16px;max-width:480px;width:100%;max-height:80vh;overflow:auto}}
.pbox h3{{margin:0 0 10px;color:var(--gold)}}
</style></head>
<body>
<header>
  <div class="brand"><span>وكيل سوقنا الذكي</span><a href="/dash">← لوحة التحكم</a><a href="/dash/mcp">MCP</a></div>
  <div class="controls">
    <select id="mode" aria-label="الوضع">
      <option value="fast">سريع</option>
      <option value="balanced" selected>متوازن</option>
      <option value="deep">عميق</option>
    </select>
    <select id="provider" aria-label="المزوّد">{opts_html}</select>
    <button class="ctrl" id="autoVoice" type="button">رد صوتي: إيقاف</button>
    <button class="ctrl" id="memBtn" type="button">الذاكرة</button>
    <button class="ctrl" id="newBtn" type="button">جديد</button>
  </div>
</header>
<main id="chat">
  <div class="empty" id="empty">
    <h2 style="color:var(--gold);margin:0 0 6px">هلا بك! اسألني مباشرة بدون أوامر</h2>
    <p style="margin:0">أبحث تلقائياً في الويب، أفتح روابط المواقع، أفحص GitHub والمصادر المفتوحة (ويكيبيديا وarXiv)، وأستخدم خوادم MCP المتصلة.</p>
    <div class="chips">
      <button class="chip" type="button" data-q="وش آخر التحديثات في مستودع souqona/adrender على GitHub؟">فحص GitHub</button>
      <button class="chip" type="button" data-q="وش آخر أخبار الذكاء الاصطناعي اليوم مع المصادر؟">بحث تلقائي في الويب</button>
      <button class="chip" type="button" data-q="وش أحدث الأبحاث المفتوحة عن نماذج الصوت العربية في arXiv؟">أبحاث arXiv</button>
      <button class="chip" type="button" data-q="كم التاريخ الهجري والوقت الآن؟">التاريخ الهجري والوقت</button>
    </div>
  </div>
</main>
<footer>
  <div class="composer">
    <button class="icon" id="micBtn" type="button" title="تسجيل صوتي"{stt_disabled}>🎙️</button>
    <input type="file" id="audioFile" accept="audio/*" hidden>
    <button class="icon" id="upBtn" type="button" title="رفع ملف صوتي"{stt_disabled}>📎</button>
    <textarea id="input" rows="1" placeholder="اكتب رسالتك هنا... (Shift+Enter لسطر جديد)"></textarea>
    <button class="send" id="sendBtn" type="button">إرسال</button>
  </div>
  <div class="status" id="status"></div>
</footer>
<div class="panel" id="memPanel">
  <div class="pbox">
    <h3>الذاكرة المحفوظة</h3>
    <ul id="factsList"></ul>
    <p style="font-size:12px;color:var(--muted)">تقدر تحفظ معلومة بقول: «تذكر إني ...»</p>
    <div style="display:flex;gap:8px;justify-content:flex-end">
      <button class="ctrl" id="clearFacts" type="button">مسح الذاكرة</button>
      <button class="ctrl active" id="closeMem" type="button">إغلاق</button>
    </div>
  </div>
</div>
<script>
const CSRF = {json.dumps(csrf_token)};
const chatEl = document.getElementById('chat');
const inputEl = document.getElementById('input');
const statusEl = document.getElementById('status');
const sendBtn = document.getElementById('sendBtn');
const modeEl = document.getElementById('mode');
const provEl = document.getElementById('provider');
const autoVoiceBtn = document.getElementById('autoVoice');
let autoVoice = false, busy = false, recorder = null, chunks = [];

function hideEmpty() {{ const e = document.getElementById('empty'); if (e) e.remove(); }}
function addMsg(role, text, metaText) {{
  hideEmpty();
  const box = document.createElement('div');
  box.className = 'msg ' + role;
  const body = document.createElement('div');
  body.textContent = text;
  box.appendChild(body);
  let meta = null;
  if (role === 'assistant') {{
    meta = document.createElement('div');
    meta.className = 'meta';
    const info = document.createElement('span');
    info.textContent = metaText || '';
    const play = document.createElement('button');
    play.type = 'button';
    play.textContent = '🔊 استماع';
    play.onclick = () => speakText(body.textContent, play);
    meta.appendChild(info);
    meta.appendChild(play);
    const srcs = document.createElement('div');
    srcs.className = 'sources';
    box.appendChild(srcs);
    box.appendChild(meta);
    meta._info = info;
    meta._srcs = srcs;
  }}
  chatEl.appendChild(box);
  chatEl.scrollTop = chatEl.scrollHeight;
  return {{ box, body, meta }};
}}

function renderSources(container, list) {{
  if (!container || !Array.isArray(list) || !list.length) return;
  container.innerHTML = '';
  list.slice(0, 6).forEach(s => {{
    if (!s || typeof s.url !== 'string' || !/^https?:\\/\\//i.test(s.url)) return;
    const a = document.createElement('a');
    a.href = s.url;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    a.textContent = s.title || s.url;
    container.appendChild(a);
  }});
}}

async function loadHistory() {{
  try {{
    const r = await fetch('/dash/api/history');
    if (!r.ok) return;
    const d = await r.json();
    (d.history || []).forEach(m => {{
      const info = m.model ? (m.model + (m.latency_ms ? ' · ' + m.latency_ms + 'ms' : '')) : '';
      addMsg(m.role === 'user' ? 'user' : 'assistant', m.content, info);
    }});
  }} catch (_) {{}}
}}

async function speakText(text, btn) {{
  if (!text || !text.trim()) return;
  if (btn) btn.disabled = true;
  statusEl.textContent = 'جارٍ تجهيز الصوت...';
  try {{
    const r = await fetch('/dash/api/tts', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
      body: JSON.stringify({{ text: text.slice(0, 450) }}),
    }});
    if (!r.ok) throw new Error('tts');
    const blob = await r.blob();
    const url = URL.createObjectURL(blob);
    const a = new Audio(url);
    a.onended = () => URL.revokeObjectURL(url);
    await a.play();
    statusEl.textContent = '';
  }} catch (_) {{
    statusEl.textContent = 'تعذر تشغيل الصوت حالياً.';
  }} finally {{
    if (btn) btn.disabled = false;
  }}
}}

async function sendText(rawText) {{
  const text = (rawText ?? inputEl.value).trim();
  if (!text || busy) return;
  busy = true; sendBtn.disabled = true;
  inputEl.value = ''; inputEl.style.height = '44px';
  addMsg('user', text);
  const a = addMsg('assistant', '...');
  statusEl.textContent = 'يفكّر...';
  let full = '';
  try {{
    const r = await fetch('/dash/api/chat/stream', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
      body: JSON.stringify({{ text, mode: modeEl.value, provider: provEl.value }}),
    }});
    if (!r.ok || !r.body) throw new Error('http ' + r.status);
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {{
      const {{ done, value }} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {{ stream: true }});
      const parts = buf.split('\\n\\n');
      buf = parts.pop() || '';
      for (const p of parts) {{
        const line = p.trim();
        if (!line.startsWith('data:')) continue;
        let ev;
        try {{ ev = JSON.parse(line.slice(5).trim()); }} catch (_) {{ continue; }}
        if (ev.type === 'status' && ev.text) {{
          statusEl.textContent = ev.text;
        }} else if (ev.type === 'delta' && ev.text) {{
          full += ev.text;
          a.body.textContent = full;
          chatEl.scrollTop = chatEl.scrollHeight;
        }} else if (ev.type === 'meta') {{
          if (Array.isArray(ev.tools_used) && ev.tools_used.length) statusEl.textContent = 'أدوات: ' + ev.tools_used.join('، ');
          if (ev.sources && a.meta) renderSources(a.meta._srcs, ev.sources);
        }} else if (ev.type === 'done') {{
          if (!full && ev.reply) {{ full = ev.reply; a.body.textContent = full; }}
          if (ev.sources && a.meta) renderSources(a.meta._srcs, ev.sources);
          const used = Array.isArray(ev.tools_used) && ev.tools_used.length ? ev.tools_used.join(', ') : ((ev.tool && ev.tool !== 'none') ? ev.tool : '');
          const tags = [ev.provider, ev.model, used, ev.latency_ms ? (ev.latency_ms + 'ms') : ''].filter(Boolean);
          if (a.meta && a.meta._info) a.meta._info.textContent = tags.join(' · ');
        }} else if (ev.type === 'error') {{
          a.body.textContent = ev.message || 'تعذر الاتصال بالنموذج.';
        }}
      }}
    }}
    statusEl.textContent = '';
    if (autoVoice && full) speakText(full);
  }} catch (_) {{
    a.body.textContent = 'تعذر الحصول على رد الآن. جرّب مرة ثانية.';
    statusEl.textContent = '';
  }} finally {{
    busy = false; sendBtn.disabled = false; inputEl.focus();
  }}
}}

async function transcribeBlob(blob, name) {{
  statusEl.textContent = 'جارٍ فهم الصوت...';
  const fd = new FormData();
  fd.append('file', blob, name || 'voice.webm');
  try {{
    const r = await fetch('/dash/api/transcribe', {{
      method: 'POST', headers: {{ 'X-CSRF-Token': CSRF }}, body: fd,
    }});
    if (!r.ok) throw new Error('stt');
    const d = await r.json();
    if (d.text) {{
      statusEl.textContent = '';
      sendText(d.text);
    }} else {{
      statusEl.textContent = 'ما قدرت ألتقط كلام واضح.';
    }}
  }} catch (_) {{
    statusEl.textContent = 'تفريغ الصوت غير متاح حالياً.';
  }}
}}

document.getElementById('micBtn').onclick = async () => {{
  const btn = document.getElementById('micBtn');
  if (recorder && recorder.state === 'recording') {{
    recorder.stop(); btn.classList.remove('rec'); return;
  }}
  if (!navigator.mediaDevices || !window.MediaRecorder) {{
    document.getElementById('audioFile').click(); return;
  }}
  try {{
    const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
    chunks = [];
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = e => {{ if (e.data.size) chunks.push(e.data); }};
    recorder.onstop = () => {{
      stream.getTracks().forEach(t => t.stop());
      const blob = new Blob(chunks, {{ type: recorder.mimeType || 'audio/webm' }});
      transcribeBlob(blob, 'mic.webm');
    }};
    recorder.start();
    btn.classList.add('rec');
    statusEl.textContent = 'جارٍ التسجيل... اضغط الميكروفون للإرسال';
  }} catch (_) {{
    statusEl.textContent = 'تعذر فتح الميكروفون. تقدر ترفع ملف صوتي.';
  }}
}};

document.getElementById('upBtn').onclick = () => document.getElementById('audioFile').click();
document.getElementById('audioFile').onchange = e => {{
  const f = e.target.files[0];
  if (f) transcribeBlob(f, f.name);
  e.target.value = '';
}};

autoVoiceBtn.onclick = () => {{
  autoVoice = !autoVoice;
  autoVoiceBtn.classList.toggle('active', autoVoice);
  autoVoiceBtn.textContent = 'رد صوتي: ' + (autoVoice ? 'تلقائي' : 'إيقاف');
}};

document.getElementById('newBtn').onclick = async () => {{
  await fetch('/dash/api/clear', {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
    body: JSON.stringify({{ clear_facts: false }}),
  }});
  chatEl.innerHTML = '';
  addMsg('assistant', 'بدأنا محادثة جديدة. وش تبي نشتغل عليه؟');
}};

document.getElementById('memBtn').onclick = async () => {{
  const r = await fetch('/dash/api/history');
  const d = r.ok ? await r.json() : {{ facts: [] }};
  const ul = document.getElementById('factsList');
  ul.innerHTML = '';
  const facts = d.facts || [];
  if (!facts.length) {{
    const li = document.createElement('li'); li.textContent = 'لا توجد حقائق محفوظة حالياً.'; ul.appendChild(li);
  }} else {{
    facts.forEach(f => {{ const li = document.createElement('li'); li.textContent = f; ul.appendChild(li); }});
  }}
  document.getElementById('memPanel').classList.add('open');
}};
document.getElementById('closeMem').onclick = () => document.getElementById('memPanel').classList.remove('open');
document.getElementById('clearFacts').onclick = async () => {{
  await fetch('/dash/api/clear', {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
    body: JSON.stringify({{ clear_facts: true }}),
  }});
  document.getElementById('memPanel').classList.remove('open');
  statusEl.textContent = 'تم مسح الذاكرة المحفوظة.';
}};

sendBtn.onclick = () => sendText();
inputEl.addEventListener('keydown', e => {{
  if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendText(); }}
}});
inputEl.addEventListener('input', () => {{
  inputEl.style.height = '44px';
  inputEl.style.height = Math.min(inputEl.scrollHeight, 140) + 'px';
}});
document.querySelectorAll('.chip').forEach(b => b.onclick = () => sendText(b.dataset.q));
loadHistory();
</script>
</body></html>"""


def _register_chat_routes(app, engine):
    owner_cid = f"dash:{OWNER_ID}"

    def chat_page(request: Request):
        sid, s = _session(request)
        if not s:
            return RedirectResponse("/dash", status_code=303)
        provs = engine["providers"]() if engine.get("providers") else []
        has_stt = bool(engine["has_stt"]()) if engine.get("has_stt") else False
        return HTMLResponse(
            _chat_page_html(s["csrf"], provs, has_stt=has_stt),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; media-src 'self' blob:; img-src 'self' data:",
            },
        )

    def api_history(request: Request):
        _, err = _dash_auth_json(request, check_csrf=False)
        if err:
            return err
        db = engine["db"]
        return JSONResponse({
            "history": db.get_history(owner_cid, limit=30),
            "facts": db.list_facts(owner_cid, limit=20),
            "prefs": db.get_prefs(owner_cid),
        })

    def api_clear(request: Request, body: dict = Body(default={})):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        db = engine["db"]
        db.clear_history(owner_cid)
        if (body or {}).get("clear_facts"):
            db.clear_facts(owner_cid)
        log_audit("dash_chat_cleared", "facts" if (body or {}).get("clear_facts") else "history")
        return JSONResponse({"ok": True})

    def api_chat_stream(request: Request, body: dict = Body(default={})):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        b = body or {}
        text = str(b.get("text") or "").strip()[:4000]
        mode = str(b.get("mode") or "balanced")
        provider = str(b.get("provider") or "")

        def _gen():
            try:
                for ev in engine["chat_stream"](text, chat_id=owner_cid, mode=mode, provider=provider):
                    yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
            except Exception:
                yield "data: " + json.dumps({"type": "error", "message": "تعذر الاتصال بمزوّد الذكاء الاصطناعي."}, ensure_ascii=False) + "\n\n"

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def api_transcribe(request: Request, file: UploadFile = File(...)):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        data = await file.read()
        if not data or len(data) > 15 * 1024 * 1024:
            return JSONResponse({"error": "invalid audio size"}, status_code=400)
        try:
            text = engine["transcribe"](data, getattr(file, "filename", "voice.webm"))
            return JSONResponse({"text": text})
        except Exception:
            return JSONResponse({"error": "stt unavailable"}, status_code=503)

    def api_tts(request: Request, body: dict = Body(default={})):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        text = str((body or {}).get("text") or "").strip()[:500]
        if not text:
            return JSONResponse({"error": "text required"}, status_code=400)
        try:
            ogg = engine["tts_ogg"](text)
            return Response(content=ogg, media_type="audio/ogg")
        except Exception:
            return JSONResponse({"error": "tts unavailable"}, status_code=503)

    app.add_api_route("/dash/chat", chat_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/dash/api/history", api_history, methods=["GET"])
    app.add_api_route("/dash/api/clear", api_clear, methods=["POST"])
    app.add_api_route("/dash/api/chat/stream", api_chat_stream, methods=["POST"])
    app.add_api_route("/dash/api/transcribe", api_transcribe, methods=["POST"])
    app.add_api_route("/dash/api/tts", api_tts, methods=["POST"])


def _mcp_page_html(csrf_token):
    return f"""<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>إدارة MCP — سوقنا الذكي</title>
<style>
body{{font-family:system-ui,Tahoma,sans-serif;background:#082e26;color:#faf6ee;margin:0;padding:16px}}
.c{{max-width:820px;margin:0 auto}}.card{{background:#06241d;border:1px solid #d4af37;border-radius:12px;padding:14px;margin:12px 0}}
h1,h2{{color:#d4af37;margin:6px 0}}a{{color:#d4af37}}
input{{width:100%;box-sizing:border-box;padding:9px;margin:5px 0 10px;border-radius:8px;border:1px solid rgba(212,175,55,.5);background:#0d4b3e;color:#faf6ee;font-size:14px}}
button{{background:#d4af37;color:#06241d;border:0;border-radius:8px;padding:8px 14px;font-weight:700;cursor:pointer;margin:2px}}
button.alt{{background:#0d4b3e;color:#faf6ee;border:1px solid #d4af37}}
button.del{{background:#7a271a;color:#fff}}
.row{{border-top:1px solid rgba(212,175,55,.25);padding:10px 0}}
.tag{{display:inline-block;background:#d4af37;color:#06241d;border-radius:6px;padding:1px 8px;font-size:12px;margin-inline-start:6px}}
.muted{{color:#b9cdc7;font-size:13px}}
pre{{background:#0d4b3e;padding:10px;border-radius:8px;overflow:auto;direction:ltr;text-align:left;font-size:12px}}
</style></head>
<body><div class="c">
  <h1>إدارة بروتوكول MCP</h1>
  <p><a href="/dash">← لوحة التحكم</a> | <a href="/dash/chat">فتح الوكيل الذكي ←</a></p>

  <div class="card">
    <h2>خادم MCP الخاص بسوقنا (لربط Claude / Cursor / ChatGPT / Gemini)</h2>
    <p class="muted">يسمح لأي تطبيق خارجي يدعم MCP بالاتصال بأدوات سوقنا (البحث في الويب، قراءة المواقع، GitHub، المصادر المفتوحة، الطقس، الصلاة، العملات، التاريخ الهجري، والحاسبة):</p>
    <pre>{html.escape(BASE_URL.rstrip('/'))}/mcp</pre>
    <p class="muted">المصادقة: <code>Authorization: Bearer &lt;MCP_SERVER_TOKEN أو RENDER_TOKEN&gt;</code></p>
  </div>

  <div class="card">
    <h2>إضافة أو تحديث خادم MCP خارجي</h2>
    <p class="muted">لأمانك، لا نحفظ أي مفتاح سري هنا. ضع المفتاح في متغيرات البيئة على Render واكتب فقط <b>اسم المتغير</b> (مثال: <code>NOTION_MCP_TOKEN</code> أو <code>GITHUB_MCP_TOKEN</code>).</p>
    <label>الاسم (إنجليزي مختصر مثل: github أو notion)</label>
    <input id="sName" placeholder="notion" maxlength="40">
    <label>رابط خادم MCP (HTTPS / Streamable HTTP)</label>
    <input id="sUrl" placeholder="https://example.com/mcp" dir="ltr">
    <label>اسم متغير البيئة للتوكن (اختياري)</label>
    <input id="sEnv" placeholder="NOTION_MCP_TOKEN" dir="ltr">
    <label>ملاحظة (اختياري)</label>
    <input id="sNote" placeholder="خادم Notion للملاحظات">
    <button id="saveBtn" type="button">حفظ الخادم</button>
    <div id="msg" class="muted" style="margin-top:8px"></div>
  </div>

  <div class="card">
    <h2>الخوادم المسجّلة</h2>
    <div id="list" class="muted">جارٍ التحميل...</div>
  </div>
</div>
<script>
const CSRF = {json.dumps(csrf_token)};
const listEl = document.getElementById('list');
const msgEl = document.getElementById('msg');

async function loadServers() {{
  const r = await fetch('/dash/api/mcp/servers');
  if (!r.ok) {{ listEl.textContent = 'تعذر تحميل القائمة.'; return; }}
  const d = await r.json();
  const arr = d.servers || [];
  listEl.innerHTML = '';
  if (!arr.length) {{ listEl.textContent = 'لا توجد خوادم MCP خارجية مسجّلة حالياً.'; return; }}
  arr.forEach(s => {{
    const row = document.createElement('div');
    row.className = 'row';
    const title = document.createElement('div');
    const b = document.createElement('b'); b.textContent = s.name;
    const tag = document.createElement('span'); tag.className = 'tag'; tag.textContent = s.enabled ? 'مفعّل' : 'متوقف';
    title.appendChild(b); title.appendChild(tag);
    if (s.auth_env) {{
      const atag = document.createElement('span'); atag.className = 'tag';
      atag.textContent = s.auth_configured ? (s.auth_env + ' ✓') : (s.auth_env + ' ناقص');
      title.appendChild(atag);
    }}
    const urlDiv = document.createElement('div'); urlDiv.className = 'muted'; urlDiv.dir = 'ltr'; urlDiv.textContent = s.url;
    const out = document.createElement('div'); out.className = 'muted'; out.style.marginTop = '4px';
    const testBtn = document.createElement('button'); testBtn.className = 'alt'; testBtn.textContent = 'اختبار واكتشاف الأدوات';
    testBtn.onclick = async () => {{
      out.textContent = 'جارٍ الاتصال...';
      const tr = await fetch('/dash/api/mcp/servers/' + encodeURIComponent(s.name) + '/test', {{
        method: 'POST', headers: {{ 'X-CSRF-Token': CSRF }},
      }});
      const td = await tr.json().catch(() => ({{}}));
      if (td.ok) {{
        const names = (td.tools || []).map(t => t.name).join(', ');
        out.textContent = 'متصل ✓ (' + (td.tool_count || 0) + ' أداة · ' + (td.latency_ms || 0) + 'ms)' + (names ? ': ' + names : '');
      }} else {{
        out.textContent = 'تعذر الاتصال: ' + (td.error || 'خطأ');
      }}
    }};
    const togBtn = document.createElement('button'); togBtn.className = 'alt'; togBtn.textContent = s.enabled ? 'إيقاف' : 'تفعيل';
    togBtn.onclick = async () => {{
      await fetch('/dash/api/mcp/servers/' + encodeURIComponent(s.name) + '/toggle', {{
        method: 'POST', headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
        body: JSON.stringify({{ enabled: !s.enabled }}),
      }});
      loadServers();
    }};
    row.appendChild(title); row.appendChild(urlDiv);
    row.appendChild(testBtn);
    if (s.source !== 'env') {{
      row.appendChild(togBtn);
      const delBtn = document.createElement('button'); delBtn.className = 'del'; delBtn.textContent = 'حذف';
      delBtn.onclick = async () => {{
        await fetch('/dash/api/mcp/servers/' + encodeURIComponent(s.name), {{
          method: 'DELETE', headers: {{ 'X-CSRF-Token': CSRF }},
        }});
        loadServers();
      }};
      row.appendChild(delBtn);
    }}
    row.appendChild(out);
    listEl.appendChild(row);
  }});
}}

document.getElementById('saveBtn').onclick = async () => {{
  const payload = {{
    name: document.getElementById('sName').value.trim(),
    url: document.getElementById('sUrl').value.trim(),
    auth_env: document.getElementById('sEnv').value.trim(),
    note: document.getElementById('sNote').value.trim(),
    enabled: true,
  }};
  const r = await fetch('/dash/api/mcp/servers', {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }},
    body: JSON.stringify(payload),
  }});
  const d = await r.json().catch(() => ({{}}));
  if (r.ok && d.ok) {{
    msgEl.textContent = 'تم حفظ الخادم: ' + d.name;
    document.getElementById('sName').value = '';
    document.getElementById('sUrl').value = '';
    document.getElementById('sEnv').value = '';
    document.getElementById('sNote').value = '';
    loadServers();
  }} else {{
    msgEl.textContent = 'فشل الحفظ: ' + (d.error || 'تأكد من الاسم والرابط العام الآمن');
  }}
}};
loadServers();
</script>
</body></html>"""


def _register_mcp_routes(app, engine):
    def mcp_page(request: Request):
        sid, s = _session(request)
        if not s:
            return RedirectResponse("/dash", status_code=303)
        return HTMLResponse(
            _mcp_page_html(s["csrf"]),
            headers={
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'",
            },
        )

    def api_mcp_list(request: Request):
        _, err = _dash_auth_json(request, check_csrf=False)
        if err:
            return err
        return JSONResponse({"servers": engine["mcp_list"]()})

    def api_mcp_upsert(request: Request, body: dict = Body(default={})):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        b = body or {}
        ok, reason = engine["is_safe_url"](b.get("url", ""))
        if not ok:
            return JSONResponse({"error": reason}, status_code=400)
        try:
            name = engine["db"].upsert_mcp_server(
                b.get("name", ""), b.get("url", ""),
                auth_env=b.get("auth_env", ""), enabled=bool(b.get("enabled", True)),
                note=b.get("note", ""),
            )
            log_audit("mcp_server_saved", name)
            return JSONResponse({"ok": True, "name": name})
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    def api_mcp_toggle(name: str, request: Request, body: dict = Body(default={})):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        engine["db"].toggle_mcp_server(name, bool((body or {}).get("enabled", True)))
        log_audit("mcp_server_toggled", name)
        return JSONResponse({"ok": True})

    def api_mcp_delete(name: str, request: Request):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        engine["db"].delete_mcp_server(name)
        log_audit("mcp_server_deleted", name)
        return JSONResponse({"ok": True})

    def api_mcp_test(name: str, request: Request):
        _, err = _dash_auth_json(request, check_csrf=True)
        if err:
            return err
        target = next((s for s in engine["mcp_list"]() if s["name"] == name.lower()), None)
        if not target:
            return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
        return JSONResponse(engine["mcp_test"](target))

    app.add_api_route("/dash/mcp", mcp_page, methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/dash/api/mcp/servers", api_mcp_list, methods=["GET"])
    app.add_api_route("/dash/api/mcp/servers", api_mcp_upsert, methods=["POST"])
    app.add_api_route("/dash/api/mcp/servers/{name}/toggle", api_mcp_toggle, methods=["POST"])
    app.add_api_route("/dash/api/mcp/servers/{name}/test", api_mcp_test, methods=["POST"])
    app.add_api_route("/dash/api/mcp/servers/{name}", api_mcp_delete, methods=["DELETE"])


def register(app, tg_token, engine=None):
    app.add_api_route("/dash", make_dashboard(tg_token, engine=engine), methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/dash/connect/{connector_id}", make_connect(), methods=["POST"], response_class=HTMLResponse)
    logging.getLogger("uvicorn.access").addFilter(_HideVoiceAccess())
    app.add_api_route(_VOICE_PATH + "{token}", voice_instructions, methods=["GET", "POST"], include_in_schema=False)
    app.add_api_route("/dash/call", make_call(), methods=["POST"], response_class=HTMLResponse)
    if engine:
        _register_chat_routes(app, engine)
        if engine.get("mcp_list"):
            _register_mcp_routes(app, engine)
    app.include_router(router)
