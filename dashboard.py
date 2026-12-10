"""Owner-only Arabic dashboard. Login is a one-time link sent by the bot to the owner chat.
No credential value is ever stored, rendered or logged here."""
import html
import json
import os
import secrets
import time

import requests
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

OWNER_ID = os.environ.get("DASH_OWNER_CHAT_ID", "8437833811")
BASE_URL = os.environ.get("DASH_BASE_URL", "https://souqona-adrender-kx72.onrender.com")
CODE_TTL = 300
SESSION_TTL = 8 * 3600
REAUTH_TTL = 600
router = APIRouter()
_codes = {}      # code -> (expires, purpose)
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
def login_page(code: str = ""):
    # Read-only: shows a confirm button. The code is only consumed by the POST below.
    valid = code in _codes and _codes[code][0] > time.time()
    if not valid:
        return _page("<h1>الرابط غير صالح</h1><p>أرسل /dash للبوت وخذ رابط جديد.</p>")
    return _page(f"""<h1>دخول لوحة التحكم</h1><div class="card"><p>الرابط صالح لمدة 5 دقائق ويُستخدم مرة وحدة.</p>
<form method="post" action="/dash/login"><input type="hidden" name="code" value="{html.escape(code)}">
<button type="submit">تأكيد الدخول</button></form></div>""")


@router.post("/dash/login")
def login_submit(code: str = Form("")):
    item = _codes.pop(code, None)
    now = time.time()
    _attempts.append(now)
    del _attempts[:-50]
    if not item or item[0] < now:
        log_audit("login_rejected")
        return _page("<h1>الرابط منتهي أو مستخدم</h1><p>أرسل /dash للبوت.</p>")
    sid = secrets.token_urlsafe(32)
    _sessions[sid] = {"exp": now + SESSION_TTL, "reauth": now, "csrf": secrets.token_urlsafe(16)}
    log_audit("login_ok", item[1])
    resp = RedirectResponse("/dash", status_code=303)
    resp.set_cookie("dash_sid", sid, max_age=SESSION_TTL, httponly=True, secure=True, samesite="strict", path="/")
    return resp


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


def register(app, tg_token):
    app.add_api_route("/dash", make_dashboard(tg_token), methods=["GET"], response_class=HTMLResponse)
    app.add_api_route("/dash/connect/{connector_id}", make_connect(), methods=["POST"], response_class=HTMLResponse)
    app.include_router(router)
