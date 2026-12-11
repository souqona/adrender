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
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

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


def make_dashboard(tg_token):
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
        rows = "".join(f"<tr><td>{html.escape(a['title'])}</td><td>{html.escape(a['price'])}</td><td>{html.escape(a['status'])}</td></tr>" for a in DEMO_ADS)
        aud = "".join(f"<li>{html.escape(a['t'])} - {html.escape(a['action'])} {html.escape(a['detail'])}</li>" for a in reversed(_audit[-15:]))
        log_audit("dashboard_view")
        return _page(f"""<h1>استوديو الإعلانات</h1>
<div class="card"><h2>الحالة</h2><p>المحرك: يعمل</p><p>تيليجرام: {html.escape(_webhook_status(tg_token))}</p>
<p>تأكيد الدخول الأخير: {"ساري" if fresh else "منتهي (للإجراءات الحساسة أرسل /dash)"}</p></div>
<div class="card"><h2>آخر الإعلانات (بيانات تجريبية)</h2><table>{rows}</table></div>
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


def register(app, tg_token):
    app.add_api_route("/dash", make_dashboard(tg_token), methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/dash/connect/{connector_id}", make_connect(), methods=["POST"], response_class=HTMLResponse)
    logging.getLogger("uvicorn.access").addFilter(_HideVoiceAccess())
    app.add_api_route(_VOICE_PATH + "{token}", voice_instructions, methods=["GET", "POST"], include_in_schema=False)
    app.add_api_route("/dash/call", make_call(), methods=["POST"], response_class=HTMLResponse)
    app.include_router(router)
