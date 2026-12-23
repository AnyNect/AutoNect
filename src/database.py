import sqlite3
import json
from pathlib import Path
from typing import Optional, List, Dict

DB_PATH = Path("data/autonect.db")

def get_db():
    """Return a database connection and ensure tables exist."""
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    _init_db(conn)
    return conn

def _init_db(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chats (
            id TEXT PRIMARY KEY,
            deepseek_url TEXT,
            name TEXT,
            pinned INTEGER DEFAULT 0,
            is_custom_name INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Ensure the column exists (for existing databases)
    try:
        conn.execute("ALTER TABLE chats ADD COLUMN is_custom_name INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Provider lock (2026-12-08): a chat is bound to one AI provider at
    # creation and keeps it for life.
    try:
        conn.execute("ALTER TABLE chats ADD COLUMN provider TEXT DEFAULT 'deepseek'")
    except sqlite3.OperationalError:
        pass  # column already exists

    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE,
            role TEXT CHECK(role IN ('user', 'assistant')),
            content TEXT,
            thinking TEXT,
            commands_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Token/cost usage per assistant message (2026-12-09). Nullable so
    # old rows and user rows simply have no usage attached.
    for col, decl in (
        ("tokens_input", "INTEGER"),
        ("tokens_output", "INTEGER"),
        ("tokens_thinking", "INTEGER"),
        ("cost_usd", "REAL"),
        ("usage_provider", "TEXT"),
        ("usage_model", "TEXT"),
    ):
        try:
            conn.execute(f"ALTER TABLE messages ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError:
            pass  # already present
    # Text sent to the provider that is NOT stored as a message
    # (command outputs, attached files). The conversation the model sees
    # includes these on every later turn, so the usage counter must know
    # their size (2026-12-10).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS context_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT REFERENCES chats(id) ON DELETE CASCADE,
            source TEXT,
            chars INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ctx_chat ON context_events(chat_id)")
    # Which chat continued which (automatic handoff).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS handoffs (
            new_chat_id TEXT PRIMARY KEY,
            old_chat_id TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(chat_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_created_at ON messages(created_at)")
    conn.commit()

# ── Chat CRUD ──

def upsert_chat(chat_id: str, deepseek_url: Optional[str] = None, name: Optional[str] = None, pinned: Optional[bool] = None, is_custom_name: Optional[bool] = None, provider: Optional[str] = None):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM chats WHERE id = ?", (chat_id,))
    if cur.fetchone() is None:
        cur.execute(
            "INSERT INTO chats (id, deepseek_url, name, pinned, is_custom_name, provider) VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, deepseek_url, name or f"Chat {chat_id[:8]}", 1 if pinned else 0, 1 if is_custom_name else 0, provider or "deepseek")
        )
    else:
        updates = []
        params = []
        if deepseek_url is not None:
            updates.append("deepseek_url = ?")
            params.append(deepseek_url)
        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if pinned is not None:
            updates.append("pinned = ?")
            params.append(1 if pinned else 0)
        if is_custom_name is not None:
            updates.append("is_custom_name = ?")
            params.append(1 if is_custom_name else 0)
        if provider is not None:
            updates.append("provider = ?")
            params.append(provider)
        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            params.append(chat_id)
            cur.execute(f"UPDATE chats SET {', '.join(updates)} WHERE id = ?", params)
    conn.commit()
    conn.close()

def chat_exists(chat_id: str) -> bool:
    """Return True if a chat row with this id exists.

    Used by /api/chat to decide new-vs-existing without relying on
    in-memory state, which resets on every server restart.
    """
    if not chat_id:
        return False
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM chats WHERE id = ?", (chat_id,))
    exists = cur.fetchone() is not None
    conn.close()
    return exists

def get_chat_by_url(url_fragment: str):
    """Return the chat whose deepseek_url contains url_fragment.

    Used by title sync to attribute a DOM event to the correct row
    regardless of which chat the sidebar happens to be highlighting.
    """
    if not url_fragment:
        return None
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM chats WHERE deepseek_url LIKE ? LIMIT 1",
        ("%" + url_fragment + "%",)
    )
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def get_chat_list():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT c.id, c.name, c.pinned, c.deepseek_url, c.updated_at, c.is_custom_name,
               COALESCE(c.provider, 'deepseek') AS provider,
               (SELECT content FROM messages WHERE chat_id = c.id ORDER BY created_at DESC LIMIT 1) AS last_message,
               (SELECT COALESCE(SUM(cost_usd),0) FROM messages WHERE chat_id = c.id) AS cost_usd,
               (SELECT COALESCE(SUM(tokens_input),0) FROM messages WHERE chat_id = c.id) AS tokens_input,
               (SELECT COALESCE(SUM(tokens_output),0) FROM messages WHERE chat_id = c.id) AS tokens_output
        FROM chats c
        ORDER BY c.pinned DESC, c.updated_at DESC
    """)
    rows = cur.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def get_chat(chat_id: str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM chats WHERE id = ?", (chat_id,))
    chat = cur.fetchone()
    if not chat:
        conn.close()
        return None
    cur.execute("SELECT * FROM messages WHERE chat_id = ? ORDER BY created_at ASC", (chat_id,))
    messages = [dict(row) for row in cur.fetchall()]
    conn.close()
    return {**dict(chat), "messages": messages}


def backfill_usage() -> int:
    """Recompute token/cost for EVERY assistant message by replaying each
    chat cumulatively (2026-12-10 fix).

    The old version paired each reply with one preceding user message and
    priced the input as that single message -- under-reporting long chats
    by orders of magnitude (a 400-turn session reported ~320 tok in). The
    API bills the whole conversation every turn, so input = cumulative
    characters already in the chat, output = reply + thinking. Prior
    thinking is NOT re-sent (no `tools` on the web path).

    Idempotent and full-recompute: always writes fresh values, so running
    it repeatedly converges. Returns the number of rows updated.
    """
    try:
        from src.text.pricing import usage_for
    except Exception:
        return 0
    conn = get_db()
    provider_by_chat = {
        r["id"]: (r["provider"] or "deepseek")
        for r in conn.execute("SELECT id, COALESCE(provider,'deepseek') AS provider FROM chats")
    }
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
    think = "thinking" if "thinking" in cols else "NULL"
    rows = conn.execute(
        f"SELECT id, chat_id, role, content, {think} AS thinking, created_at, "
        "'msg' AS kind FROM messages ORDER BY chat_id, id"
    ).fetchall()
    try:
        events = conn.execute(
            "SELECT chat_id, chars, created_at, 'evt' AS kind "
            "FROM context_events ORDER BY chat_id, id"
        ).fetchall()
    except sqlite3.OperationalError:
        events = []
    # Interleave messages and context events by timestamp so injected
    # output (command / file) is charged to every later turn, exactly as
    # the live path does (2026-12-10).
    combined = {}
    for r in rows:
        combined.setdefault(r["chat_id"], []).append(
            (r["created_at"] or "", 0, "msg", r))
    for e in events:
        combined.setdefault(e["chat_id"], []).append(
            (e["created_at"] or "", 1, "evt", e))
    ctx = {}
    updates = []
    for cid, items in combined.items():
        items.sort(key=lambda x: (x[0], x[1]))
        for _, _, kind, r in items:
            if kind == "evt":
                ctx[cid] = ctx.get(cid, 0) + int(r["chars"] or 0)
                continue
            c = r["content"] or ""
            if r["role"] == "user":
                ctx[cid] = ctx.get(cid, 0) + len(c)
            elif r["role"] == "assistant":
                t = (r["thinking"] or "") if "thinking" in cols else ""
                prov = provider_by_chat.get(cid, "deepseek")
                u = usage_for("", c, t, prov, prior_chars=ctx.get(cid, 0))
                updates.append((u["tokens_input"], u["tokens_output"], u["tokens_thinking"],
                                u["cost_usd"], u["provider"], u["model"], r["id"]))
                ctx[cid] = ctx.get(cid, 0) + len(c)
    if updates:
        conn.executemany(
            "UPDATE messages SET tokens_input=?, tokens_output=?, tokens_thinking=?, "
            "cost_usd=?, usage_provider=?, usage_model=? WHERE id=?",
            updates,
        )
        conn.commit()
    conn.close()
    return len(updates)


def record_context(chat_id: Optional[str], source: str, text: Optional[str]) -> None:
    """Record text sent to the provider that is NOT stored as a message
    (command output, attached-file body). chars only -- the body itself is
    not duplicated here. No-op when there is no chat to attach it to.
    """
    if not chat_id or not text:
        return
    conn = get_db()
    conn.execute(
        "INSERT INTO context_events (chat_id, source, chars) VALUES (?, ?, ?)",
        (chat_id, source, len(text)),
    )
    conn.commit()
    conn.close()


def chat_context_chars(chat_id: str) -> int:
    """Total characters already stored in a chat, EXCLUDING thinking.

    This is what a fresh API turn re-sends as context: user text, command
    outputs / attached files (stored as user messages), and prior replies.
    Prior thinking is not re-sent (no `tools` on the web path). Used to
    price the cumulative input of the next turn (2026-12-10 fix).
    """
    conn = get_db()
    row = conn.execute(
        "SELECT COALESCE(SUM(LENGTH(content)),0) AS n FROM messages WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    try:
        ev = conn.execute(
            "SELECT COALESCE(SUM(chars),0) AS n FROM context_events WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        ev = {"n": 0}
    conn.close()
    return int(row["n"] or 0) + int(ev["n"] or 0)


def add_handoff(old_chat_id: str, new_chat_id: str) -> None:
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO handoffs (new_chat_id, old_chat_id) "
                 "VALUES (?, ?)", (new_chat_id, old_chat_id))
    conn.commit()
    conn.close()


def handoff_parent(chat_id: str) -> Optional[str]:
    conn = get_db()
    row = conn.execute("SELECT old_chat_id FROM handoffs WHERE new_chat_id = ?",
                       (chat_id,)).fetchone()
    conn.close()
    return row["old_chat_id"] if row else None


def _count_messages(chat_id: str, role: str) -> int:
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE chat_id = ? "
                       "AND role = ?", (chat_id, role)).fetchone()
    conn.close()
    return row["n"]


def reply_count(chat_id: str) -> int:
    return _count_messages(chat_id, "assistant")


def handoff_chain(chat_id: str) -> int:
    """How many handoffs led here without the user sending a message."""
    n, seen = 0, set()
    while chat_id and chat_id not in seen:
        seen.add(chat_id)
        parent = handoff_parent(chat_id)
        if not parent or _count_messages(chat_id, "user"):
            break
        n += 1
        chat_id = parent
    return n


def recent_reply_chars(chat_id: str, replies: int = 2) -> int:
    conn = get_db()
    rows = conn.execute(
        "SELECT LENGTH(content) AS n FROM messages WHERE chat_id = ? "
        "AND role = 'assistant' ORDER BY id DESC LIMIT ?",
        (chat_id, replies)).fetchall()
    conn.close()
    return sum(r["n"] or 0 for r in rows) if len(rows) == replies else 0


def get_chat_provider(chat_id: str) -> str:
    """The provider a chat is locked to. Defaults to deepseek."""
    conn = get_db()
    cur = conn.execute("SELECT provider FROM chats WHERE id = ?", (chat_id,))
    row = cur.fetchone()
    return (row["provider"] if row and row["provider"] else "deepseek")


def update_chat(chat_id: str, name: Optional[str] = None, pinned: Optional[bool] = None):
    conn = get_db()
    cur = conn.cursor()
    updates = []
    params = []
    if name is not None:
        updates.append("name = ?")
        params.append(name)
        # When name is updated via this function, we assume it's a custom name
        updates.append("is_custom_name = 1")
    if pinned is not None:
        updates.append("pinned = ?")
        params.append(1 if pinned else 0)
    if updates:
        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.append(chat_id)
        cur.execute(f"UPDATE chats SET {', '.join(updates)} WHERE id = ?", params)
        conn.commit()
    conn.close()

def update_chat_name(chat_id: str, name: str):
    """Update only the chat name and mark it as custom."""
    conn = get_db()
    conn.execute(
        "UPDATE chats SET name = ?, is_custom_name = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (name, chat_id)
    )
    conn.commit()
    conn.close()

def delete_chat(chat_id: str):
    conn = get_db()
    conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
    conn.commit()
    conn.close()

# ── Messages ──

def add_message(chat_id: str, role: str, content: str, thinking: Optional[str] = None, commands: Optional[List[Dict]] = None, usage: Optional[Dict] = None):
    conn = get_db()
    # Guard (2026-12-16): never store a truly blank row, and never store
    # a consecutive duplicate assistant reply. A retried feedback POST
    # after a server restart, or a re-extracted response, used to store
    # the same answer again -- bloating the re-sent context and the
    # usage counter (a 10x identical run wasted ~38k input tokens).
    if (not (content or "").strip() and not (thinking or "").strip()
            and not commands):
        conn.close()
        return
    if role == "assistant" and (content or "").strip():
        # Compare only with the IMMEDIATELY previous message in the chat
        # (any role). Comparing against the last assistant message across
        # an intervening user turn would wrongly drop a legitimate repeat.
        prev = conn.execute(
            "SELECT role, content FROM messages WHERE chat_id = ? "
            "ORDER BY id DESC LIMIT 1", (chat_id,)
        ).fetchone()
        if (prev and prev["role"] == "assistant"
                and prev["content"] == content):
            conn.close()
            return
    commands_json = json.dumps(commands) if commands else None
    conn.execute(
        "INSERT INTO messages (chat_id, role, content, thinking, commands_json, "
        "tokens_input, tokens_output, tokens_thinking, cost_usd, usage_provider, usage_model) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            chat_id, role, content, thinking, commands_json,
            (usage or {}).get("tokens_input"),
            (usage or {}).get("tokens_output"),
            (usage or {}).get("tokens_thinking"),
            (usage or {}).get("cost_usd"),
            (usage or {}).get("provider"),
            (usage or {}).get("model"),
        )
    )
    conn.execute("UPDATE chats SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (chat_id,))
    conn.commit()
    conn.close()


def get_chat_usage(chat_id: str) -> Dict:
    """Sum token/cost usage across a chat's assistant messages."""
    conn = get_db()
    row = conn.execute(
        "SELECT COALESCE(SUM(tokens_input),0) AS ti, "
        "COALESCE(SUM(tokens_output),0) AS to_, "
        "COALESCE(SUM(tokens_thinking),0) AS th, "
        "COALESCE(SUM(cost_usd),0) AS cost, "
        "(SELECT usage_provider FROM messages WHERE chat_id=? AND usage_provider IS NOT NULL ORDER BY id DESC LIMIT 1) AS provider, "
        "(SELECT usage_model FROM messages WHERE chat_id=? AND usage_model IS NOT NULL ORDER BY id DESC LIMIT 1) AS model "
        "FROM messages WHERE chat_id=?",
        (chat_id, chat_id, chat_id),
    ).fetchone()
    conn.close()
    return {
        "tokens_input": row["ti"],
        "tokens_output": row["to_"],
        "tokens_thinking": row["th"],
        "cost_usd": round(row["cost"], 6),
        "provider": row["provider"],
        "model": row["model"],
        # 2026-12-16: current context size in chars. The web provider
        # re-bills the WHOLE conversation every turn, so this -- not the
        # sum above -- is what the next turn costs. Drives the "start a
        # new chat" advisory in the footer.
        "context_chars": chat_context_chars(chat_id),
    }