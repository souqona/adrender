"""Multi-provider AI gateway with pooled HTTP sessions, streaming SSE, retries, and failover.

Supports (auto-enabled by environment variable, zero extra packages required):
- Groq        (GROQ_API_KEY)
- Gemini      (GEMINI_API_KEY)
- DeepSeek    (DEEPSEEK_API_KEY)
- OpenAI      (OPENAI_API_KEY, optional OPENAI_BASE_URL)
- OpenRouter  (OPENROUTER_API_KEY)

No credential value is ever returned, logged, or exposed.
"""
import json
import os
import threading
import time

import requests
from requests.adapters import HTTPAdapter

_SESSION_LOCK = threading.Lock()
_SESSION = None
_COOLDOWNS = {}  # provider -> unix timestamp until skipped
_COOLDOWN_LOCK = threading.Lock()
_COOLDOWN_SEC = 45

# Default models per provider and mode (overridable via environment variables).
_DEFAULTS = {
    "groq": {
        "fast": os.environ.get("GROQ_FAST_MODEL", "openai/gpt-oss-20b"),
        "balanced": os.environ.get("GROQ_CHAT_MODEL", "openai/gpt-oss-120b"),
        "deep": os.environ.get("GROQ_DEEP_MODEL", "openai/gpt-oss-120b"),
        "json": os.environ.get("GROQ_JSON_MODEL", "openai/gpt-oss-20b"),
        "vision": os.environ.get("GROQ_VISION_MODEL", "qwen/qwen3.8-27b"),
        "fallback": "llama-3.3-70b-versatile",
    },
    "gemini": {
        "fast": os.environ.get("GEMINI_FAST_MODEL", "gemini-2.5-flash"),
        "balanced": os.environ.get("GEMINI_CHAT_MODEL", "gemini-2.5-flash"),
        "deep": os.environ.get("GEMINI_DEEP_MODEL", "gemini-2.5-pro"),
        "json": os.environ.get("GEMINI_JSON_MODEL", "gemini-2.5-flash"),
        "vision": os.environ.get("GEMINI_VISION_MODEL", "gemini-2.5-flash"),
    },
    "deepseek": {
        "fast": os.environ.get("DEEPSEEK_FAST_MODEL", "deepseek-chat"),
        "balanced": os.environ.get("DEEPSEEK_CHAT_MODEL", "deepseek-chat"),
        "deep": os.environ.get("DEEPSEEK_DEEP_MODEL", "deepseek-reasoner"),
        "json": os.environ.get("DEEPSEEK_JSON_MODEL", "deepseek-chat"),
    },
    "openai": {
        "fast": os.environ.get("OPENAI_FAST_MODEL", "gpt-4o-mini"),
        "balanced": os.environ.get("OPENAI_CHAT_MODEL", "gpt-4o-mini"),
        "deep": os.environ.get("OPENAI_DEEP_MODEL", "gpt-4o"),
        "json": os.environ.get("OPENAI_JSON_MODEL", "gpt-4o-mini"),
        "vision": os.environ.get("OPENAI_VISION_MODEL", "gpt-4o-mini"),
    },
    "openrouter": {
        "fast": os.environ.get("OPENROUTER_FAST_MODEL", "google/gemini-2.5-flash"),
        "balanced": os.environ.get("OPENROUTER_CHAT_MODEL", "deepseek/deepseek-chat-v3-0324"),
        "deep": os.environ.get("OPENROUTER_DEEP_MODEL", "deepseek/deepseek-r1"),
        "json": os.environ.get("OPENROUTER_JSON_MODEL", "google/gemini-2.5-flash"),
    },
}

_PROVIDER_LABELS = {
    "groq": "Groq (سريع)",
    "gemini": "Google Gemini",
    "deepseek": "DeepSeek",
    "openai": "OpenAI / متوافق",
    "openrouter": "OpenRouter",
}


def get_session():
    """Shared requests.Session with HTTP Keep-Alive connection pooling."""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                s = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0)
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                _SESSION = s
    return _SESSION


def _key_for(provider):
    env_map = {
        "groq": "GROQ_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
        "openai": "OPENAI_API_KEY",
        "openrouter": "OPENROUTER_API_KEY",
    }
    env_name = env_map.get(provider, "")
    return os.environ.get(env_name, "").strip() if env_name else ""


def _base_url(provider):
    if provider == "groq":
        return os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    if provider == "deepseek":
        return os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    if provider == "openai":
        return os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    if provider == "openrouter":
        return os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
    if provider == "gemini":
        return os.environ.get("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    return ""


def configured_providers():
    """Return list of provider ids that have a key configured."""
    order = [p.strip().lower() for p in os.environ.get("LLM_ORDER", "groq,gemini,deepseek,openai,openrouter").split(",") if p.strip()]
    seen = []
    for p in order + ["groq", "gemini", "deepseek", "openai", "openrouter"]:
        if p in _PROVIDER_LABELS and p not in seen and _key_for(p):
            seen.append(p)
    return seen


def provider_status():
    """Safe status snapshot without exposing any key values."""
    now = time.time()
    out = []
    with _COOLDOWN_LOCK:
        for pid in ("groq", "gemini", "deepseek", "openai", "openrouter"):
            enabled = bool(_key_for(pid))
            cooling = enabled and _COOLDOWNS.get(pid, 0) > now
            out.append({
                "id": pid,
                "label": _PROVIDER_LABELS[pid],
                "configured": enabled,
                "healthy": enabled and not cooling,
                "models": {
                    "fast": _DEFAULTS[pid].get("fast", ""),
                    "balanced": _DEFAULTS[pid].get("balanced", ""),
                    "deep": _DEFAULTS[pid].get("deep", ""),
                },
            })
    return out


def _is_cooling(provider):
    with _COOLDOWN_LOCK:
        return _COOLDOWNS.get(provider, 0) > time.time()


def _mark_cooldown(provider, seconds=_COOLDOWN_SEC):
    with _COOLDOWN_LOCK:
        _COOLDOWNS[provider] = time.time() + seconds


def _clear_cooldown(provider):
    with _COOLDOWN_LOCK:
        _COOLDOWNS.pop(provider, None)


def _select_chain(mode="balanced", preferred="", json_mode=False, need_vision=False):
    available = configured_providers()
    if not available:
        return []
    pref = (preferred or "").strip().lower()
    if pref and pref in available:
        ordered = [pref] + [p for p in available if p != pref]
    else:
        # Mode-aware smart default ordering:
        # - fast: Groq first (ultra low latency), then Gemini Flash, etc.
        # - deep: DeepSeek / Gemini Pro / OpenAI when configured, else Groq.
        if mode == "deep":
            pref_order = ["deepseek", "gemini", "openai", "openrouter", "groq"]
        else:
            pref_order = ["groq", "gemini", "deepseek", "openai", "openrouter"]
        ordered = [p for p in pref_order if p in available]
        for p in available:
            if p not in ordered:
                ordered.append(p)
    # Try healthy providers before cooling ones, never drop all candidates.
    healthy = [p for p in ordered if not _is_cooling(p)]
    cooling = [p for p in ordered if _is_cooling(p)]
    chain = []
    for p in healthy + cooling:
        if need_vision and "vision" not in _DEFAULTS[p]:
            continue
        model_key = "vision" if need_vision else ("json" if json_mode else (mode if mode in ("fast", "balanced", "deep") else "balanced"))
        model = _DEFAULTS[p].get(model_key) or _DEFAULTS[p].get("balanced")
        if model:
            chain.append((p, model))
            if p == "groq" and not need_vision and not json_mode:
                fb = _DEFAULTS["groq"].get("fallback")
                if fb and fb != model:
                    chain.append((p, fb))
    return chain


def _to_gemini_payload(messages, temperature=0.5, max_tokens=700, json_mode=False):
    system_parts = []
    contents = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if role == "system":
            if isinstance(content, str):
                system_parts.append(content)
            continue
        gem_role = "model" if role == "assistant" else "user"
        parts = []
        if isinstance(content, list):
            for item in content:
                if item.get("type") == "text":
                    parts.append({"text": item.get("text", "")})
                elif item.get("type") == "image_url":
                    url = (item.get("image_url") or {}).get("url", "")
                    if url.startswith("data:") and ";base64," in url:
                        header, b64 = url.split(";base64,", 1)
                        mime = header[5:] or "image/jpeg"
                        parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        else:
            parts.append({"text": str(content)})
        contents.append({"role": gem_role, "parts": parts})
    payload = {
        "contents": contents,
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        },
    }
    if system_parts:
        payload["systemInstruction"] = {"parts": [{"text": "\n".join(system_parts)}]}
    if json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"
    return payload


def _call_openai_compat(provider, model, messages, temperature=0.5, max_tokens=700,
                        json_mode=False, timeout=45, reasoning_effort=None):
    key = _key_for(provider)
    url = _base_url(provider) + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if provider == "groq" and reasoning_effort and "gpt-oss" in model:
        payload["reasoning_effort"] = reasoning_effort
    # DeepSeek reasoner rejects temperature override in some versions.
    if provider == "deepseek" and "reasoner" in model:
        payload.pop("temperature", None)
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    resp = get_session().post(url, headers=headers, data=json.dumps(payload).encode("utf-8"), timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    text = (data["choices"][0]["message"].get("content") or "").strip()
    if not text:
        raise ValueError("empty completion")
    return text


def _call_gemini(model, messages, temperature=0.5, max_tokens=700, json_mode=False, timeout=45):
    key = _key_for("gemini")
    url = f"{_base_url('gemini')}/models/{model}:generateContent"
    payload = _to_gemini_payload(messages, temperature=temperature, max_tokens=max_tokens, json_mode=json_mode)
    resp = get_session().post(
        url,
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        data=json.dumps(payload).encode("utf-8"),
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    cands = data.get("candidates") or []
    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise ValueError("empty gemini completion")
    return text


def chat_complete(messages, mode="balanced", preferred="", temperature=0.5, max_tokens=700,
                  json_mode=False, need_vision=False, timeout=45):
    """Run completion across configured providers with automatic failover.

    Returns dict: {"text": str, "provider": str, "model": str, "latency_ms": int}
    """
    chain = _select_chain(mode=mode, preferred=preferred, json_mode=json_mode, need_vision=need_vision)
    if not chain:
        raise RuntimeError("no LLM provider configured")
    reasoning_effort = "medium" if mode == "deep" else "low"
    last_err = None
    for provider, model in chain:
        t0 = time.monotonic()
        for attempt in range(2):
            try:
                if provider == "gemini":
                    text = _call_gemini(
                        model, messages, temperature=temperature, max_tokens=max_tokens,
                        json_mode=json_mode, timeout=timeout,
                    )
                else:
                    text = _call_openai_compat(
                        provider, model, messages, temperature=temperature, max_tokens=max_tokens,
                        json_mode=json_mode, timeout=timeout, reasoning_effort=reasoning_effort,
                    )
                _clear_cooldown(provider)
                return {
                    "text": text,
                    "provider": provider,
                    "model": model,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }
            except requests.HTTPError as e:
                last_err = e
                code = e.response.status_code if e.response is not None else 0
                if code == 429 and attempt == 0:
                    time.sleep(0.35)
                    continue
                if code in (401, 403, 429, 500, 502, 503, 504):
                    _mark_cooldown(provider, 120 if code in (401, 403) else _COOLDOWN_SEC)
                break
            except Exception as e:
                last_err = e
                if attempt == 0:
                    time.sleep(0.2)
                    continue
                _mark_cooldown(provider)
                break
    raise RuntimeError(f"all LLM providers failed: {type(last_err).__name__}")


def _stream_openai_compat(provider, model, messages, temperature=0.5, max_tokens=900,
                          timeout=60, reasoning_effort=None):
    key = _key_for(provider)
    url = _base_url(provider) + "/chat/completions"
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": True,
    }
    if provider == "groq" and reasoning_effort and "gpt-oss" in model:
        payload["reasoning_effort"] = reasoning_effort
    if provider == "deepseek" and "reasoner" in model:
        payload.pop("temperature", None)
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    with get_session().post(
        url, headers=headers, data=json.dumps(payload).encode("utf-8"), timeout=timeout, stream=True
    ) as resp:
        resp.raise_for_status()
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            if not raw_line.startswith("data:"):
                continue
            chunk = raw_line[5:].strip()
            if chunk == "[DONE]":
                break
            try:
                obj = json.loads(chunk)
                delta = ((obj.get("choices") or [{}])[0].get("delta") or {}).get("content") or ""
            except (ValueError, IndexError, TypeError):
                continue
            if delta:
                yield delta


def _stream_gemini(model, messages, temperature=0.5, max_tokens=900, timeout=60):
    key = _key_for("gemini")
    url = f"{_base_url('gemini')}/models/{model}:streamGenerateContent?alt=sse"
    payload = _to_gemini_payload(messages, temperature=temperature, max_tokens=max_tokens)
    with get_session().post(
        url,
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
        data=json.dumps(payload).encode("utf-8"),
        timeout=timeout,
        stream=True,
    ) as resp:
        resp.raise_for_status()
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line or not raw_line.startswith("data:"):
                continue
            chunk = raw_line[5:].strip()
            try:
                obj = json.loads(chunk)
                cands = obj.get("candidates") or []
                parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                text = "".join(p.get("text", "") for p in parts)
            except (ValueError, IndexError, TypeError):
                continue
            if text:
                yield text


def chat_stream(messages, mode="balanced", preferred="", temperature=0.5, max_tokens=900, timeout=60):
    """Yield incremental events: ('delta', text) and finally ('meta', dict)."""
    chain = _select_chain(mode=mode, preferred=preferred)
    if not chain:
        raise RuntimeError("no LLM provider configured")
    reasoning_effort = "medium" if mode == "deep" else "low"
    last_err = None
    for provider, model in chain:
        t0 = time.monotonic()
        emitted = False
        try:
            gen = (
                _stream_gemini(model, messages, temperature=temperature, max_tokens=max_tokens, timeout=timeout)
                if provider == "gemini"
                else _stream_openai_compat(
                    provider, model, messages, temperature=temperature, max_tokens=max_tokens,
                    timeout=timeout, reasoning_effort=reasoning_effort,
                )
            )
            for delta in gen:
                emitted = True
                yield "delta", delta
            if emitted:
                _clear_cooldown(provider)
                yield "meta", {
                    "provider": provider,
                    "model": model,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                }
                return
        except Exception as e:
            last_err = e
            if emitted:
                # Avoid stitching two different providers' partial replies together.
                yield "meta", {
                    "provider": provider,
                    "model": model,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "partial": True,
                }
                return
            _mark_cooldown(provider)
    raise RuntimeError(f"all streaming LLM providers failed: {type(last_err).__name__}")
