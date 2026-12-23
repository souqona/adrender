"""Standard Model Context Protocol (MCP) JSON-RPC 2.0 HTTP Client & Server.

Client:
- Connects to any external MCP Streamable HTTP server (GitHub, Notion, Linear, Slack, Zapier, custom).
- Stores ONLY server URL + optional environment variable name (`auth_env`) — NEVER raw secret values.
- Validates server URLs against SSRF rules.
- Dynamically discovers tools (`tools/list`) and calls them (`tools/call`).

Server (`handle_mcp_rpc`):
- Exposes Souqona AI's built-in tools over JSON-RPC 2.0 (`POST /mcp`) so Claude, Cursor,
  ChatGPT, Gemini CLI, or any MCP-compatible client can connect directly TO Souqona!
"""
import json
import os
import re
import threading
import time

import connectors
import llm
import tools
from memory import CACHE

MCP_PROTOCOL_VERSION = "2025-03-26"
_NAME_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
_TOOL_CACHE_TTL = 180
_id_lock = threading.Lock()
_rpc_id = 0


def _next_id():
    global _rpc_id
    with _id_lock:
        _rpc_id += 1
        return _rpc_id


def _load_env_servers():
    raw = os.environ.get("MCP_SERVERS", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = "".join(c for c in str(item.get("name") or "").strip().lower() if c.isalnum() or c in ("-", "_"))[:40]
        url = str(item.get("url") or "").strip()
        auth_env = "".join(c for c in str(item.get("auth_env") or "").strip() if c.isalnum() or c == "_")[:64]
        if name and url:
            out.append({
                "name": name,
                "url": url,
                "auth_env": auth_env,
                "enabled": bool(item.get("enabled", True)),
                "note": str(item.get("note") or "env")[:120],
                "source": "env",
            })
    return out


def list_all_servers(db):
    """Merge env-configured MCP servers and SQLite-registered MCP servers (never includes secret values)."""
    by_name = {}
    for s in _load_env_servers():
        by_name[s["name"]] = s
    if db:
        for s in db.list_mcp_servers():
            by_name[s["name"]] = {**s, "source": "db"}
    out = []
    for s in sorted(by_name.values(), key=lambda x: x["name"]):
        auth_env = s.get("auth_env") or ""
        out.append({
            **s,
            "auth_configured": bool(os.environ.get(auth_env, "").strip()) if auth_env else True,
        })
    return out


def _parse_mcp_response(resp):
    """Parse either plain JSON-RPC or SSE-wrapped (`data: {...}`) MCP HTTP responses."""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" in ctype:
        last_obj = None
        for line in resp.text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    last_obj = json.loads(chunk)
                except ValueError:
                    continue
        if last_obj is None:
            raise ValueError("empty sse mcp response")
        return last_obj
    return resp.json()


def _mcp_headers(server):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    auth_env = (server.get("auth_env") or "").strip()
    if auth_env:
        tok = os.environ.get(auth_env, "").strip()
        if tok:
            headers["Authorization"] = tok if tok.lower().startswith("bearer ") else f"Bearer {tok}"
    return headers


def _rpc_post(server, method, params=None, timeout=15):
    ok, check = connectors.is_safe_public_url(server.get("url", ""))
    if not ok:
        raise ValueError(f"blocked mcp url: {check}")
    payload = {
        "jsonrpc": "2.0",
        "id": _next_id(),
        "method": method,
    }
    if params is not None:
        payload["params"] = params
    resp = llm.get_session().post(
        check,
        headers=_mcp_headers(server),
        data=json.dumps(payload).encode("utf-8"),
        timeout=timeout,
    )
    resp.raise_for_status()
    data = _parse_mcp_response(resp)
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(f"mcp error: {msg}")
    return data.get("result") if isinstance(data, dict) else data


def discover_server_tools(server, force=False):
    """Call `initialize` (best-effort) and `tools/list` on a remote MCP server."""
    url = server.get("url", "")
    cache_key = f"mcp_tools:{server.get('name','')}:{url}"
    if not force:
        cached = CACHE.get(cache_key)
        if cached is not None:
            return cached
    try:
        try:
            _rpc_post(server, "initialize", {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "souqona-ai", "version": "2.5"},
            }, timeout=8)
        except Exception:
            # Stateless MCP servers may allow tools/list directly.
            pass
        result = _rpc_post(server, "tools/list", {}, timeout=12)
        raw_tools = (result or {}).get("tools") or []
        parsed = []
        for t in raw_tools[:30]:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            parsed.append({
                "name": str(t["name"]),
                "description": str(t.get("description") or "")[:200],
                "inputSchema": t.get("inputSchema") or {},
            })
        CACHE.set(cache_key, parsed, _TOOL_CACHE_TTL)
        return parsed
    except Exception:
        return []


def discover_all_tools(db):
    """Return list of callable MCP tools across all enabled servers."""
    discovered = []
    for srv in list_all_servers(db):
        if not srv.get("enabled"):
            continue
        if srv.get("auth_env") and not srv.get("auth_configured"):
            continue
        for t in discover_server_tools(srv):
            full_name = f"mcp__{srv['name']}__{t['name']}"
            discovered.append({
                "full_name": full_name,
                "server": srv["name"],
                "tool": t["name"],
                "description": t["description"],
                "inputSchema": t["inputSchema"],
            })
    return discovered


def call_mcp_tool(db, full_name, arguments=None):
    """Invoke a remote MCP tool named `mcp__<server>__<tool>`."""
    parts = str(full_name or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp":
        return {"ok": False, "error": "invalid mcp tool name"}
    srv_name, tool_name = parts[1], parts[2]
    target = next((s for s in list_all_servers(db) if s["name"] == srv_name and s.get("enabled")), None)
    if not target:
        return {"ok": False, "error": f"mcp server not found or disabled: {srv_name}"}
    try:
        res = _rpc_post(target, "tools/call", {"name": tool_name, "arguments": arguments or {}}, timeout=20)
        # Flatten standard MCP content blocks into readable text.
        content = (res or {}).get("content") if isinstance(res, dict) else None
        if isinstance(content, list):
            texts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("text")]
            text_out = "\n".join(texts)[:3600]
        else:
            text_out = json.dumps(res, ensure_ascii=False)[:3600]
        return {
            "ok": not bool((res or {}).get("isError") if isinstance(res, dict) else False),
            "server": srv_name,
            "tool": tool_name,
            "text": text_out,
        }
    except Exception as e:
        return {"ok": False, "error": f"mcp call failed: {type(e).__name__}"}


def test_server_connection(server):
    t0 = time.monotonic()
    ok, reason = connectors.is_safe_public_url(server.get("url", ""))
    if not ok:
        return {"ok": False, "error": reason, "tools": [], "latency_ms": 0}
    try:
        found = discover_server_tools(server, force=True)
        return {
            "ok": True,
            "tools": found,
            "tool_count": len(found),
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }
    except Exception as e:
        return {"ok": False, "error": type(e).__name__, "tools": [], "latency_ms": int((time.monotonic() - t0) * 1000)}


# ---- Built-in MCP Server (`POST /mcp`) exposing Souqona's tools to external AI clients ----

BUILTIN_MCP_TOOLS = [
    {
        "name": "souqona_web_search",
        "description": "Search the live web and return titled results with URLs.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
    {
        "name": "souqona_fetch_url",
        "description": "Safely fetch and extract readable text from a public HTTP/HTTPS webpage.",
        "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    },
    {
        "name": "souqona_github",
        "description": "Query GitHub repos, issues, commits, READMEs, files, or search repos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search_repos", "repo", "issues", "commits", "readme", "file"]},
                "repo": {"type": "string"},
                "query": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "souqona_open_sources",
        "description": "Search open knowledge sources (Wikipedia ar/en or arXiv research papers).",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "kind": {"type": "string", "enum": ["auto", "wikipedia", "arxiv"]}},
            "required": ["query"],
        },
    },
    {
        "name": "souqona_weather",
        "description": "Get live weather forecast for a city.",
        "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
    {
        "name": "souqona_prayer_times",
        "description": "Get today's prayer times (Umm al-Qura) for a Saudi city.",
        "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
    {
        "name": "souqona_fx",
        "description": "Convert currency using live exchange rates.",
        "inputSchema": {
            "type": "object",
            "properties": {"amount": {"type": "number"}, "from": {"type": "string"}, "to": {"type": "string"}},
        },
    },
    {
        "name": "souqona_datetime",
        "description": "Get current Saudi Gregorian date, time, and Hijri date.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "souqona_calc",
        "description": "Safely evaluate arithmetic expressions (supports Arabic digits and %).",
        "inputSchema": {"type": "object", "properties": {"expr": {"type": "string"}}, "required": ["expr"]},
    },
]


def _run_builtin_tool(name, args, tavily_key="", allow_private_github=True):
    args = args or {}
    if name == "souqona_web_search":
        res = connectors.web_search_structured(args.get("query", ""), tavily_key=tavily_key, chat_id="mcp")
    elif name == "souqona_fetch_url":
        res = connectors.fetch_webpage(args.get("url", ""), chat_id="mcp")
    elif name == "souqona_github":
        res = connectors.github_action(
            args.get("action", "search_repos"),
            repo=args.get("repo", ""),
            query=args.get("query", ""),
            path=args.get("path", ""),
            allow_private=allow_private_github,
            chat_id="mcp",
        )
    elif name == "souqona_open_sources":
        res = connectors.open_sources(args.get("query", ""), kind=args.get("kind", "auto"))
    elif name == "souqona_weather":
        res = {"ok": True, "text": tools.tool_weather(args.get("city") or "Dammam")}
    elif name == "souqona_prayer_times":
        res = {"ok": True, "text": tools.tool_prayer(args.get("city") or "Dammam")}
    elif name == "souqona_fx":
        res = {"ok": True, "text": tools.tool_fx(args.get("amount", 1), args.get("from", "USD"), args.get("to", "SAR"))}
    elif name == "souqona_datetime":
        res = {"ok": True, "text": tools.tool_datetime()}
    elif name == "souqona_calc":
        res = {"ok": True, "text": tools.safe_calc(args.get("expr", ""))}
    else:
        raise KeyError(f"unknown tool: {name}")
    return {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": not bool(res.get("ok", True))}


def handle_mcp_rpc(body, tavily_key="", allow_private_github=True):
    """Handle incoming JSON-RPC 2.0 MCP request on POST /mcp."""
    req_id = body.get("id") if isinstance(body, dict) else None
    method = (body or {}).get("method", "")
    params = (body or {}).get("params") or {}

    def _ok(result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(code, message):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return _ok({
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "souqona-ai", "version": "2.5"},
        })
    if method == "notifications/initialized":
        return _ok({})
    if method == "tools/list":
        return _ok({"tools": BUILTIN_MCP_TOOLS})
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            return _ok(_run_builtin_tool(tname, targs, tavily_key=tavily_key, allow_private_github=allow_private_github))
        except KeyError as e:
            return _err(-32602, str(e))
        except Exception as e:
            return _err(-32000, f"tool execution failed: {type(e).__name__}")
    return _err(-32601, f"method not found: {method}")
