"""Cached live tools, safe AST calculator, Hijri date, fast intent detection, and TTS text cleaner."""
import ast
import math
import operator
import re
from datetime import datetime, timedelta, timezone

import llm
from memory import CACHE

_SA_TZ = timezone(timedelta(hours=3), "Asia/Riyadh")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_AR_DAYS = {
    0: "الاثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس",
    4: "الجمعة", 5: "السبت", 6: "الأحد",
}
_AR_MONTHS = {
    1: "يناير", 2: "فبراير", 3: "مارس", 4: "أبريل", 5: "مايو", 6: "يونيو",
    7: "يوليو", 8: "أغسطس", 9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر",
}

_WMO = {
    0: "صحو", 1: "صحو غالباً", 2: "غائم جزئياً", 3: "غائم",
    45: "ضباب", 48: "ضباب",
    51: "رذاذ خفيف", 53: "رذاذ", 55: "رذاذ كثيف",
    61: "مطر خفيف", 63: "مطر", 65: "مطر غزير",
    66: "مطر متجمد", 67: "مطر متجمد",
    71: "ثلج خفيف", 73: "ثلج", 75: "ثلج كثيف", 77: "ثلج",
    80: "زخات مطر خفيفة", 81: "زخات مطر", 82: "زخات غزيرة",
    85: "ثلج", 86: "ثلج",
    95: "عاصفة رعدية", 96: "عاصفة رعدية", 99: "عاصفة رعدية",
}


def normalize_digits(text):
    return (text or "").translate(_AR_DIGITS)


def clean_html(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


# ---- Safe AST Calculator ----

_SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
_SAFE_FUNCS = {"sqrt": math.sqrt, "abs": abs, "round": round}


def _eval_node(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        left = _eval_node(node.left)
        right = _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("exponent too large")
        return _SAFE_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_eval_node(node.operand))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS:
        args = [_eval_node(a) for a in node.args[:2]]
        return float(_SAFE_FUNCS[node.func.id](*args))
    raise ValueError("unsupported expression")


def safe_calc(expr):
    """Evaluate a pure arithmetic expression safely (no eval). Returns Arabic result or ''."""
    s = normalize_digits(expr).strip()
    s = s.replace("×", "*").replace("÷", "/").replace("،", "").replace(",", "").replace("^", "**")
    s = s.replace("جذر", "sqrt")
    # Support simple percentage expressions like "200 + 15%" or "15% من 200"
    m_of = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%\s*(?:من|of)\s*(\d+(?:\.\d+)?)", s, re.I)
    if m_of:
        a, b = float(m_of.group(1)), float(m_of.group(2))
        val = (a / 100.0) * b
        return f"نتيجة الحساب: {a:g}% من {b:g} = {val:,.4f}".rstrip("0").rstrip(".")
    # Strip trailing/leading Arabic question words
    s = re.sub(r"[^\d+\-*/().%\sA-Za-z]", " ", s)
    s = " ".join(s.split())
    if not s or len(s) > 100 or not re.search(r"\d", s):
        return ""
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%", r"(\1/100)", s)
    if not re.fullmatch(r"[\d+\-*/().\sA-Za-z]+", s):
        return ""
    try:
        tree = ast.parse(s, mode="eval")
        val = _eval_node(tree.body)
        if not math.isfinite(val):
            return ""
        formatted = f"{int(val):,}" if val == int(val) and abs(val) < 1e15 else f"{val:,.4f}".rstrip("0").rstrip(".")
        return f"نتيجة الحساب: {formatted}"
    except Exception:
        return ""


# ---- Saudi Date & Hijri Calendar ----

def tool_datetime(log_fn=None):
    """Return current Saudi Gregorian date/time + Hijri date (cached 6h)."""
    now_sa = datetime.now(_SA_TZ)
    day_ar = _AR_DAYS.get(now_sa.weekday(), "")
    month_ar = _AR_MONTHS.get(now_sa.month, str(now_sa.month))
    g_key = now_sa.strftime("%d-%m-%Y")
    hijri = CACHE.get("hijri:" + g_key)
    if hijri is None:
        try:
            r = llm.get_session().get(
                "https://api.aladhan.com/v1/gToH",
                params={"date": g_key},
                timeout=6,
            ).json()
            h = (r.get("data") or {}).get("hijri") or {}
            if h.get("day") and h.get("year"):
                h_month = ((h.get("month") or {}).get("ar") or "").strip()
                hijri = f"{h['day']} {h_month} {h['year']} هـ"
                CACHE.set("hijri:" + g_key, hijri, 6 * 3600)
        except Exception as e:
            if log_fn:
                log_fn("hijri failed: " + type(e).__name__)
            hijri = ""
    parts = [
        f"اليوم {day_ar}، {now_sa.day} {month_ar} {now_sa.year}",
        f"الساعة {now_sa.strftime('%H:%M')} بتوقيت السعودية",
    ]
    if hijri:
        parts.append(f"الموافق {hijri}")
    return " | ".join(parts)


# ---- Weather (cached 15 min) ----

def tool_weather(city, log_fn=None):
    city = (city or "Dammam").strip()
    cache_key = "weather:" + city.lower()
    cached = CACHE.get(cache_key)
    if cached:
        return cached
    sess = llm.get_session()
    try:
        g = sess.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "ar"},
            timeout=8,
        ).json()
        res = g.get("results") or []
        if not res and city != "Dammam":
            if log_fn:
                log_fn("weather geocode empty for " + str(city) + ", retry Dammam")
            g = sess.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": "Dammam", "count": 1, "language": "ar"},
                timeout=8,
            ).json()
            res = g.get("results") or []
        if not res:
            return ""
        loc = res[0]
        name = loc.get("name") or city
        f = sess.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "timezone": "auto",
                "forecast_days": 1,
            },
            timeout=8,
        ).json()
        cur, day = f.get("current", {}), f.get("daily", {})
        desc = _WMO.get(cur.get("weather_code", -1), "")
        out = (
            f"الطقس الآن في {name}: {desc}، الحرارة {cur.get('temperature_2m')}° "
            f"(الإحساس {cur.get('apparent_temperature')}°)، الرطوبة {cur.get('relative_humidity_2m')}%، "
            f"الرياح {cur.get('wind_speed_10m')} كم/س. "
            f"اليوم: العظمى {(day.get('temperature_2m_max') or [None])[0]}° "
            f"والصغرى {(day.get('temperature_2m_min') or [None])[0]}°"
        )
        pop = (day.get("precipitation_probability_max") or [None])[0]
        if pop is not None:
            out += f"، احتمال المطر {pop}%"
        CACHE.set(cache_key, out, 900)
        if log_fn:
            log_fn("weather ok")
        return out
    except Exception as e:
        if log_fn:
            log_fn("weather failed: " + type(e).__name__)
        return ""


# ---- Prayer Times (cached 6h) ----

def tool_prayer(city, log_fn=None):
    city = (city or "Dammam").strip()
    today = datetime.now(_SA_TZ).strftime("%Y-%m-%d")
    cache_key = f"prayer:{city.lower()}:{today}"
    cached = CACHE.get(cache_key)
    if cached:
        return cached
    try:
        r = llm.get_session().get(
            "https://api.aladhan.com/v1/timingsByCity",
            params={"city": city, "country": "Saudi Arabia", "method": 4},
            timeout=8,
        ).json()
        t = (r.get("data") or {}).get("timings") or {}
        if not t:
            return ""
        keep = [
            ("الفجر", "Fajr"), ("الشروق", "Sunrise"), ("الظهر", "Dhuhr"),
            ("العصر", "Asr"), ("المغرب", "Maghrib"), ("العشاء", "Isha"),
        ]
        parts = [f"{ar} {t[en]}" for ar, en in keep if t.get(en)]
        out = f"أوقات الصلاة اليوم في {city} (بتوقيت السعودية): " + "، ".join(parts)
        CACHE.set(cache_key, out, 6 * 3600)
        if log_fn:
            log_fn("prayer ok")
        return out
    except Exception as e:
        if log_fn:
            log_fn("prayer failed: " + type(e).__name__)
        return ""


# ---- Currency Exchange (cached 1h) ----

def tool_fx(amount, frm, to, log_fn=None):
    frm = (frm or "USD").upper()[:3]
    to = (to or "SAR").upper()[:3]
    try:
        amt = float(amount) if amount is not None else 1.0
    except (ValueError, TypeError):
        amt = 1.0
    cache_key = f"fx:{frm}"
    rates = CACHE.get(cache_key)
    if rates is None:
        try:
            r = llm.get_session().get("https://open.er-api.com/v6/latest/" + frm, timeout=8).json()
            rates = r.get("rates") or {}
            if rates:
                CACHE.set(cache_key, rates, 3600)
        except Exception as e:
            if log_fn:
                log_fn("fx failed: " + type(e).__name__)
            return ""
    rate = rates.get(to)
    if rate is None:
        return ""
    val = round(amt * rate, 4)
    if log_fn:
        log_fn("fx ok")
    return f"سعر الصرف اليوم: {amt:g} {frm} = {val:g} {to}"


# ---- Web Search (cached 10 min) ----

def tool_web_search(query, tavily_key="", max_results=4, log_fn=None):
    q = " ".join((query or "").split())[:240]
    if not q:
        return []
    cache_key = f"search:{q.lower()}:{max_results}"
    cached = CACHE.get(cache_key)
    if cached:
        return cached
    sess = llm.get_session()
    if tavily_key:
        try:
            r = sess.post(
                "https://api.tavily.com/search",
                headers={"Authorization": "Bearer " + tavily_key},
                json={
                    "query": q, "max_results": max_results,
                    "include_answer": True, "search_depth": "basic",
                },
                timeout=10,
            )
            if r.status_code == 200:
                d = r.json()
                out = []
                if d.get("answer"):
                    out.append(clean_html(d["answer"]))
                for it in (d.get("results") or [])[:max_results]:
                    line = clean_html(it.get("title", "")) + ": " + clean_html((it.get("content") or "")[:320])
                    if line.strip(": "):
                        out.append(line)
                if out:
                    out = out[:max_results + 1]
                    CACHE.set(cache_key, out, 600)
                    if log_fn:
                        log_fn(f"tavily results: {len(out)}")
                    return out
        except Exception as e:
            if log_fn:
                log_fn(f"tavily failed: {type(e).__name__}")
    try:
        r = sess.get(
            "https://lite.duckduckgo.com/lite/",
            params={"q": q},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=8,
        )
        html = r.text
        titles = re.findall(r"class=['\"]result-link['\"][^>]*>(.*?)</a>", html, re.S)
        snippets = re.findall(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", html, re.S)
        out = []
        for i in range(min(len(titles), len(snippets), max_results)):
            line = clean_html(titles[i]) + ": " + clean_html(snippets[i])
            if line.strip(": "):
                out.append(line)
        if out:
            CACHE.set(cache_key, out, 600)
            if log_fn:
                log_fn(f"ddg lite results: {len(out)}")
            return out
    except Exception as e:
        if log_fn:
            log_fn(f"ddg lite failed: {type(e).__name__}")
    for lang in ("ar", "en"):
        try:
            r = sess.get(
                f"https://{lang}.wikipedia.org/w/api.php",
                params={
                    "action": "query", "list": "search", "srsearch": q,
                    "format": "json", "srlimit": max_results,
                },
                headers={"User-Agent": "SouqonaBot/2.0 (personal assistant)"},
                timeout=8,
            )
            hits = r.json().get("query", {}).get("search", [])
            out = [clean_html(h.get("title", "")) + ": " + clean_html(h.get("snippet", "")) for h in hits]
            out = [o for o in out if o.strip(": ")]
            if out:
                CACHE.set(cache_key, out, 600)
                if log_fn:
                    log_fn(f"wiki {lang} results: {len(out)}")
                return out
        except Exception as e:
            if log_fn:
                log_fn(f"wiki {lang} failed: {type(e).__name__}")
    return []


# ---- Fast-path Intent & Fact Detectors (0ms, avoids unnecessary LLM calls) ----

_GREETING_RE = re.compile(
    r"^(?:السلام عليكم|سلام عليكم|وعليكم السلام|مرحبا|مرحبًا|هلا|أهلا|أهلاً|اهلا|اهلاً|"
    r"هاي|صباح الخير|مساء الخير|كيف حالك|كيفك|شلونك|وش أخبارك|شخبارك|هلا والله|"
    r"شكرا|شكراً|يعطيك العافية|ممتاز|تمام|أوكي|اوكي|ok|hi|hello|hey|thanks)[!.\s؟،]*$",
    re.IGNORECASE,
)

_PURE_MATH_RE = re.compile(
    r"^(?:كم\s+)?([\d٠-٩۰-۹]+(?:\s*[+\-*/×÷^%]\s*[\d٠-٩۰-۹().]+)+)\s*[=؟?]*$"
)

_REMEMBER_RE = re.compile(
    r"^(?:تذكر(?:\s+أن|\s+إن|\s+اني|\s+إني)?|احفظ(?:\s+عندك)?(?:\s+أن|\s+إن)?|خلك\s+فاكر|remember\s+that)\s+(.{3,200})$",
    re.IGNORECASE,
)

_DATE_RE = re.compile(
    r"^(?:كم|وش|ايش|إيش|ما هو)?\s*(?:الساعة|الوقت|التاريخ)(?:\s+(?:الهجري|الميلادي|اليوم|الآن|الان|والوقت|والتاريخ))*[؟?!.\s]*$"
)

_AD_HINT_RE = re.compile(
    r"(?:إعلان|اعلان|فيديو|سعره|سعرها|السعر|منتج|أبيع|ابيع|متجر|بـ?\s*\d+\s*(?:ريال|ر\.س|درهم|دولار|SAR|AED|USD)|\d+\s*(?:ريال|ر\.س|درهم|دولار|SAR|AED|USD))",
    re.IGNORECASE,
)


def extract_explicit_fact(text):
    """Detect explicit 'تذكر إني...' memory requests. Returns cleaned fact or ''."""
    m = _REMEMBER_RE.match((text or "").strip())
    if not m:
        return ""
    fact = " ".join(m.group(1).split()).strip(" .،!")
    # Refuse obvious secret-like content in long-term memory.
    if re.search(r"\b(?:gsk_|tvly-|sk-|AIza)\w+|\b(?:password|token|api[ _]?key)\b|كلمة مرور|كلمة السر|رمز التحقق", fact, re.I):
        return ""
    return fact[:200] if len(fact) >= 3 else ""


def detect_fast_intent(text):
    """Fast-path rule check so simple messages skip extra router LLM round-trips."""
    t = (text or "").strip()
    if not t:
        return {"tool": "none", "skip_product": True}
    if _GREETING_RE.match(t):
        return {"tool": "none", "skip_product": True}
    if _DATE_RE.match(t):
        return {"tool": "datetime", "skip_product": True}
    m_math = _PURE_MATH_RE.match(t)
    if m_math:
        return {"tool": "calc", "expr": m_math.group(1), "skip_product": True}
    if re.match(r"^(?:كم\s+)?\d+(?:\.\d+)?\s*%\s*(?:من|of)\s*\d+(?:\.\d+)?[؟?\s]*$", normalize_digits(t), re.I):
        return {"tool": "calc", "expr": t, "skip_product": True}
    return None


def looks_like_product(text):
    """Heuristic check for whether a message could contain product ad details."""
    t = (text or "").strip()
    return bool(t and _AD_HINT_RE.search(t))


# ---- Spoken Arabic Text Cleaner for TTS ----

_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF\u200d\ufe0f]+",
    flags=re.UNICODE,
)


def clean_for_tts(text):
    """Strip markdown, URLs, emojis, and expand symbols so Arabic TTS sounds natural."""
    s = (text or "").strip()
    if not s:
        return ""
    # Replace code blocks with brief Arabic phrase.
    s = re.sub(r"```.*?```", " كود برمجي ", s, flags=re.S)
    # Unwrap markdown links [label](url) -> label.
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    # Drop raw URLs.
    s = re.sub(r"https?://\S+|www\.\S+", "", s)
    # Remove markdown formatting characters.
    s = re.sub(r"[*_`~#>|]+", " ", s)
    # Remove bullet markers at line starts.
    s = re.sub(r"(?m)^\s*[-•]\s+", "", s)
    # Replace common units/symbols with spoken Arabic.
    s = s.replace("ر.س", " ريال ").replace("SAR", " ريال ")
    s = s.replace("°", " درجة ").replace("%", " بالمئة ")
    s = s.replace("كم/س", " كيلومتر في الساعة ")
    s = _EMOJI_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s
