# استوديو ومساعد سوقنا الذكي (`souqona/adrender`) — الإصدار 2.0

محرك خلفي متكامل مبني بـ **FastAPI** و**Docker** يجمع بين:
- **مساعد ذكي متعدد النماذج** (Groq، Google Gemini، DeepSeek، OpenAI/متوافق، وOpenRouter) مع **بث مباشر SSE** وتبديل تلقائي عند الأعطال (`failover`).
- **ذاكرة محادثات مستمرة بـ SQLite** (الرسائل، ملخص تلقائي للمحادثات الطويلة، حقائق وتفضيلات المستخدم، حالة الإعلانات المعلّقة، وسجل الإعلانات والإحصائيات).
- **فهم صوتي ورد صوتي محسّن** (`whisper-large-v3-turbo` أولاً مع دعم صيغ `ogg/mp3/m4a/wav/webm/flac` وتنظيف النص العربي قبل تحويله لصوت عبر Groq أو Piper محلياً).
- **أدوات سريعة مع كاش TTL**: الطقس، أوقات الصلاة (أم القرى)، أسعار العملات، التاريخ الهجري والميلادي بتوقيت السعودية، آلة حاسبة آمنة (AST بدون `eval`)، والبحث المباشر في الويب.
- **توجيه موحّد سريع** في بوت تيليجرام (يقلل استدعاءات النموذج من 3 استدعاءات متتالية إلى استدعاء واحد، أو 0 للتحيات والحساب والتاريخ) مع مؤشرات `typing` و`record_voice`.
- **صانع إعلانات فيديو عمودي** (`720×1280`) بهوية «سوقنا بلدي» مع قالبين (`v1` و`v2`).
- **لوحة تحكم عربية للمالك + واجهة محادثة وصوت بالبث المباشر** (`/dash` و`/dash/chat`) محمية برابط دخول لمرة واحدة وCSRF.

---

## البنية

| الملف | الوصف |
|---|---|
| `app.py` | نقاط النهاية الرئيسية (المحادثة، البث، الصوت، الرؤية، الفيديو، تيليجرام) |
| `llm.py` | بوابة متعددة المزوّدين مع اتصال HTTP مشترك (`Keep-Alive`)، بث SSE، إعادة محاولة، وتبديل تلقائي |
| `memory.py` | مخزن SQLite آمن (وضع WAL) للمحادثات، الملخصات، الحقائق، التفضيلات، الإعلانات، والإحصائيات + كاش TTL |
| `tools.py` | الأدوات المباشرة (طقس، صلاة، عملات، هجري، بحث، حاسبة آمنة)، كاشف الأوامر السريع، ومنظف النص الصوتي |
| `dashboard.py` | لوحة المالك (`/dash`)، واجهة الدردشة والصوت (`/dash/chat`)، وبطاقة الاتصال التجريبي بـ Twilio |
| `tts_local.py` | توليد الصوت العربي محلياً عبر Piper |
| `tests/test_platform.py` | اختبارات آلية تغطي الذاكرة، الحاسبة، التوجيه، التبديل بين المزوّدين، البث، تيليجرام، ولوحة التحكم |

---

## متغيرات البيئة (Environment Variables)

### الأساسية
- `RENDER_TOKEN` — رمز المصادقة لواجهات المحرك (`X-Render-Token`)
- `TELEGRAM_TOKEN` — توكن بوت تيليجرام
- `TELEGRAM_WEBHOOK_SECRET` — سر التحقق من Webhook تيليجرام
- `TELEGRAM_WEBHOOK_ADMIN_TOKEN` — رمز تبديل الـ Webhook عبر `/setwebhook`
- `GROQ_API_KEY` — مفتاح Groq (يُستخدم للمحادثة السريعة، Whisper، الرؤية، وTTS)

### مزوّدو ذكاء اصطناعي إضافيون (اختياري — يتفعّل تلقائياً عند إضافة المفتاح)
- `GEMINI_API_KEY` — Google Gemini (`gemini-2.5-flash` / `gemini-2.5-pro`)
- `DEEPSEEK_API_KEY` — DeepSeek (`deepseek-chat` / `deepseek-reasoner`)
- `OPENAI_API_KEY` (واختياري `OPENAI_BASE_URL`) — OpenAI أو أي واجهة متوافقة
- `OPENROUTER_API_KEY` — OpenRouter
- `LLM_ORDER` — ترتيب الأولوية (افتراضي: `groq,gemini,deepseek,openai,openrouter`)

### التخزين والبحث والصوت
- `SOUQONA_DB_PATH` أو `DATA_DIR` — مسار قاعدة SQLite (افتراضي: `/tmp/souqona.db`؛ يفضّل ربط Persistent Disk على Render لتبقى الذاكرة بعد إعادة التشغيل)
- `TAVILY_API_KEY` — مفتاح البحث في الويب (اختياري، البديل DuckDuckGo Lite ثم ويكيبيديا)
- `WEB_SEARCH_PILOT=1` — تفعيل وضع البحث المقيّد للمالك فقط في الخاص مع حد 20 طلب/24 ساعة
- `TTS_ORDER` — ترتيب محركات الصوت (افتراضي: `groq,piper`)

### لوحة التحكم والاتصال التجريبي
- `DASH_OWNER_CHAT_ID` — معرف المالك في تيليجرام
- `DASH_BASE_URL` — الرابط العام للخدمة
- `TWILIO_ACCOUNT_SID`, `TWILIO_CALL_KEY_SID`, `TWILIO_CALL_KEY_SECRET`, `TWILIO_FROM`, `CALL_TARGET`

---

## نقاط النهاية الجديدة والمحسّنة

- `POST /chat` — محادثة ذكية تدعم `mode` (`fast`/`balanced`/`deep`) و`provider` و`dialect` (`gulf`/`fusha`/`auto`)
- `POST /chat/stream` — بث مباشر `text/event-stream` (SSE)
- `POST /voice-chat` — صوت ← تفريغ ← رد ذكي ← رد صوتي (base64 OGG) في طلب واحد
- `POST /transcribe` — تفريغ صوت متعدد الصيغ (`ogg/mp3/m4a/wav/webm/flac`)
- `GET /providers` — حالة المزوّدين المفعّلين (بدون عرض أي مفاتيح)
- `GET /metrics` — إحصائيات الأداء والذاكرة والكاش
- `GET /conversations` و`DELETE /conversations` — عرض أو مسح ذاكرة محادثة
- `GET /dash/chat` — واجهة دردشة وصوت كاملة للمالك داخل لوحة التحكم

## أوامر بوت تيليجرام

- `/start` أو `/help` — عرض الدليل
- `/new` أو `/reset` — بدء محادثة جديدة (مع إبقاء الحقائق المحفوظة)
- `/mode fast|balanced|deep` (أو `سريع`/`ذكي`/`عميق`) — تغيير السرعة والعمق
- `/dialect gulf|fusha|auto` (أو `خليجي`/`فصحى`/`تلقائي`) — تغيير الأسلوب
- `/voice auto|always|never` — التحكم بالرد الصوتي
- `/memory` — عرض المعلومات المحفوظة والإعدادات
- `/forget` — مسح السجل وكل الحقائق المحفوظة
- `/status` — حالة النظام والنماذج
- `/dash` — رابط دخول لوحة التحكم للمالك فقط

---

## التشغيل والاختبار محلياً

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 7860
```

لتشغيل الاختبارات:

```bash
pytest -q
```
