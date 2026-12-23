"""Persistent SQLite conversation memory, user preferences, product state, and TTL cache.

Never stores API keys, tokens, or authentication credentials.
"""
import os
import sqlite3
import threading
import time
from collections import OrderedDict

DEFAULT_DB_PATH = os.environ.get("SOUQONA_DB_PATH") or os.path.join(
    os.environ.get("DATA_DIR", "/tmp"), "souqona.db"
)


class TTLCache:
    """Thread-safe bounded in-memory TTL cache for fast repeated tool lookups."""

    def __init__(self, max_items=256):
        self._max = max_items
        self._data = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if not entry:
                self.misses += 1
                return None
            exp, val = entry
            if exp <= now:
                self._data.pop(key, None)
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return val

    def set(self, key, value, ttl):
        now = time.time()
        with self._lock:
            self._data[key] = (now + ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()

    def stats(self):
        with self._lock:
            return {"items": len(self._data), "hits": self.hits, "misses": self.misses}


class MemoryStore:
    """Thread-safe SQLite store for chats, summaries, facts, preferences, and ads."""

    def __init__(self, db_path=None):
        self.db_path = db_path or DEFAULT_DB_PATH
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    model TEXT DEFAULT '',
                    latency_ms INTEGER DEFAULT 0,
                    ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, id DESC);

                CREATE TABLE IF NOT EXISTS summaries (
                    chat_id TEXT PRIMARY KEY,
                    summary TEXT NOT NULL,
                    updated_ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    fact TEXT NOT NULL,
                    ts REAL NOT NULL,
                    UNIQUE(chat_id, fact)
                );
                CREATE INDEX IF NOT EXISTS idx_facts_chat ON facts(chat_id, id DESC);

                CREATE TABLE IF NOT EXISTS prefs (
                    chat_id TEXT PRIMARY KEY,
                    mode TEXT DEFAULT 'balanced',
                    dialect TEXT DEFAULT 'gulf',
                    voice_pref TEXT DEFAULT 'auto',
                    updated_ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS product_store (
                    chat_id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    price TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_vision (
                    chat_id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    voiceover TEXT DEFAULT '',
                    product TEXT DEFAULT '',
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ad_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT DEFAULT '',
                    price TEXT DEFAULT '',
                    status TEXT DEFAULT '',
                    template TEXT DEFAULT 'v2',
                    duration INTEGER DEFAULT 10,
                    has_voice INTEGER DEFAULT 0,
                    ts REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS metrics (
                    key TEXT PRIMARY KEY,
                    count INTEGER NOT NULL DEFAULT 0,
                    total_ms INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS mcp_servers (
                    name TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    auth_env TEXT DEFAULT '',
                    enabled INTEGER DEFAULT 1,
                    note TEXT DEFAULT '',
                    updated_ts REAL NOT NULL
                );
            """)
            self._conn.commit()

    # ---- Messages & History ----

    def add_message(self, chat_id, role, content, model="", latency_ms=0):
        cid = str(chat_id or "_anon")
        text = (content or "").strip()
        if not text:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (chat_id, role, content, model, latency_ms, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (cid, role, text[:8000], (model or "")[:80], int(latency_ms or 0), time.time()),
            )
            # Keep last 80 messages per chat to bound disk usage on small containers.
            self._conn.execute(
                """DELETE FROM messages WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 80
                )""",
                (cid, cid),
            )
            self._conn.commit()

    def get_history(self, chat_id, limit=16, max_age_sec=86400 * 7):
        cid = str(chat_id or "_anon")
        cutoff = time.time() - max_age_sec
        with self._lock:
            rows = self._conn.execute(
                """SELECT role, content, model, latency_ms, ts FROM messages
                   WHERE chat_id = ? AND ts >= ? ORDER BY id DESC LIMIT ?""",
                (cid, cutoff, int(limit)),
            ).fetchall()
        rows.reverse()
        return [
            {
                "role": r["role"],
                "content": r["content"],
                "model": r["model"],
                "latency_ms": r["latency_ms"],
                "ts": r["ts"],
            }
            for r in rows
        ]

    def count_messages(self, chat_id):
        cid = str(chat_id or "_anon")
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM messages WHERE chat_id = ?", (cid,)).fetchone()
        return int(row["n"]) if row else 0

    def clear_history(self, chat_id):
        cid = str(chat_id or "_anon")
        with self._lock:
            self._conn.execute("DELETE FROM messages WHERE chat_id = ?", (cid,))
            self._conn.execute("DELETE FROM summaries WHERE chat_id = ?", (cid,))
            self._conn.commit()

    # ---- Rolling Summary ----

    def get_summary(self, chat_id):
        cid = str(chat_id or "_anon")
        with self._lock:
            row = self._conn.execute("SELECT summary FROM summaries WHERE chat_id = ?", (cid,)).fetchone()
        return row["summary"] if row else ""

    def set_summary(self, chat_id, summary):
        cid = str(chat_id or "_anon")
        clean = (summary or "").strip()[:1500]
        if not clean:
            return
        with self._lock:
            self._conn.execute(
                """INSERT INTO summaries (chat_id, summary, updated_ts) VALUES (?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET summary=excluded.summary, updated_ts=excluded.updated_ts""",
                (cid, clean, time.time()),
            )
            self._conn.commit()

    # ---- Long-term Facts ----

    def save_fact(self, chat_id, fact):
        cid = str(chat_id or "_anon")
        clean = " ".join((fact or "").split())[:220]
        if len(clean) < 3:
            return False
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO facts (chat_id, fact, ts) VALUES (?, ?, ?)",
                (cid, clean, time.time()),
            )
            # Cap at 20 facts per user.
            self._conn.execute(
                """DELETE FROM facts WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM facts WHERE chat_id = ? ORDER BY id DESC LIMIT 20
                )""",
                (cid, cid),
            )
            self._conn.commit()
        return True

    def list_facts(self, chat_id, limit=15):
        cid = str(chat_id or "_anon")
        with self._lock:
            rows = self._conn.execute(
                "SELECT fact FROM facts WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
                (cid, int(limit)),
            ).fetchall()
        return [r["fact"] for r in rows]

    def clear_facts(self, chat_id):
        cid = str(chat_id or "_anon")
        with self._lock:
            self._conn.execute("DELETE FROM facts WHERE chat_id = ?", (cid,))
            self._conn.commit()

    # ---- User Preferences ----

    def get_prefs(self, chat_id):
        cid = str(chat_id or "_anon")
        with self._lock:
            row = self._conn.execute(
                "SELECT mode, dialect, voice_pref FROM prefs WHERE chat_id = ?", (cid,)
            ).fetchone()
        if not row:
            return {"mode": "balanced", "dialect": "gulf", "voice_pref": "auto"}
        return {"mode": row["mode"], "dialect": row["dialect"], "voice_pref": row["voice_pref"]}

    def set_prefs(self, chat_id, mode=None, dialect=None, voice_pref=None):
        cid = str(chat_id or "_anon")
        cur = self.get_prefs(cid)
        if mode in ("fast", "balanced", "deep"):
            cur["mode"] = mode
        if dialect in ("gulf", "fusha", "auto"):
            cur["dialect"] = dialect
        if voice_pref in ("auto", "always", "never"):
            cur["voice_pref"] = voice_pref
        with self._lock:
            self._conn.execute(
                """INSERT INTO prefs (chat_id, mode, dialect, voice_pref, updated_ts)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                   mode=excluded.mode, dialect=excluded.dialect,
                   voice_pref=excluded.voice_pref, updated_ts=excluded.updated_ts""",
                (cid, cur["mode"], cur["dialect"], cur["voice_pref"], time.time()),
            )
            self._conn.commit()
        return cur

    # ---- Product Store (persistent replacement for STORE product fields) ----

    def set_product(self, chat_id, title="", price="", description=""):
        cid = str(chat_id or "")
        if not cid:
            return
        with self._lock:
            self._conn.execute(
                """INSERT INTO product_store (chat_id, title, price, description, ts)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                   title=excluded.title, price=excluded.price,
                   description=excluded.description, ts=excluded.ts""",
                (cid, title or "", price or "", description or "", time.time()),
            )
            self._conn.commit()

    def get_product(self, chat_id, pop=False, ttl=3600):
        cid = str(chat_id or "")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT title, price, description, ts FROM product_store WHERE chat_id = ?", (cid,)
            ).fetchone()
            if not row or now - row["ts"] > ttl:
                if row:
                    self._conn.execute("DELETE FROM product_store WHERE chat_id = ?", (cid,))
                    self._conn.commit()
                return None
            if pop:
                self._conn.execute("DELETE FROM product_store WHERE chat_id = ?", (cid,))
                self._conn.commit()
            return {
                "title": row["title"],
                "price": row["price"],
                "description": row["description"],
                "ts": row["ts"],
            }

    # ---- Pending Vision Product (awaiting price) ----

    def set_pending_vision(self, chat_id, title, description, voiceover, product):
        cid = str(chat_id or "")
        if not cid:
            return
        with self._lock:
            self._conn.execute(
                """INSERT INTO pending_vision (chat_id, title, description, voiceover, product, ts)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                   title=excluded.title, description=excluded.description,
                   voiceover=excluded.voiceover, product=excluded.product, ts=excluded.ts""",
                (cid, title or "", description or "", voiceover or "", product or "", time.time()),
            )
            self._conn.commit()

    def get_pending_vision(self, chat_id, pop=False, ttl=1800):
        cid = str(chat_id or "")
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT title, description, voiceover, product, ts FROM pending_vision WHERE chat_id = ?",
                (cid,),
            ).fetchone()
            if not row or now - row["ts"] > ttl:
                if row:
                    self._conn.execute("DELETE FROM pending_vision WHERE chat_id = ?", (cid,))
                    self._conn.commit()
                return None
            if pop:
                self._conn.execute("DELETE FROM pending_vision WHERE chat_id = ?", (cid,))
                self._conn.commit()
            return {
                "title": row["title"],
                "description": row["description"],
                "voiceover": row["voiceover"],
                "product": row["product"],
                "ts": row["ts"],
            }

    # ---- Ad History & Metrics ----

    def record_ad(self, title, price, status, template="v2", duration=10, has_voice=False):
        with self._lock:
            self._conn.execute(
                """INSERT INTO ad_runs (title, price, status, template, duration, has_voice, ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ((title or "")[:120], (price or "")[:60], (status or "")[:40],
                 (template or "v2")[:10], int(duration or 10), 1 if has_voice else 0, time.time()),
            )
            self._conn.execute(
                "DELETE FROM ad_runs WHERE id NOT IN (SELECT id FROM ad_runs ORDER BY id DESC LIMIT 100)"
            )
            self._conn.commit()

    def recent_ads(self, limit=10):
        with self._lock:
            rows = self._conn.execute(
                "SELECT title, price, status, template, duration, has_voice, ts FROM ad_runs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "title": r["title"],
                "price": r["price"],
                "status": r["status"],
                "template": r["template"],
                "duration": r["duration"],
                "has_voice": bool(r["has_voice"]),
                "when": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(r["ts"])),
            }
            for r in rows
        ]

    def record_metric(self, key, elapsed_ms=0):
        with self._lock:
            self._conn.execute(
                """INSERT INTO metrics (key, count, total_ms) VALUES (?, 1, ?)
                   ON CONFLICT(key) DO UPDATE SET count = count + 1, total_ms = total_ms + excluded.total_ms""",
                (str(key)[:60], max(0, int(elapsed_ms or 0))),
            )
            self._conn.commit()

    def stats(self):
        with self._lock:
            msg_count = self._conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
            chat_count = self._conn.execute("SELECT COUNT(DISTINCT chat_id) AS n FROM messages").fetchone()["n"]
            fact_count = self._conn.execute("SELECT COUNT(*) AS n FROM facts").fetchone()["n"]
            ad_count = self._conn.execute("SELECT COUNT(*) AS n FROM ad_runs").fetchone()["n"]
            rows = self._conn.execute("SELECT key, count, total_ms FROM metrics").fetchall()
        metrics = {}
        for r in rows:
            cnt = int(r["count"])
            metrics[r["key"]] = {
                "count": cnt,
                "avg_ms": round(int(r["total_ms"]) / cnt) if cnt else 0,
            }
        return {
            "messages": int(msg_count),
            "conversations": int(chat_count),
            "facts": int(fact_count),
            "ads_rendered": int(ad_count),
            "metrics": metrics,
        }


    # ---- MCP Server Registry (stores metadata + auth_env name only, never raw secrets) ----

    def upsert_mcp_server(self, name, url, auth_env="", enabled=True, note=""):
        clean_name = "".join(c for c in str(name or "").strip().lower() if c.isalnum() or c in ("-", "_"))[:40]
        clean_url = str(url or "").strip()[:350]
        clean_env = "".join(c for c in str(auth_env or "").strip() if c.isalnum() or c == "_")[:64]
        if not clean_name or not clean_url:
            raise ValueError("name and url required")
        with self._lock:
            self._conn.execute(
                """INSERT INTO mcp_servers (name, url, auth_env, enabled, note, updated_ts)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                   url=excluded.url, auth_env=excluded.auth_env,
                   enabled=excluded.enabled, note=excluded.note, updated_ts=excluded.updated_ts""",
                (clean_name, clean_url, clean_env, 1 if enabled else 0, str(note or "")[:160], time.time()),
            )
            self._conn.commit()
        return clean_name

    def list_mcp_servers(self):
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, url, auth_env, enabled, note, updated_ts FROM mcp_servers ORDER BY name ASC"
            ).fetchall()
        return [
            {
                "name": r["name"],
                "url": r["url"],
                "auth_env": r["auth_env"],
                "enabled": bool(r["enabled"]),
                "note": r["note"],
                "updated_ts": r["updated_ts"],
            }
            for r in rows
        ]

    def toggle_mcp_server(self, name, enabled):
        clean_name = str(name or "").strip().lower()
        with self._lock:
            self._conn.execute(
                "UPDATE mcp_servers SET enabled = ?, updated_ts = ? WHERE name = ?",
                (1 if enabled else 0, time.time(), clean_name),
            )
            self._conn.commit()

    def delete_mcp_server(self, name):
        clean_name = str(name or "").strip().lower()
        with self._lock:
            self._conn.execute("DELETE FROM mcp_servers WHERE name = ?", (clean_name,))
            self._conn.commit()


CACHE = TTLCache(max_items=256)
