# وكيل واستوديو سوقنا الذكي (`souqona/adrender`) — الإصدار 2.5

وكيل ذكاء اصطناعي متكامل مبني بـ **FastAPI** و**Docker** يجمع بين:
- **بحث تلقائي في الويب وقراءة المواقع** بدون أوامر خاصة (لا يطلب منك كتابة كلمة `ابحث`!) مع حماية ضد SSRF وروابط مصادر حقيقية.
- **تكامل GitHub** (المستودعات العامة تلقائياً، والمستودعات الخاصة عند إضافة `GITHUB_TOKEN`) لقراءة الملفات، الـ README، الـ Issues، الـ Commits، والبحث.
- **المصادر المفتوحة**: ويكيبيديا (عربي/إنجليزي) وأبحاث **arXiv**.
- **بروتوكول MCP ثنائي الاتجاه (Model Context Protocol)**:
  - **كعميل (Client):** اربط أي خادم MCP خارجي (GitHub، Notion، Slack، Linear، Zapier، أو أي خادم HTTP/SSE) من **`/dash/mcp`** أو عبر `MCP_SERVERS` — ويتم اكتشاف الأدوات تلقائياً واستدعاؤها بواسطة الوكيل!
  - **كخادم (Server):** نقطة `POST /mcp` (JSON-RPC 2.0) تسمح لـ Claude Desktop وCursor وChatGPT وGemini CLI بالاتصال مباشرة بأدوات سوقنا.
- **حلقة وكيل متعددة الخطوات (`agent.py`)**: يخطط الذكاء الاصطناعي، يستدعي أداة أو أكثر، يتحقق من النتائج، ثم يجيب بالعربية مع روابط المصادر.
- **بوابة متعددة النماذج (`llm.py`)**: Groq، Google Gemini، DeepSeek، OpenAI/متوافق، وOpenRouter مع بث SSE وتبديل تلقائي.
- **ذاكرة مستمرة بـ SQLite (`memory.py`)** + كاش TTL + **فهم ورد صوتي محسّن** + **صانع إعلانات فيديو عمودي** (`720×1280`).
- **لوحة تحكم عربية للمالك** (`/dash`) مع **واجهة دردشة وصوت بالبث المباشر** (`/dash/chat`) و**إدارة MCP** (`/dash/mcp`).

---

## الملفات الأساسية

| الملف | الوصف |
|---|---|
| `app.py` | الخادم الرئيسي ونقاط النهاية وبوت تيليجرام وخادم `/mcp` |
| `agent.py` | حلقة الوكيل الذكي متعددة الخطوات (ReAct) مع حماية ضد حقن الأوامر |
| `connectors.py` | البحث الهيكلي في الويب، قارئ المواقع المحمي من SSRF، موصّل GitHub، ويكيبيديا/arXiv |
| `mcp_client.py` | عميل MCP (JSON-RPC/SSE) وموزّع خادم MCP المدمج (`POST /mcp`) |
| `llm.py` | بوابة متعددة المزوّدين مع Keep-Alive وبث SSE وتبديل تلقائي |
| `memory.py` | SQLite (وضع WAL) للمحادثات، الحقائق، التفضيلات، خوادم MCP، الإعلانات، والإحصائيات |
| `tools.py` | الطقس، الصلاة، العملات، التاريخ الهجري، الحاسبة الآمنة، ومنظّف النص الصوتي |
| `dashboard.py` | `/dash` و`/dash/chat` و`/dash/mcp` وبطاقة Twilio التجريبية |
| `tts_local.py` | الصوت العربي المحلي عبر Piper |
| `tests/test_platform.py` | اختبارات آلية شاملة |

---

## متغيرات البيئة (Environment Variables)

### الأساسية
- `RENDER_TOKEN` — رمز مصادقة واجهات المحرك (`X-Render-Token`)
- `TELEGRAM_TOKEN`، `TELEGRAM_WEBHOOK_SECRET`، `TELEGRAM_WEBHOOK_ADMIN_TOKEN`
- `GROQ_API_KEY` — Groq (محادثة سريعة، Whisper، رؤية، TTS)

### مزوّدو ذكاء اصطناعي إضافيون (اختياري)
- `GEMINI_API_KEY`، `DEEPSEEK_API_KEY`، `OPENAI_API_KEY` (`OPENAI_BASE_URL`)، `OPENROUTER_API_KEY`
- `LLM_ORDER` (افتراضي: `groq,gemini,deepseek,openai,openrouter`)

### الويب وGitHub وMCP
- `TAVILY_API_KEY` — بحث ويب أدق (البديل التلقائي: DuckDuckGo Lite ثم ويكيبيديا)
- `GITHUB_TOKEN` — اختياري للوصول إلى مستودعات GitHub الخاصة ورفع حد الطلبات
- `MCP_SERVER_TOKEN` — اختياري لحماية نقطة `POST /mcp` برمز منفصل عن `RENDER_TOKEN`
- `MCP_SERVERS` — اختياري: قائمة JSON لخوادم MCP تُحمَّل عند التشغيل:
  ```json
  [{"name":"notion","url":"https://mcp.example.com/mcp","auth_env":"NOTION_MCP_TOKEN","enabled":true}]
  ```
  > لأمانك: يتم حفظ **اسم متغير البيئة** فقط (`auth_env`) ولا تُحفظ أي مفاتيح سرية داخل قاعدة البيانات أو الواجهة.

### التخزين ولوحة التحكم
- `SOUQONA_DB_PATH` أو `DATA_DIR` (يفضّل ربط Persistent Disk على Render)
- `TTS_ORDER` (افتراضي: `groq,piper`)
- `DASH_OWNER_CHAT_ID`، `DASH_BASE_URL`
- متغيرات Twilio التجريبية (`TWILIO_ACCOUNT_SID`، `TWILIO_CALL_KEY_SID`، `TWILIO_CALL_KEY_SECRET`، `TWILIO_FROM`، `CALL_TARGET`)

---

## نقاط النهاية الجديدة في 2.5

- `POST /mcp` — خادم MCP (يدعم `initialize` و`tools/list` و`tools/call` عبر `Authorization: Bearer <token>`)
- `GET /mcp/servers` / `POST /mcp/servers` / `DELETE /mcp/servers/{name}` / `POST /mcp/servers/{name}/test`
- `GET /dash/mcp` — واجهة إدارة خوادم MCP للمالك
- `POST /chat` و`POST /chat/stream` — يدعمان الوكيل المستقل ويرجعان `tools_used` و`sources`

---

## مثال ربط تطبيق خارجي (Claude / Cursor) بخادم سوقنا MCP

```json
{
  "mcpServers": {
    "souqona": {
      "url": "https://souqona-adrender-kx72.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_MCP_SERVER_TOKEN"
      }
    }
  }
}
```

## أوامر بوت تيليجرام

- `/help` — عرض الدليل
- `/new` — محادثة جديدة
- `/mode fast|balanced|deep` (أو `سريع`/`ذكي`/`عميق`)
- `/dialect gulf|fusha|auto`
- `/voice auto|always|never`
- `/memory` و`/forget`
- `/mcp` — عرض خوادم MCP المتصلة (للمالك)
- `/status` — حالة النماذج وGitHub وMCP
- `/dash` — رابط دخول لوحة التحكم (للمالك فقط)

---

## الاختبار محلياً

```bash
pytest -q
```
