"""The database layer's Postgres dialect.

The SQL tests always run. The round trip against a real Postgres (e.g. the Supabase project) runs only when
TEST_DATABASE_URL is set, so the normal suite stays offline:

    TEST_DATABASE_URL='postgresql://...' pytest -q tests/test_postgres.py
"""

import os
import uuid

import pytest

from app import db
from app.config import get_settings


class _Fake:
    def __init__(self, pg):
        self.pg = pg


def test_upsert_and_insert_ignore_spell_each_dialect():
    sqlite, pg = _Fake(False), _Fake(True)
    assert db._upsert(sqlite, "kroger_cache", ("key", "payload_json", "cached_at"), "key") == \
        "INSERT OR REPLACE INTO kroger_cache (key, payload_json, cached_at) VALUES (?, ?, ?)"
    assert db._upsert(pg, "kroger_cache", ("key", "payload_json", "cached_at"), "key") == (
        "INSERT INTO kroger_cache (key, payload_json, cached_at) VALUES (?, ?, ?) "
        "ON CONFLICT (key) DO UPDATE SET payload_json = EXCLUDED.payload_json, cached_at = EXCLUDED.cached_at")
    assert db._insert_ignore(pg, "users", ("id", "created_at")) == \
        "INSERT INTO users (id, created_at) VALUES (?, ?) ON CONFLICT DO NOTHING"


def test_placeholders_become_psycopg_style_on_postgres():
    assert db._Conn(None, pg=True)._sql("SELECT * FROM runs WHERE id = ? AND user_id = ?") == \
        "SELECT * FROM runs WHERE id = %s AND user_id = %s"
    assert db._Conn(None, pg=False)._sql("WHERE id = ?") == "WHERE id = ?"


def test_schema_uses_only_types_both_databases_understand():
    assert " REAL" not in db.SCHEMA                    # REAL is a 4-byte float on Postgres
    assert "AUTOINCREMENT" not in db.SCHEMA


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="set TEST_DATABASE_URL to run against Postgres")
async def test_round_trip_on_postgres(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("SUPABASE_URL", "https://hosted.test")       # hosted mode: no built-in user
    get_settings.cache_clear()
    user = f"test-{uuid.uuid4().hex[:8]}"
    run_id = None
    try:
        await db.init_db()
        await db.ensure_user(user)
        run_id = await db.create_run(user, {"zip_code": "12345"})
        await db.update_run(run_id, status="awaiting_hitl", meal_plan_json={"days": []})
        run = await db.get_run(run_id)
        assert run["user_id"] == user and run["meal_plan_json"] == {"days": []}
        assert await db.run_owner(run_id) == user
        event = await db.log_hitl_event(run_id, "plan_approval", {"prompt": "ok?"})
        assert (await db.get_open_hitl_event(run_id))["payload"] == {"prompt": "ok?"}
        await db.resolve_hitl_event(event["id"])
        await db.put_kroger_cache(f"{user}|eggs", {"data": [1]})
        await db.put_kroger_cache(f"{user}|eggs", {"data": [2]})              # upsert
        assert await db.get_kroger_cache(f"{user}|eggs", 60) == {"data": [2]}
        await db.record_cart_sends(run_id, user, [("eggs", "111", "Eggs", 2), ("eggs", "111", "Eggs", 1)])
        assert (await db.cart_held(user))[0]["quantity"] == 3
        await db.log_llm_call(run_id, "plan", "m", 10, 20, 0.0, latency_ms=1500)
        assert (await db.llm_usage(run_id))["models"][0]["avg_latency_ms"] == 1500
        await db.put_kroger_token(user, "ciphertext")
        assert await db.get_kroger_token(user) == "ciphertext"
        await db.put_oauth_state(f"st-{user}", user)
        assert await db.take_oauth_state(f"st-{user}") == user
    finally:
        async with db._connect() as conn:                                   # leave nothing behind
            for table, col in (("cart_sends", "user_id"), ("kroger_tokens", "user_id"), ("llm_calls", "run_id"),
                               ("hitl_events", "run_id"), ("runs", "user_id"), ("users", "id")):
                value = run_id if col == "run_id" else user
                if value is not None:
                    await conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (value,))
            await conn.execute("DELETE FROM kroger_cache WHERE key = ?", (f"{user}|eggs",))
        await db.close()
        get_settings.cache_clear()


def test_schema_splits_into_single_statements_for_postgres():
    statements = db._statements(db.SCHEMA)
    assert all(";" not in s and "--" not in s for s in statements)
    assert sum(s.startswith("CREATE TABLE") for s in statements) == len(db.TABLES)
