"""Safe web search, SSRF-hardened URL reader, GitHub connector, and open knowledge sources.

Never logs or returns API keys or tokens.
"""
import base64
import html as _html
import ipaddress
import os
import re
import socket
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import quote, urljoin, urlsplit

import llm
import tools
from memory import CACHE

_MAX_FETCH_BYTES = 260_000
_MAX_TEXT_CHARS = 3600
_RATE_LIMIT_PER_HOUR = int(os.environ.get("AGENT_WEB_LIMIT_PER_HOUR", "60"))
_rate_lock = threading.Lock()
_rate_buckets = {}  # chat_id -> [timestamps]

_TAG_STRIP_RE = re.compile(r"<(script|style|noscript|svg|iframe|header|footer|nav)\b[^>]*>.*?</\1>", re.S | re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_ALL_TAGS_RE = re.compile(r"<[^>]+>")


def _check_rate(chat_id):
    cid = str(chat_id or "_anon")
    now = time.time()
    cutoff = now - 3600
    with _rate_lock:
        arr = [t for t in _rate_buckets.get(cid, []) if t > cutoff]
        if len(arr) >= _RATE_LIMIT_PER_HOUR:
            _rate_buckets[cid] = arr
            return False
        arr.append(now)
        _rate_buckets[cid] = arr
    return True


def is_safe_public_url(url):
    """Validate URL scheme/host and reject private, loopback, link-local, or reserved IPs (SSRF guard)."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return False, "invalid url"
    if parts.scheme not in ("http", "https"):
        return False, "only http/https allowed"
    if not parts.hostname or parts.username or parts.password:
        return False, "invalid host"
    host = parts.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".internal"):
        return False, "blocked local host"
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError:
        return False, "dns resolution failed"
    if not infos:
        return False, "dns empty"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, "invalid ip"
        if (
            ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        ):
            return False, "blocked non-public address"
    return True, parts.geturl()


def _extract_readable_text(raw_html):
    m_title = _TITLE_RE.search(raw_html or "")
    title = _html.unescape(tools.clean_html(m_title.group(1)))[:160] if m_title else ""
    body = _TAG_STRIP_RE.sub(" ", raw_html or "")
    body = re.sub(r"<(br|p|div|li|h[1-6]|tr)\b[^>]*>", "\n", body, flags=re.I)
    body = _ALL_TAGS_RE.sub(" ", body)
    body = _html.unescape(body)
    lines = [" ".join(ln.split()) for ln in body.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return title, text[:_MAX_TEXT_CHARS]


def web_search_structured(query, tavily_key="", max_results=5, chat_id="_anon", log_fn=None):
    """Search the live web and return structured results: {ok, results:[{title,url,snippet}], answer}."""
    q = " ".join((query or "").split())[:260]
    if not q:
        return {"ok": False, "error": "empty query", "results": []}
    cache_key = f"wsearch_s:{q.lower()}:{max_results}"
    cached = CACHE.get(cache_key)
    if cached:
        return cached
    if not _check_rate(chat_id):
        return {"ok": False, "error": "rate limit reached", "results": []}

    sess = llm.get_session()
    results = []
    answer = ""
    if tavily_key:
        try:
            r = sess.post(
                "https://api.tavily.com/search",
                headers={"Authorization": "Bearer " + tavily_key},
                json={
                    "query": q, "max_results": max_results,
                    "include_answer": True, "search_depth": "basic",
                },
                timeout=12,
            )
            if r.status_code == 200:
                data = r.json()
                answer = tools.clean_html(str(data.get("answer") or ""))[:600]
                for it in (data.get("results") or [])[:max_results]:
                    url = str(it.get("url") or "").strip()
                    if url.startswith(("https://", "http://")):
                        results.append({
                            "title": tools.clean_html(str(it.get("title") or ""))[:140],
                            "url": url[:350],
                            "snippet": tools.clean_html(str(it.get("content") or ""))[:360],
                        })
        except Exception as e:
            if log_fn:
                log_fn("tavily struct failed: " + type(e).__name__)

    if not results:
        try:
            r = sess.get(
                "https://lite.duckduckgo.com/lite/",
                params={"q": q},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                timeout=10,
            )
            page = r.text
            anchors = re.findall(r"<a[^>]*class=['\"]result-link['\"][^>]*href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", page, re.S)
            snippets = re.findall(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", page, re.S)
            for i in range(min(len(anchors), max_results)):
                href, raw_title = anchors[i]
                href = _html.unescape(href.strip())
                if not href.startswith(("https://", "http://")):
                    continue
                snip = tools.clean_html(_html.unescape(snippets[i]))[:360] if i < len(snippets) else ""
                results.append({
                    "title": tools.clean_html(_html.unescape(raw_title))[:140],
                    "url": href[:350],
                    "snippet": snip,
                })
        except Exception as e:
            if log_fn:
                log_fn("ddg struct failed: " + type(e).__name__)

    if not results:
        wiki = search_wikipedia(q, max_results=max_results, log_fn=log_fn)
        results = wiki.get("results", [])

    payload = {"ok": bool(results or answer), "answer": answer, "results": results}
    if payload["ok"]:
        CACHE.set(cache_key, payload, 600)
    return payload


def fetch_webpage(url, chat_id="_anon", log_fn=None):
    """Safely fetch and extract readable text from a public webpage (SSRF-protected)."""
    url = (url or "").strip()
    if not url:
        return {"ok": False, "error": "url required"}
    cache_key = "fetch:" + url
    cached = CACHE.get(cache_key)
    if cached:
        return cached
    if not _check_rate(chat_id):
        return {"ok": False, "error": "rate limit reached"}

    current = url
    sess = llm.get_session()
    try:
        for _ in range(4):
            ok, check = is_safe_public_url(current)
            if not ok:
                return {"ok": False, "error": f"blocked url: {check}"}
            r = sess.get(
                current,
                headers={"User-Agent": "SouqonaAI/2.5 (+https://souqona-adrender-kx72.onrender.com)"},
                timeout=12,
                allow_redirects=False,
                stream=True,
            )
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("Location") or ""
                r.close()
                if not loc:
                    return {"ok": False, "error": "empty redirect"}
                current = urljoin(current, loc)
                continue
            ctype = (r.headers.get("Content-Type") or "").lower()
            if not any(t in ctype for t in ("text/", "json", "xml", "javascript")):
                r.close()
                return {"ok": False, "error": f"unsupported content-type: {ctype[:40]}"}
            chunks = []
            total = 0
            for chunk in r.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                chunks.append(chunk)
                total += len(chunk)
                if total >= _MAX_FETCH_BYTES:
                    break
            r.close()
            raw = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
            if "html" in ctype:
                title, text = _extract_readable_text(raw)
            else:
                title, text = "", raw[:_MAX_TEXT_CHARS]
            out = {"ok": True, "url": current, "title": title, "text": text, "status": r.status_code}
            CACHE.set(cache_key, out, 600)
            if log_fn:
                log_fn(f"fetch ok: {len(text)} chars")
            return out
        return {"ok": False, "error": "too many redirects"}
    except Exception as e:
        if log_fn:
            log_fn("fetch failed: " + type(e).__name__)
        return {"ok": False, "error": f"fetch failed: {type(e).__name__}"}


# ---- GitHub Connector (public + optional authorized GITHUB_TOKEN) ----

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def github_configured():
    return bool(os.environ.get("GITHUB_TOKEN", "").strip())


def _gh_headers(allow_auth=True):
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "SouqonaAI/2.5",
    }
    tok = os.environ.get("GITHUB_TOKEN", "").strip() if allow_auth else ""
    if tok:
        headers["Authorization"] = "Bearer " + tok
    return headers


def github_action(action, repo="", query="", path="", ref="", state="open", allow_private=False, chat_id="_anon", log_fn=None):
    """Query GitHub REST API safely. Private repo auth only runs when allow_private=True (owner/trusted)."""
    act = (action or "search_repos").strip().lower()
    if not _check_rate(chat_id):
        return {"ok": False, "error": "rate limit reached"}
    headers = _gh_headers(allow_auth=allow_private)
    sess = llm.get_session()
    base = "https://api.github.com"

    try:
        if act == "search_repos":
            q = " ".join((query or "").split())[:150]
            if not q:
                return {"ok": False, "error": "query required"}
            r = sess.get(f"{base}/search/repositories", params={"q": q, "per_page": 5, "sort": "stars"}, headers=headers, timeout=12)
            r.raise_for_status()
            items = [
                {
                    "full_name": it.get("full_name"),
                    "description": (it.get("description") or "")[:200],
                    "stars": it.get("stargazers_count"),
                    "language": it.get("language"),
                    "url": it.get("html_url"),
                }
                for it in (r.json().get("items") or [])[:5]
            ]
            return {"ok": True, "action": act, "results": items}

        repo = (repo or "").strip()
        if not _REPO_RE.match(repo):
            return {"ok": False, "error": "repo must be owner/name"}

        if act == "repo":
            r = sess.get(f"{base}/repos/{repo}", headers=headers, timeout=12)
            r.raise_for_status()
            d = r.json()
            return {
                "ok": True,
                "action": act,
                "repo": {
                    "full_name": d.get("full_name"),
                    "description": d.get("description"),
                    "stars": d.get("stargazers_count"),
                    "forks": d.get("forks_count"),
                    "open_issues": d.get("open_issues_count"),
                    "language": d.get("language"),
                    "default_branch": d.get("default_branch"),
                    "updated_at": d.get("updated_at"),
                    "url": d.get("html_url"),
                },
            }

        if act == "issues":
            st = state if state in ("open", "closed", "all") else "open"
            r = sess.get(f"{base}/repos/{repo}/issues", params={"state": st, "per_page": 8}, headers=headers, timeout=12)
            r.raise_for_status()
            issues = [
                {
                    "number": it.get("number"),
                    "title": it.get("title"),
                    "state": it.get("state"),
                    "is_pr": "pull_request" in it,
                    "updated_at": it.get("updated_at"),
                    "url": it.get("html_url"),
                }
                for it in (r.json() or [])[:8]
            ]
            return {"ok": True, "action": act, "repo": repo, "results": issues}

        if act == "commits":
            params = {"per_page": 8}
            if ref:
                params["sha"] = ref[:80]
            r = sess.get(f"{base}/repos/{repo}/commits", params=params, headers=headers, timeout=12)
            r.raise_for_status()
            commits = [
                {
                    "sha": (c.get("sha") or "")[:7],
                    "message": ((c.get("commit") or {}).get("message") or "").splitlines()[0][:140],
                    "date": (((c.get("commit") or {}).get("author") or {}).get("date") or ""),
                    "url": c.get("html_url"),
                }
                for c in (r.json() or [])[:8]
            ]
            return {"ok": True, "action": act, "repo": repo, "results": commits}

        if act in ("readme", "file"):
            if act == "readme":
                r = sess.get(f"{base}/repos/{repo}/readme", headers=headers, timeout=12)
            else:
                clean_path = (path or "").lstrip("/")
                if not clean_path or ".." in clean_path.split("/"):
                    return {"ok": False, "error": "invalid file path"}
                params = {"ref": ref[:80]} if ref else {}
                r = sess.get(f"{base}/repos/{repo}/contents/{quote(clean_path, safe='/')}", params=params, headers=headers, timeout=12)
            r.raise_for_status()
            d = r.json()
            if isinstance(d, list):
                listing = [{"name": it.get("name"), "type": it.get("type"), "path": it.get("path")} for it in d[:40]]
                return {"ok": True, "action": "dir", "repo": repo, "results": listing}
            content_b64 = d.get("content") or ""
            text = base64.b64decode(content_b64).decode("utf-8", errors="replace") if content_b64 else ""
            return {
                "ok": True,
                "action": act,
                "repo": repo,
                "path": d.get("path"),
                "url": d.get("html_url"),
                "text": text[:_MAX_TEXT_CHARS],
            }

        return {"ok": False, "error": f"unknown github action: {act}"}
    except Exception as e:
        if log_fn:
            log_fn(f"github {act} failed: {type(e).__name__}")
        return {"ok": False, "error": f"github request failed: {type(e).__name__}"}


# ---- Open Knowledge Sources (Wikipedia + arXiv) ----

def search_wikipedia(query, max_results=4, log_fn=None):
    q = " ".join((query or "").split())[:200]
    if not q:
        return {"ok": False, "results": []}
    sess = llm.get_session()
    results = []
    for lang in ("ar", "en"):
        try:
            r = sess.get(
                f"https://{lang}.wikipedia.org/w/api.php",
                params={
                    "action": "query", "list": "search", "srsearch": q,
                    "format": "json", "srlimit": max_results,
                },
                headers={"User-Agent": "SouqonaAI/2.5 (open-source assistant)"},
                timeout=8,
            )
            hits = r.json().get("query", {}).get("search", [])
            for h in hits:
                title = tools.clean_html(h.get("title", ""))
                if not title:
                    continue
                results.append({
                    "title": title,
                    "url": f"https://{lang}.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}",
                    "snippet": tools.clean_html(h.get("snippet", ""))[:320],
                    "source": f"wikipedia-{lang}",
                })
            if results:
                break
        except Exception as e:
            if log_fn:
                log_fn(f"wiki {lang} failed: {type(e).__name__}")
    return {"ok": bool(results), "results": results[:max_results]}


def search_arxiv(query, max_results=4, log_fn=None):
    q = " ".join((query or "").split())[:180]
    if not q:
        return {"ok": False, "results": []}
    try:
        r = llm.get_session().get(
            "https://export.arxiv.org/api/query",
            params={"search_query": f"all:{q}", "start": 0, "max_results": max_results, "sortBy": "relevance"},
            headers={"User-Agent": "SouqonaAI/2.5"},
            timeout=10,
        )
        r.raise_for_status()
        root = ET.fromstring(r.text)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        results = []
        for entry in root.findall("a:entry", ns)[:max_results]:
            title = " ".join((entry.findtext("a:title", "", ns) or "").split())[:180]
            summary = " ".join((entry.findtext("a:summary", "", ns) or "").split())[:340]
            link = (entry.findtext("a:id", "", ns) or "").strip()
            authors = [a.findtext("a:name", "", ns) for a in entry.findall("a:author", ns)[:3]]
            if title and link:
                results.append({
                    "title": title,
                    "url": link,
                    "snippet": f"{', '.join(x for x in authors if x)} — {summary}",
                    "source": "arxiv",
                })
        return {"ok": bool(results), "results": results}
    except Exception as e:
        if log_fn:
            log_fn("arxiv failed: " + type(e).__name__)
        return {"ok": False, "results": []}


def open_sources(query, kind="auto", max_results=4, log_fn=None):
    k = (kind or "auto").strip().lower()
    if k == "arxiv":
        return search_arxiv(query, max_results=max_results, log_fn=log_fn)
    if k == "wikipedia":
        return search_wikipedia(query, max_results=max_results, log_fn=log_fn)
    wiki = search_wikipedia(query, max_results=max_results, log_fn=log_fn)
    if wiki.get("ok"):
        return wiki
    return search_arxiv(query, max_results=max_results, log_fn=log_fn)
