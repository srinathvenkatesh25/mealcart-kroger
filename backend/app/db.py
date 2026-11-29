"""Database access: SQLite locally and in tests, Supabase Postgres when hosted. No ORM.

Every query is written once with `?` placeholders. `_connect()` runs it on SQLite (aiosqlite) or, when
DATABASE_URL is set, on Postgres (psycopg 3, through Supabase's connection pooler); the few statements the
two dialects spell differently go through `_upsert()` and `_insert_ignore()`.

Both schemas use the same column types: timestamps are ISO-8601 text and JSON is text, so the code sees the
same values either way. Every domain table carries user_id (directly or via its run).
"""

import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from app.config import get_settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id),
  status TEXT NOT NULL,              -- running | awaiting_hitl | cart_ready | needs_attention | failed
  meal_spec_json TEXT NOT NULL,
  meal_plan_json TEXT,
  grocery_list_json TEXT,
  cart_report_json TEXT,
  nutrition_json TEXT,               -- per-day and per-meal calories/macros, for display
  error TEXT,
  llm_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_user ON runs(user_id, created_at);

CREATE TABLE IF NOT EXISTS usda_cache (
  query TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  cached_at TEXT NOT NULL
);

-- The user's answers are never stored here.
CREATE TABLE IF NOT EXISTS hitl_events (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES runs(id),
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,              -- open | resolved
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_hitl_events_run ON hitl_events(run_id, status);

CREATE TABLE IF NOT EXISTS llm_calls (
  id TEXT PRIMARY KEY,
  run_id TEXT,
  purpose TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  cost_usd DOUBLE PRECISION NOT NULL,
  latency_ms INTEGER,                -- request to last token, for this model's answer
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_run ON llm_calls(run_id);

CREATE TABLE IF NOT EXISTS price_history (
  user_id TEXT NOT NULL,
  item TEXT NOT NULL,
  product_name TEXT NOT NULL,
  pack_grams DOUBLE PRECISION NOT NULL,
  unit_price_usd DOUBLE PRECISION NOT NULL,
  seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history_item ON price_history(user_id, item);

-- Kroger search results per (store, term): the API's daily limits are per app, so repeats are reused.
CREATE TABLE IF NOT EXISTS kroger_cache (
  key TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  cached_at DOUBLE PRECISION NOT NULL   -- unix time
);

-- What was sent to a Kroger cart. Kroger's cart API is add-only and can't be read back, so this is the
-- only record, and it is how a second send of the same items is caught before it happens.
CREATE TABLE IF NOT EXISTS cart_sends (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  item TEXT NOT NULL,
  upc TEXT NOT NULL,
  product_name TEXT NOT NULL,
  quantity INTEGER NOT NULL,
  sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cart_sends_user ON cart_sends(user_id, sent_at);

-- Each user's Kroger sign-in, encrypted by the API before it is stored (kroger.TokenStore).
CREATE TABLE IF NOT EXISTS kroger_tokens (
  user_id TEXT PRIMARY KEY REFERENCES users(id),
  token_ciphertext TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Kroger sign-in in progress: the OAuth state ties Kroger's callback to the user who started it.
CREATE TABLE IF NOT EXISTS oauth_states (
  state TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at DOUBLE PRECISION NOT NULL
);
"""

TABLES = ("users", "runs", "usda_cache", "hitl_events", "llm_calls", "price_history", "kroger_cache",
          "cart_sends", "kroger_tokens", "oauth_states")


# --- connections ------------------------------------------------------------------------------
def _pg_url() -> str:
    return get_settings().database_url


_pool = None


async def _pg_pool():
    """One connection pool per process. prepare_threshold=0 keeps it safe behind Supabase's pooler."""
    global _pool
    if _pool is None:
        from psycopg_pool import AsyncConnectionPool
        _pool = AsyncConnectionPool(_pg_url(), min_size=1, max_size=5, open=False,
                                    kwargs={"prepare_threshold": 0})
        await _pool.open()
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


class _Conn:
    """The handful of operations the queries below need, on either database."""

    def __init__(self, raw, pg: bool):
        self.raw, self.pg = raw, pg

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.pg else sql

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        await self.raw.execute(self._sql(sql), params)

    async def executemany(self, sql: str, rows: list[Sequence[Any]]) -> None:
        if self.pg:
            async with self.raw.cursor() as cur:
                await cur.executemany(self._sql(sql), rows)
        else:
            await self.raw.executemany(sql, rows)

    async def all(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        if self.pg:
            async with self.raw.cursor() as cur:
                await cur.execute(self._sql(sql), params)
                return [tuple(r) for r in await cur.fetchall()]
        async with self.raw.execute(sql, params) as cur:
            return [tuple(r) for r in await cur.fetchall()]

    async def one(self, sql: str, params: Sequence[Any] = ()) -> tuple | None:
        rows = await self.all(sql, params)
        return rows[0] if rows else None

    async def one_dict(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        if self.pg:
            from psycopg.rows import dict_row
            async with self.raw.cursor(row_factory=dict_row) as cur:
                await cur.execute(self._sql(sql), params)
                return await cur.fetchone()
        self.raw.row_factory = aiosqlite.Row
        async with self.raw.execute(sql, params) as cur:
            row = await cur.fetchone()
        self.raw.row_factory = None
        return dict(row) if row else None


@asynccontextmanager
async def _connect() -> AsyncIterator[_Conn]:
    """A connection with one transaction: committed when the block ends without an error."""
    if _pg_url():
        pool = await _pg_pool()
        async with pool.connection() as raw:            # commits on success, rolls back on error
            yield _Conn(raw, pg=True)
        return
    async with aiosqlite.connect(get_settings().database_path) as raw:
        yield _Conn(raw, pg=False)
        await raw.commit()


def _upsert(conn: _Conn, table: str, cols: Sequence[str], key: str) -> str:
    marks = ", ".join("?" for _ in cols)
    if not conn.pg:
        return f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({marks})"
    updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != key)
    return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks}) ON CONFLICT ({key}) DO UPDATE SET {updates}"


def _insert_ignore(conn: _Conn, table: str, cols: Sequence[str]) -> str:
    marks = ", ".join("?" for _ in cols)
    if not conn.pg:
        return f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({marks})"
    return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({marks}) ON CONFLICT DO NOTHING"


RUN_JSON_FIELDS = ("meal_spec_json", "meal_plan_json", "grocery_list_json", "cart_report_json", "nutrition_json")


def _statements(script: str) -> list[str]:
    """A SQL script as single statements, without `--` comments (the schema has no ';' inside strings)."""
    lines = [line.split("--", 1)[0] for line in script.splitlines()]
    return [st.strip() for st in "\n".join(lines).split(";") if st.strip()]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    """Create what's missing. On Postgres the schema normally comes from the Supabase migration; running it
    here too keeps a fresh database usable. Row-level security is switched on for every table there."""
    settings = get_settings()
    async with _connect() as db:
        if db.pg:
            for statement in _statements(SCHEMA):      # Postgres takes one statement per call
                await db.raw.execute(statement)
            for table in TABLES:
                await db.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        else:
            await db.raw.executescript(SCHEMA)
            # Local databases created before a column existed keep working: add what's missing.
            have = {r[1] for r in await db.all("PRAGMA table_info(runs)")}
            if "nutrition_json" not in have:
                await db.execute("ALTER TABLE runs ADD COLUMN nutrition_json TEXT")
            if "latency_ms" not in {r[1] for r in await db.all("PRAGMA table_info(llm_calls)")}:
                await db.execute("ALTER TABLE llm_calls ADD COLUMN latency_ms INTEGER")
        if not settings.supabase_url:          # local mode: the one built-in user
            await db.execute(_insert_ignore(db, "users", ("id", "created_at")), (settings.single_user_id, _now()))


async def ensure_user(user_id: str) -> None:
    async with _connect() as db:
        await db.execute(_insert_ignore(db, "users", ("id", "created_at")), (user_id, _now()))


async def create_run(user_id: str, meal_spec: dict[str, Any]) -> str:
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    now = _now()
    async with _connect() as db:
        await db.execute(
            "INSERT INTO runs (id, user_id, status, meal_spec_json, created_at, updated_at) "
            "VALUES (?, ?, 'running', ?, ?, ?)",
            (run_id, user_id, json.dumps(meal_spec), now, now),
        )
    return run_id


async def get_run(run_id: str) -> dict[str, Any] | None:
    async with _connect() as db:
        run = await db.one_dict("SELECT * FROM runs WHERE id = ?", (run_id,))
    if run is None:
        return None
    for field in RUN_JSON_FIELDS:
        if run[field] is not None:
            run[field] = json.loads(run[field])
    return run


async def run_owner(run_id: str) -> str | None:
    async with _connect() as db:
        row = await db.one("SELECT user_id FROM runs WHERE id = ?", (run_id,))
    return row[0] if row else None


_UPDATABLE = {"status", "error", "llm_cost_usd", *RUN_JSON_FIELDS}


async def update_run(run_id: str, **fields: Any) -> None:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"cannot update run fields: {sorted(unknown)}")
    values = {k: json.dumps(v) if k in RUN_JSON_FIELDS and v is not None else v for k, v in fields.items()}
    values["updated_at"] = _now()
    assignments = ", ".join(f"{k} = ?" for k in values)
    async with _connect() as db:
        await db.execute(f"UPDATE runs SET {assignments} WHERE id = ?", (*values.values(), run_id))


async def log_hitl_event(run_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist an open HITL event; returns {id, seq}. Seq is per-run, monotonically increasing."""
    event_id = f"hitl_{uuid.uuid4().hex[:12]}"
    async with _connect() as db:
        (seq,) = await db.one("SELECT COALESCE(MAX(seq), 0) + 1 FROM hitl_events WHERE run_id = ?", (run_id,))
        await db.execute(
            "INSERT INTO hitl_events (id, run_id, seq, kind, payload_json, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'open', ?)",
            (event_id, run_id, seq, kind, json.dumps(payload), _now()),
        )
    return {"id": event_id, "seq": seq}


async def resolve_hitl_event(event_id: str) -> None:
    async with _connect() as db:
        await db.execute("UPDATE hitl_events SET status = 'resolved', resolved_at = ? WHERE id = ?",
                         (_now(), event_id))


async def get_open_hitl_event(run_id: str) -> dict[str, Any] | None:
    async with _connect() as db:
        event = await db.one_dict(
            "SELECT * FROM hitl_events WHERE run_id = ? AND status = 'open' ORDER BY seq DESC LIMIT 1", (run_id,))
    if event is None:
        return None
    event["payload"] = json.loads(event.pop("payload_json"))
    return event


async def recover_runs_after_restart() -> list[str]:
    """Runs whose task died with the old server process.

    A run paused at plan_approval is checkpointed and can resume, so it stays awaiting_hitl. Any other
    unfinished run had live state (a question during shopping) and is marked failed with a message to
    start again. Returns the ids of resumable runs.
    """
    async with _connect() as db:
        rows = await db.all(
            "SELECT r.id, (SELECT kind FROM hitl_events h WHERE h.run_id = r.id AND h.status = 'open' "
            " ORDER BY seq DESC LIMIT 1) FROM runs r WHERE r.status IN ('running', 'awaiting_hitl')")
        resumable = [run_id for run_id, kind in rows if kind == "plan_approval"]
        for run_id, kind in rows:
            if kind != "plan_approval":
                await db.execute(
                    "UPDATE runs SET status = 'failed', error = 'interrupted by server restart', updated_at = ? "
                    "WHERE id = ?", (_now(), run_id))
                await db.execute("UPDATE hitl_events SET status = 'resolved', resolved_at = ? "
                                 "WHERE run_id = ? AND status = 'open'", (_now(), run_id))
    return resumable


async def get_usda_cache(query: str) -> dict[str, Any] | None:
    async with _connect() as db:
        row = await db.one("SELECT payload_json FROM usda_cache WHERE query = ?", (query,))
    return json.loads(row[0]) if row else None


async def put_usda_cache(query: str, payload: dict[str, Any]) -> None:
    async with _connect() as db:
        await db.execute(_upsert(db, "usda_cache", ("query", "payload_json", "cached_at"), "query"),
                         (query, json.dumps(payload), _now()))


async def get_kroger_cache(key: str, max_age_s: float) -> dict[str, Any] | None:
    async with _connect() as db:
        row = await db.one("SELECT payload_json, cached_at FROM kroger_cache WHERE key = ?", (key,))
    if row is None or row[1] < time.time() - max_age_s:
        return None
    return json.loads(row[0])


async def put_kroger_cache(key: str, payload: dict[str, Any]) -> None:
    async with _connect() as db:
        await db.execute(_upsert(db, "kroger_cache", ("key", "payload_json", "cached_at"), "key"),
                         (key, json.dumps(payload), time.time()))


async def record_cart_sends(run_id: str, user_id: str, lines: list[tuple[str, str, str, int]]) -> None:
    """lines: (grocery item, upc, product name, quantity) sent to the user's Kroger cart."""
    if not lines:
        return
    now = _now()
    async with _connect() as db:
        await db.executemany(
            "INSERT INTO cart_sends (id, run_id, user_id, item, upc, product_name, quantity, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(uuid.uuid4().hex, run_id, user_id, item, upc, name, qty, now) for item, upc, name, qty in lines])


async def cart_held(user_id: str) -> list[dict[str, Any]]:
    """What MealCart's sends add up to per product: sends minus removals, only what's still positive.

    Kroger's cart can't be read, so this is MealCart's own view; it knows nothing about items the user
    added or removed on kroger.com.
    """
    async with _connect() as db:
        rows = await db.all(
            "SELECT upc, MAX(product_name), MAX(item), SUM(quantity), MAX(sent_at) FROM cart_sends "
            "WHERE user_id = ? GROUP BY upc HAVING SUM(quantity) > 0 ORDER BY MAX(sent_at)", (user_id,))
    return [{"upc": u, "product_name": n, "item": i, "quantity": int(q), "last_sent": t} for u, n, i, q, t in rows]


async def recent_cart_sends(user_id: str, since_iso: str) -> list[dict[str, Any]]:
    async with _connect() as db:
        rows = await db.all(
            "SELECT run_id, item, upc, product_name, quantity, sent_at FROM cart_sends "
            "WHERE user_id = ? AND sent_at >= ? ORDER BY sent_at", (user_id, since_iso))
    keys = ("run_id", "item", "upc", "product_name", "quantity", "sent_at")
    return [dict(zip(keys, r)) for r in rows]


async def llm_usage(run_id: str) -> dict[str, Any]:
    """AI calls made for one run: totals, and a per-model breakdown."""
    async with _connect() as db:
        rows = await db.all(
            "SELECT model, COUNT(*), SUM(input_tokens), SUM(output_tokens), SUM(cost_usd), AVG(latency_ms) "
            "FROM llm_calls WHERE run_id = ? GROUP BY model ORDER BY MIN(created_at)", (run_id,))
    models = [{"model": m, "calls": int(n), "tokens": int((tin or 0) + (tout or 0)),
               "avg_latency_ms": round(float(lat)) if lat is not None else None}
              for m, n, tin, tout, _, lat in rows]
    return {
        "calls": int(sum(r[1] for r in rows)),
        "input_tokens": int(sum(r[2] or 0 for r in rows)),
        "output_tokens": int(sum(r[3] or 0 for r in rows)),
        "cost_usd": round(float(sum(r[4] or 0 for r in rows)), 4),
        "models": models,
    }


async def record_price(user_id: str, item: str, product_name: str, pack_grams: float,
                       unit_price_usd: float) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO price_history (user_id, item, product_name, pack_grams, unit_price_usd, seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (user_id, item, product_name, pack_grams, unit_price_usd, _now()))


async def latest_prices(user_id: str) -> dict[str, tuple[float, float]]:
    """Most recent (pack_grams, unit_price_usd) per item, from earlier carts."""
    async with _connect() as db:
        rows = await db.all(
            "SELECT item, pack_grams, unit_price_usd FROM price_history WHERE user_id = ? ORDER BY seen_at",
            (user_id,))
    return {item: (grams, price) for item, grams, price in rows}  # later rows win


async def log_llm_call(
    run_id: str | None, purpose: str, model: str, input_tokens: int, output_tokens: int, cost_usd: float,
    latency_ms: int | None = None,
) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT INTO llm_calls (id, run_id, purpose, model, input_tokens, output_tokens, cost_usd, latency_ms, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, run_id, purpose, model, input_tokens, output_tokens, cost_usd, latency_ms, _now()))
        if run_id is not None:
            await db.execute("UPDATE runs SET llm_cost_usd = llm_cost_usd + ?, updated_at = ? WHERE id = ?",
                             (cost_usd, _now(), run_id))


# --- Kroger sign-in ---------------------------------------------------------------------------
async def get_kroger_token(user_id: str) -> str | None:
    """The user's encrypted Kroger tokens (ciphertext; kroger.TokenStore decrypts)."""
    async with _connect() as db:
        row = await db.one("SELECT token_ciphertext FROM kroger_tokens WHERE user_id = ?", (user_id,))
    return row[0] if row else None


async def put_kroger_token(user_id: str, ciphertext: str) -> None:
    async with _connect() as db:
        await db.execute(_insert_ignore(db, "users", ("id", "created_at")), (user_id, _now()))
        await db.execute(_upsert(db, "kroger_tokens", ("user_id", "token_ciphertext", "updated_at"), "user_id"),
                         (user_id, ciphertext, _now()))


async def delete_kroger_token(user_id: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM kroger_tokens WHERE user_id = ?", (user_id,))


OAUTH_STATE_TTL_S = 600


async def put_oauth_state(state: str, user_id: str) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM oauth_states WHERE created_at < ?", (time.time() - OAUTH_STATE_TTL_S,))
        await db.execute("INSERT INTO oauth_states (state, user_id, created_at) VALUES (?, ?, ?)",
                         (state, user_id, time.time()))


async def take_oauth_state(state: str) -> str | None:
    """The user who started this Kroger sign-in, once; None if unknown or older than 10 minutes."""
    async with _connect() as db:
        row = await db.one("SELECT user_id, created_at FROM oauth_states WHERE state = ?", (state,))
        await db.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
    if row is None or row[1] < time.time() - OAUTH_STATE_TTL_S:
        return None
    return row[0]
