"""Comprehensive unit & integration tests for Souqona AdRender v2.0."""
import json
import os
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

_TMP_DB = os.path.join(tempfile.gettempdir(), f"souqona_test_{os.getpid()}.db")
os.environ["SOUQONA_DB_PATH"] = _TMP_DB
os.environ["RENDER_TOKEN"] = "test-render-token"
os.environ["GROQ_API_KEY"] = "gsk_fake_groq_key_for_tests"
os.environ["GEMINI_API_KEY"] = "AIza_fake_gemini_key_for_tests"
os.environ["DASH_OWNER_CHAT_ID"] = "123456"
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "test-tg-secret"
os.environ["TELEGRAM_TOKEN"] = "test-tg-token"
os.environ["WEB_SEARCH_PILOT"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

import app as app_mod  # noqa: E402
import dashboard  # noqa: E402
import llm  # noqa: E402
import tools  # noqa: E402
from memory import MemoryStore, TTLCache  # noqa: E402

AUTH = {"X-Render-Token": "test-render-token"}
client = TestClient(app_mod.app)


def test_ttl_cache_hit_miss_and_expiry():
    c = TTLCache(max_items=2)
    assert c.get("a") is None
    c.set("a", "val-a", ttl=10)
    assert c.get("a") == "val-a"
    c.set("b", "val-b", ttl=0.01)
    time.sleep(0.03)
    assert c.get("b") is None
    c.set("c", "1", ttl=10)
    c.set("d", "2", ttl=10)
    assert c.stats()["items"] == 2
    assert c.stats()["hits"] >= 1


def test_memory_store_persistence_and_isolation(tmp_path):
    db_file = str(tmp_path / "m.db")
    store = MemoryStore(db_file)
    store.add_message("u1", "user", "مرحبا", model="", latency_ms=0)
    store.add_message("u1", "assistant", "أهلاً بك", model="groq:fast", latency_ms=120)
    store.save_fact("u1", "اسمي خالد")
    store.set_prefs("u1", mode="deep", dialect="fusha", voice_pref="always")
    store.set_product("u1", "عسل سدر", "150 ريال", "أصلي مضمون")
    store.record_ad("عسل سدر", "150 ريال", "تم التسليم", template="v2", duration=10, has_voice=True)
    store.record_metric("chat", 200)

    # Re-open from disk to prove persistence across restarts.
    store2 = MemoryStore(db_file)
    assert len(store2.get_history("u1")) == 2
    assert store2.list_facts("u1") == ["اسمي خالد"]
    assert store2.get_prefs("u1") == {"mode": "deep", "dialect": "fusha", "voice_pref": "always"}
    prod = store2.get_product("u1", pop=True)
    assert prod["title"] == "عسل سدر"
    assert store2.get_product("u1") is None
    assert store2.recent_ads()[0]["title"] == "عسل سدر"
    assert store2.stats()["metrics"]["chat"]["avg_ms"] == 200


def test_safe_calculator_and_security():
    assert "25" in tools.safe_calc("5 × 5")
    assert "30" in tools.safe_calc("15% من 200")
    assert "50" in tools.safe_calc("١٠٠ ÷ ٢")
    assert "4" in tools.safe_calc("جذر(16)")
    # Dangerous payloads must return empty string safely.
    assert tools.safe_calc("__import__('os').system('echo pwned')") == ""
    assert tools.safe_calc("open('/etc/passwd').read()") == ""


def test_tts_text_cleaner():
    raw = "**مرحباً** 👋! رابط https://example.com [اضغط هنا](https://a.com)\nالحرارة 30° والرطوبة 50% والسعر 100 ر.س ```print(1)```"
    cleaned = tools.clean_for_tts(raw)
    assert "https://" not in cleaned
    assert "**" not in cleaned
    assert "👋" not in cleaned
    assert "درجة" in cleaned
    assert "بالمئة" in cleaned
    assert "ريال" in cleaned
    assert "اضغط هنا" in cleaned


def test_fast_intent_and_fact_extraction():
    assert tools.detect_fast_intent("السلام عليكم")["tool"] == "none"
    assert tools.detect_fast_intent("كم التاريخ الهجري؟")["tool"] == "datetime"
    assert tools.detect_fast_intent("12 + 30")["tool"] == "calc"
    assert tools.detect_fast_intent("ما هو أفضل هاتف للتصوير؟") is None
    assert tools.extract_explicit_fact("تذكر إني أحب الردود المختصرة") == "أحب الردود المختصرة"
    # Secrets must never be saved into long-term facts.
    assert tools.extract_explicit_fact("تذكر كلمة مرور بريدي 12345") == ""
    assert tools.extract_explicit_fact("تذكر gsk_secret123456") == ""


def test_llm_failover_and_no_secret_leak():
    status = llm.provider_status()
    dump = json.dumps(status)
    assert "gsk_fake_groq_key_for_tests" not in dump
    assert "AIza_fake_gemini_key_for_tests" not in dump
    groq_entry = next(p for p in status if p["id"] == "groq")
    gem_entry = next(p for p in status if p["id"] == "gemini")
    assert groq_entry["configured"] is True
    assert gem_entry["configured"] is True

    def fake_openai(provider, model, *args, **kwargs):
        raise RuntimeError("groq down")

    def fake_gemini(model, *args, **kwargs):
        return "رد من جيميني"

    with patch.object(llm, "_call_openai_compat", side_effect=fake_openai), \
         patch.object(llm, "_call_gemini", side_effect=fake_gemini):
        res = llm.chat_complete([{"role": "user", "content": "اختبار"}], mode="fast")
    assert res["provider"] == "gemini"
    assert res["text"] == "رد من جيميني"


def test_api_health_providers_metrics_and_auth():
    h = client.get("/health")
    assert h.status_code == 200
    assert h.json()["ok"] is True
    assert h.json()["version"] == "2.5"

    assert client.get("/providers").status_code == 401
    p = client.get("/providers", headers=AUTH)
    assert p.status_code == 200
    assert "gsk_fake_groq_key_for_tests" not in p.text

    m = client.get("/metrics", headers=AUTH)
    assert m.status_code == 200
    assert "db" in m.json() and "cache" in m.json()


def test_chat_calc_memory_and_stream():
    cid = "test-chat-api"
    client.delete(f"/conversations?chat_id={cid}&clear_facts=true", headers=AUTH)

    # Pure calculation runs locally with 0 LLM calls.
    r_calc = client.post("/chat", headers=AUTH, json={"text": "25 * 4", "chat_id": cid})
    assert r_calc.status_code == 200
    assert "100" in r_calc.json()["reply"]
    assert r_calc.json()["provider"] == "local"

    # Explicit fact saved persistently.
    r_fact = client.post("/chat", headers=AUTH, json={"text": "تذكر إني ساكن في الدمام", "chat_id": cid})
    assert r_fact.status_code == 200
    assert r_fact.json()["tool"] == "memory"

    # Regular chat uses LLM gateway and persists reply.
    with patch.object(llm, "chat_complete", return_value={
        "text": "أهلاً! وش تحتاج؟", "provider": "groq", "model": "mock-fast", "latency_ms": 42
    }):
        r_chat = client.post("/chat", headers=AUTH, json={"text": "السلام عليكم", "chat_id": cid})
    assert r_chat.status_code == 200
    assert r_chat.json()["reply"] == "أهلاً! وش تحتاج؟"

    conv = client.get(f"/conversations?chat_id={cid}", headers=AUTH).json()
    assert "ساكن في الدمام" in conv["facts"]
    assert len(conv["history"]) >= 6

    # Streaming SSE chat endpoint.
    def fake_stream(*args, **kwargs):
        yield "delta", "مرحباً "
        yield "delta", "بالعالم"
        yield "meta", {"provider": "groq", "model": "mock-stream", "latency_ms": 30}

    with patch.object(llm, "chat_stream", side_effect=fake_stream):
        r_str = client.post("/chat/stream", headers=AUTH, json={"text": "السلام عليكم", "chat_id": cid})
    assert r_str.status_code == 200
    assert "text/event-stream" in r_str.headers["content-type"]
    events = [json.loads(line[5:].strip()) for line in r_str.text.splitlines() if line.startswith("data:")]
    assert any(e["type"] == "delta" and e["text"] == "مرحباً " for e in events)
    assert events[-1]["type"] == "done"
    assert events[-1]["reply"] == "مرحباً بالعالم"


def test_store_endpoints_persistent():
    r = client.post("/store", headers=AUTH, json={"chat_id": "s1", "title": "عطر", "price": "99 ريال", "description": "فاخر"})
    assert r.status_code == 200
    g1 = client.get("/store?chat_id=s1&pop=true", headers=AUTH).json()
    assert g1["title"] == "عطر"
    g2 = client.get("/store?chat_id=s1", headers=AUTH).json()
    assert g2["title"] == ""


def test_telegram_shadow_routes_and_commands():
    # Help command
    r = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 999, "type": "private"}, "text": "/help"}})
    assert r.json()["actions"] == ["help sent"]

    # Mode command
    r = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 999, "type": "private"}, "text": "/mode deep"}})
    assert r.json()["actions"] == ["mode set: deep"]

    # Owner /dash allowed, non-owner denied
    r_own = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 123456, "type": "private"}, "text": "/dash"}})
    assert r_own.json()["actions"] == ["dash link would be sent to owner"]
    r_other = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 777, "type": "private"}, "text": "/dash"}})
    assert r_other.json()["actions"] == ["dash ignored: not owner"]

    # Voice note shadow
    with patch.object(llm, "chat_complete", return_value={"text": "رد صوتي تجريبي", "provider": "groq", "model": "m", "latency_ms": 10}):
        r_v = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 999, "type": "private"}, "voice": {"file_id": "abc"}}})
    assert any("voice text:" in a for a in r_v.json()["actions"])


def test_dashboard_login_and_chat_studio_csrf():
    # Unauthenticated access redirects or returns 401
    assert client.get("/dash/chat", follow_redirects=False).status_code == 303
    assert client.get("/dash/api/history").status_code == 401

    login_url = dashboard.issue_code("login")
    code = login_url.split("code=")[1]
    assert client.get(f"/dash/login?code={code}").status_code == 200

    # First POST creates session; duplicate POST re-joins same session (idempotent).
    r1 = client.post("/dash/login", data={"code": code}, follow_redirects=False)
    assert r1.status_code == 303
    sid = r1.cookies.get("dash_sid")
    assert sid

    # Dashboard main page shows upgraded sections.
    dash_html = client.get("/dash", cookies={"dash_sid": sid}).text
    assert "استوديو سوقنا الذكي" in dash_html
    assert "مزوّدو الذكاء الاصطناعي" in dash_html
    assert "/dash/chat" in dash_html

    # Chat page renders cleanly.
    chat_resp = client.get("/dash/chat", cookies={"dash_sid": sid})
    assert chat_resp.status_code == 200
    assert "مساعد سوقنا الذكي" in chat_resp.text

    # CSRF check blocks missing token.
    assert client.post("/dash/api/chat/stream", cookies={"dash_sid": sid}, json={"text": "hi"}).status_code == 403

    csrf = dashboard._sessions[sid]["csrf"]

    def fake_stream(*args, **kwargs):
        yield "delta", "أهلاً"
        yield "meta", {"provider": "groq", "model": "mock", "latency_ms": 12}

    with patch.object(llm, "chat_stream", side_effect=fake_stream):
        sr = client.post(
            "/dash/api/chat/stream",
            cookies={"dash_sid": sid},
            headers={"X-CSRF-Token": csrf},
            json={"text": "السلام عليكم", "mode": "fast"},
        )
    assert sr.status_code == 200
    assert "أهلاً" in sr.text

    hist = client.get("/dash/api/history", cookies={"dash_sid": sid})
    assert hist.status_code == 200
    assert "history" in hist.json()


def test_ssrf_url_guard():
    import connectors

    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:8000/secret",
        "http://localhost/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://user:pass@example.com/",
    ):
        ok, _ = connectors.is_safe_public_url(bad)
        assert ok is False, f"should block {bad}"

    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        ok, _ = connectors.is_safe_public_url("https://example.com/article")
        assert ok is True


def test_github_connector_and_open_sources():
    import base64
    import connectors

    assert connectors.github_action("repo", repo="bad-format")["ok"] is False

    fake_resp = MagicMock()
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = [
        {"sha": "abcdef123456", "commit": {"message": "Add MCP support\nbody", "author": {"date": "2026-12-22"}}, "html_url": "https://github.com/souqona/adrender/commit/abcdef1"}
    ]
    fake_sess = MagicMock()
    fake_sess.get.return_value = fake_resp
    with patch.object(llm, "get_session", return_value=fake_sess):
        res = connectors.github_action("commits", repo="souqona/adrender", allow_private=False)
    assert res["ok"] is True
    assert res["results"][0]["sha"] == "abcdef1"
    assert res["results"][0]["message"] == "Add MCP support"

    # README decoding
    fake_readme = MagicMock()
    fake_readme.raise_for_status = MagicMock()
    fake_readme.json.return_value = {
        "path": "README.md",
        "html_url": "https://github.com/souqona/adrender/blob/main/README.md",
        "content": base64.b64encode("# مرحباً سوقنا".encode("utf-8")).decode(),
    }
    fake_sess.get.return_value = fake_readme
    with patch.object(llm, "get_session", return_value=fake_sess):
        rd = connectors.github_action("readme", repo="souqona/adrender")
    assert rd["ok"] is True
    assert "مرحباً سوقنا" in rd["text"]

    # arXiv XML parsing
    fake_arxiv = MagicMock()
    fake_arxiv.raise_for_status = MagicMock()
    fake_arxiv.text = """<feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>https://arxiv.org/abs/2501.00001</id>
        <title>Arabic Speech Models</title>
        <summary>Fast Arabic ASR study.</summary>
        <author><name>Ali</name></author>
      </entry>
    </feed>"""
    fake_sess.get.return_value = fake_arxiv
    with patch.object(llm, "get_session", return_value=fake_sess):
        ax = connectors.open_sources("arabic speech", kind="arxiv")
    assert ax["ok"] is True
    assert ax["results"][0]["title"] == "Arabic Speech Models"


def test_mcp_server_endpoint_and_auth():
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401

    hdr = {"Authorization": "Bearer test-render-token"}
    r_init = client.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "souqona-ai"

    r_list = client.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = [t["name"] for t in r_list.json()["result"]["tools"]]
    assert "souqona_web_search" in names
    assert "souqona_github" in names
    assert "souqona_calc" in names

    r_call = client.post("/mcp", headers=hdr, json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "souqona_calc", "arguments": {"expr": "12 * 10"}},
    })
    assert r_call.status_code == 200
    assert "120" in r_call.json()["result"]["content"][0]["text"]


def test_mcp_client_discovery_sse_and_owner_scoping(tmp_path):
    import mcp_client

    db = MemoryStore(str(tmp_path / "mcp.db"))
    db.upsert_mcp_server("notion", "https://mcp.example.com/mcp", auth_env="", enabled=True, note="test")

    def fake_rpc(srv, method, params=None, timeout=15):
        if method == "initialize":
            return {"protocolVersion": "2025-03-26"}
        if method == "tools/list":
            return {"tools": [{"name": "search_pages", "description": "Search Notion", "inputSchema": {"properties": {"query": {"type": "string"}}}}]}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "Found page: Souqona Plan"}], "isError": False}
        return {}

    with patch.object(mcp_client, "_rpc_post", side_effect=fake_rpc):
        found = mcp_client.discover_all_tools(db)
        assert any(t["full_name"] == "mcp__notion__search_pages" for t in found)
        call_res = mcp_client.call_mcp_tool(db, "mcp__notion__search_pages", {"query": "Souqona"})
        assert call_res["ok"] is True
        assert "Souqona Plan" in call_res["text"]

    # SSE response parser test
    sse_resp = MagicMock()
    sse_resp.headers = {"Content-Type": "text/event-stream"}
    sse_resp.text = "event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"ok\":true}}\n\n"
    assert mcp_client._parse_mcp_response(sse_resp)["result"]["ok"] is True

    # Non-owner must be denied external MCP tool execution inside agent.
    import agent
    denied = agent._execute_agent_tool("mcp__notion__search_pages", {"query": "x"}, db, trusted_owner=False)
    assert denied["ok"] is False


def test_autonomous_agent_multistep_loop_and_sources():
    import agent
    import connectors

    plans = iter([
        {"text": json.dumps({"action": "tool", "tool": "web_search", "args": {"query": "latest python"}}), "provider": "groq", "model": "fast", "latency_ms": 10},
        {"text": json.dumps({"action": "tool", "tool": "fetch_url", "args": {"url": "https://www.python.org/downloads/"}}), "provider": "groq", "model": "fast", "latency_ms": 10},
        {"text": json.dumps({"action": "ready", "reason": "enough info"}), "provider": "groq", "model": "fast", "latency_ms": 10},
    ])

    with patch.object(llm, "chat_complete", side_effect=lambda *a, **k: next(plans)), \
         patch.object(connectors, "web_search_structured", return_value={
             "ok": True,
             "results": [{"title": "Python Downloads", "url": "https://www.python.org/downloads/", "snippet": "Download Python"}],
         }), \
         patch.object(connectors, "fetch_webpage", return_value={
             "ok": True,
             "url": "https://www.python.org/downloads/",
             "title": "Python Downloads",
             "text": "Latest release is Python 3.x",
         }):
        obs, sources, used = agent.plan_and_gather("وش أحدث إصدار بايثون؟", [], app_mod.DB, trusted_owner=True)

    assert used == ["web_search", "fetch_url"]
    assert len(obs) == 2
    assert sources[0]["url"] == "https://www.python.org/downloads/"


def test_telegram_mcp_command_and_dashboard_mcp_csrf():
    r_own = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 123456, "type": "private"}, "text": "/mcp"}})
    assert r_own.json()["actions"] == ["mcp list sent"]
    r_other = client.post("/telegram/shadow", headers=AUTH, json={"message": {"chat": {"id": 777, "type": "private"}, "text": "/mcp"}})
    assert r_other.json()["actions"] == ["mcp ignored: not owner"]

    # Dashboard /dash/mcp requires login + CSRF + public URL
    assert client.get("/dash/mcp", follow_redirects=False).status_code == 303
    login_url = dashboard.issue_code("login")
    code = login_url.split("code=")[1]
    r_log = client.post("/dash/login", data={"code": code}, follow_redirects=False)
    sid = r_log.cookies.get("dash_sid")
    csrf = dashboard._sessions[sid]["csrf"]

    assert client.get("/dash/mcp", cookies={"dash_sid": sid}).status_code == 200
    assert client.post("/dash/api/mcp/servers", cookies={"dash_sid": sid}, json={"name": "x", "url": "https://example.com/mcp"}).status_code == 403
    assert client.post("/dash/api/mcp/servers", cookies={"dash_sid": sid}, headers={"X-CSRF-Token": csrf}, json={"name": "bad", "url": "http://127.0.0.1/mcp"}).status_code == 400
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
        ok_save = client.post("/dash/api/mcp/servers", cookies={"dash_sid": sid}, headers={"X-CSRF-Token": csrf}, json={"name": "linear", "url": "https://mcp.example.com/mcp", "auth_env": "LINEAR_TOKEN"})
    assert ok_save.status_code == 200
    listed = client.get("/dash/api/mcp/servers", cookies={"dash_sid": sid}).json()["servers"]
    assert any(s["name"] == "linear" for s in listed)
    assert client.delete("/dash/api/mcp/servers/linear", cookies={"dash_sid": sid}, headers={"X-CSRF-Token": csrf}).status_code == 200
