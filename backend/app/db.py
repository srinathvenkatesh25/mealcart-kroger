"""SQLite access. No ORM: small async helpers over aiosqlite.

Every domain table carries user_id (directly or via its run) so multi-user is
a data change, not a schema change.
"""

import json
import time
import uuid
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
  llm_cost_usd REAL NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usda_cache (
  query TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  cached_at TEXT NOT NULL
);

-- The user's response value is never stored here (codes/passwords are secrets).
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

CREATE TABLE IF NOT EXISTS llm_calls (
  id TEXT PRIMARY KEY,
  run_id TEXT,
  purpose TEXT NOT NULL,
  model TEXT NOT NULL,
  input_tokens INTEGER NOT NULL,
  output_tokens INTEGER NOT NULL,
  cost_usd REAL NOT NULL,
  latency_ms INTEGER,                -- request to last token, for this model's answer
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_history (
  user_id TEXT NOT NULL,
  item TEXT NOT NULL,
  product_name TEXT NOT NULL,
  pack_grams REAL NOT NULL,
  unit_price_usd REAL NOT NULL,
  seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history_item ON price_history(user_id, item);

-- Kroger search results per (store, term): the API's daily limits are per app, so repeats are reused.
CREATE TABLE IF NOT EXISTS kroger_cache (
  key TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  cached_at REAL NOT NULL            -- unix time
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
"""

RUN_JSON_FIELDS = ("meal_spec_json", "meal_plan_json", "grocery_list_json", "cart_report_json", "nutrition_json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path() -> str:
    return get_settings().database_path


async def init_db() -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.executescript(SCHEMA)
        # Databases created before a column existed keep working: add what's missing.
        async with db.execute("PRAGMA table_info(runs)") as cur:
            have = {row[1] for row in await cur.fetchall()}
        if "nutrition_json" not in have:
            await db.execute("ALTER TABLE runs ADD COLUMN nutrition_json TEXT")
        async with db.execute("PRAGMA table_info(llm_calls)") as cur:
            if "latency_ms" not in {row[1] for row in await cur.fetchall()}:
                await db.execute("ALTER TABLE llm_calls ADD COLUMN latency_ms INTEGER")
        await db.execute(
            "INSERT OR IGNORE INTO users (id, created_at) VALUES (?, ?)",
            (get_settings().single_user_id, _now()),
        )
        await db.commit()


async def create_run(user_id: str, meal_spec: dict[str, Any]) -> str:
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    now = _now()
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(
            "INSERT INTO runs (id, user_id, status, meal_spec_json, created_at, updated_at) "
            "VALUES (?, ?, 'running', ?, ?, ?)",
            (run_id, user_id, json.dumps(meal_spec), now, now),
        )
        await db.commit()
    return run_id


async def get_run(run_id: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(_db_path()) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)) as cur:
            row = await cur.fetchone()
    if row is None:
        return None
    run = dict(row)
    for field in RUN_JSON_FIELDS:
        if run[field] is not None:
            run[field] = json.loads(run[field])
    return run


_UPDATABLE = {"status", "error", "llm_cost_usd", *RUN_JSON_FIELDS}


async def update_run(run_id: str, **fields: Any) -> None:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"cannot update run fields: {sorted(unknown)}")
    values = {k: json.dumps(v) if k in RUN_JSON_FIELDS and v is not None else v for k, v in fields.items()}
    values["updated_at"] = _now()
    assignments = ", ".join(f"{k} = ?" for k in values)
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(f"UPDATE runs SET {assignments} WHERE id = ?", (*values.values(), run_id))
        await db.commit()


async def log_hitl_event(run_id: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist an open HITL event; returns {id, seq}. Seq is per-run, monotonically increasing."""
    event_id = f"hitl_{uuid.uuid4().hex[:12]}"
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM hitl_events WHERE run_id = ?", (run_id,)
        ) as cur:
            (seq,) = await cur.fetchone()
        await db.execute(
            "INSERT INTO hitl_events (id, run_id, seq, kind, payload_json, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'open', ?)",
            (event_id, run_id, seq, kind, json.dumps(payload), _now()),
        )
        await db.commit()
    return {"id": event_id, "seq": seq}


async def resolve_hitl_event(event_id: str) -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(
            "UPDATE hitl_events SET status = 'resolved', resolved_at = ? WHERE id = ?",
            (_now(), event_id),
        )
        await db.commit()


async def get_open_hitl_event(run_id: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(_db_path()) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM hitl_events WHERE run_id = ? AND status = 'open' ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        return None
    event = dict(row)
    event["payload"] = json.loads(event.pop("payload_json"))
    return event


async def recover_runs_after_restart() -> list[str]:
    """Runs whose task died with the old server process.

    A run paused at plan_approval is checkpointed and can resume, so it stays
    awaiting_hitl. Any other unfinished run had live state (often an open
    browser) and is marked failed. Returns the ids of resumable runs.
    """
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT r.id, (SELECT kind FROM hitl_events h WHERE h.run_id = r.id AND h.status = 'open' "
            " ORDER BY seq DESC LIMIT 1) FROM runs r WHERE r.status IN ('running', 'awaiting_hitl')"
        ) as cur:
            rows = await cur.fetchall()
        resumable = [run_id for run_id, kind in rows if kind == "plan_approval"]
        for run_id, kind in rows:
            if kind != "plan_approval":
                await db.execute(
                    "UPDATE runs SET status = 'failed', error = 'interrupted by server restart', updated_at = ? "
                    "WHERE id = ?", (_now(), run_id))
                await db.execute("UPDATE hitl_events SET status = 'resolved', resolved_at = ? "
                                 "WHERE run_id = ? AND status = 'open'", (_now(), run_id))
        await db.commit()
    return resumable


async def get_usda_cache(query: str) -> dict[str, Any] | None:
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute("SELECT payload_json FROM usda_cache WHERE query = ?", (query,)) as cur:
            row = await cur.fetchone()
    return json.loads(row[0]) if row else None


async def put_usda_cache(query: str, payload: dict[str, Any]) -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(
            "INSERT OR REPLACE INTO usda_cache (query, payload_json, cached_at) VALUES (?, ?, ?)",
            (query, json.dumps(payload), _now()),
        )
        await db.commit()


async def get_kroger_cache(key: str, max_age_s: float) -> dict[str, Any] | None:
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute("SELECT payload_json, cached_at FROM kroger_cache WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
    if row is None or row[1] < time.time() - max_age_s:
        return None
    return json.loads(row[0])


async def put_kroger_cache(key: str, payload: dict[str, Any]) -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute("INSERT OR REPLACE INTO kroger_cache (key, payload_json, cached_at) VALUES (?, ?, ?)",
                         (key, json.dumps(payload), time.time()))
        await db.commit()


async def record_cart_sends(run_id: str, user_id: str, lines: list[tuple[str, str, str, int]]) -> None:
    """lines: (grocery item, upc, product name, quantity) sent to the user's Kroger cart."""
    now = _now()
    async with aiosqlite.connect(_db_path()) as db:
        await db.executemany(
            "INSERT INTO cart_sends (id, run_id, user_id, item, upc, product_name, quantity, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(uuid.uuid4().hex, run_id, user_id, item, upc, name, qty, now) for item, upc, name, qty in lines])
        await db.commit()


async def cart_held(user_id: str) -> list[dict[str, Any]]:
    """What MealCart's sends add up to per product: sends minus removals, only what's still positive.

    Kroger's cart can't be read, so this is MealCart's own view; it knows nothing about items the user
    added or removed on kroger.com.
    """
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT upc, MAX(product_name), MAX(item), SUM(quantity), MAX(sent_at) FROM cart_sends "
            "WHERE user_id = ? GROUP BY upc HAVING SUM(quantity) > 0 ORDER BY MAX(sent_at)", (user_id,),
        ) as cur:
            rows = await cur.fetchall()
    return [{"upc": u, "product_name": n, "item": i, "quantity": q, "last_sent": t} for u, n, i, q, t in rows]


async def recent_cart_sends(user_id: str, since_iso: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT run_id, item, upc, product_name, quantity, sent_at FROM cart_sends "
            "WHERE user_id = ? AND sent_at >= ? ORDER BY sent_at", (user_id, since_iso),
        ) as cur:
            rows = await cur.fetchall()
    keys = ("run_id", "item", "upc", "product_name", "quantity", "sent_at")
    return [dict(zip(keys, r)) for r in rows]


async def llm_usage(run_id: str) -> dict[str, Any]:
    """AI calls made for one run: totals, and a per-model breakdown."""
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT model, COUNT(*), SUM(input_tokens), SUM(output_tokens), SUM(cost_usd), AVG(latency_ms) "
            "FROM llm_calls WHERE run_id = ? GROUP BY model ORDER BY MIN(created_at)", (run_id,)
        ) as cur:
            rows = await cur.fetchall()
    models = [{"model": m, "calls": n, "tokens": (tin or 0) + (tout or 0),
               "avg_latency_ms": round(lat) if lat is not None else None}
              for m, n, tin, tout, _, lat in rows]
    return {
        "calls": sum(r[1] for r in rows),
        "input_tokens": sum(r[2] or 0 for r in rows),
        "output_tokens": sum(r[3] or 0 for r in rows),
        "cost_usd": round(sum(r[4] or 0 for r in rows), 4),
        "models": models,
    }


async def record_price(user_id: str, item: str, product_name: str, pack_grams: float,
                       unit_price_usd: float) -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(
            "INSERT INTO price_history (user_id, item, product_name, pack_grams, unit_price_usd, seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, item, product_name, pack_grams, unit_price_usd, _now()),
        )
        await db.commit()


async def latest_prices(user_id: str) -> dict[str, tuple[float, float]]:
    """Most recent (pack_grams, unit_price_usd) per item, from earlier carts."""
    async with aiosqlite.connect(_db_path()) as db:
        async with db.execute(
            "SELECT item, pack_grams, unit_price_usd FROM price_history WHERE user_id = ? ORDER BY seen_at",
            (user_id,),
        ) as cur:
            rows = await cur.fetchall()
    return {item: (grams, price) for item, grams, price in rows}  # later rows win


async def log_llm_call(
    run_id: str | None, purpose: str, model: str, input_tokens: int, output_tokens: int, cost_usd: float,
    latency_ms: int | None = None,
) -> None:
    async with aiosqlite.connect(_db_path()) as db:
        await db.execute(
            "INSERT INTO llm_calls (id, run_id, purpose, model, input_tokens, output_tokens, cost_usd, latency_ms, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, run_id, purpose, model, input_tokens, output_tokens, cost_usd, latency_ms, _now()),
        )
        if run_id is not None:
            await db.execute(
                "UPDATE runs SET llm_cost_usd = llm_cost_usd + ?, updated_at = ? WHERE id = ?",
                (cost_usd, _now(), run_id),
            )
        await db.commit()
