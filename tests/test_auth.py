"""Hosted mode: Supabase sign-in, each user's own data, encrypted Kroger tokens. Supabase is mocked."""

import time

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import auth, db
from app.config import get_settings
from app.main import create_app
from app.shopping.kroger import DbTokenStore, KrogerAuthError, token_store
from test_api_run import SPEC, World, open_events, receive_until

USERS = {"token-alice": "user-alice", "token-bob": "user-bob"}


@pytest.fixture
def hosted(monkeypatch):
    """Hosted mode with a fake Supabase that knows two access tokens."""
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.test")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon")
    get_settings.cache_clear()
    calls = []

    def supabase(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        token = request.headers["authorization"].removeprefix("Bearer ")
        if token in USERS:
            return httpx.Response(200, json={"id": USERS[token], "email": f"{USERS[token]}@example.com"})
        return httpx.Response(401, json={"msg": "invalid JWT"})

    auth.use_client(httpx.AsyncClient(transport=httpx.MockTransport(supabase)))
    yield calls
    auth.use_client(None)
    get_settings.cache_clear()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_requests_need_a_valid_supabase_sign_in(hosted):
    with TestClient(create_app(World().deps())) as client:
        assert client.post("/api/runs", json=SPEC).status_code == 401
        assert client.post("/api/runs", json=SPEC, headers=bearer("forged")).status_code == 401
        ok = client.post("/api/runs", json=SPEC, headers=bearer("token-alice"))
        assert ok.status_code == 200
        run = client.get(f"/api/runs/{ok.json()['run_id']}", headers=bearer("token-alice")).json()
        assert run["user_id"] == "user-alice"                 # from the sign-in, never the request body
    assert hosted[0].url.path == "/auth/v1/user" and hosted[0].headers["apikey"] == "anon"


def test_a_user_id_in_the_request_body_is_ignored(hosted):
    with TestClient(create_app(World().deps())) as client:
        r = client.post("/api/runs", json={**SPEC, "user_id": "user-bob"}, headers=bearer("token-alice"))
        assert client.get(f"/api/runs/{r.json()['run_id']}", headers=bearer("token-alice")).json()["user_id"] == "user-alice"


def test_sign_in_checks_are_cached_for_a_minute(hosted):
    with TestClient(create_app(World().deps())) as client:
        for _ in range(3):
            client.get("/api/kroger/cart", headers=bearer("token-alice"))
    assert len(hosted) == 1


def test_one_user_cannot_read_another_users_run(hosted):
    with TestClient(create_app(World().deps())) as client:
        run_id = client.post("/api/runs", json=SPEC, headers=bearer("token-alice")).json()["run_id"]
        assert client.get(f"/api/runs/{run_id}", headers=bearer("token-bob")).status_code == 404
        with open_events(client, run_id, token="token-alice") as ws:      # the owner gets the events
            receive_until(ws, "hitl.required")
        with pytest.raises(WebSocketDisconnect) as closed:
            with open_events(client, run_id, token="token-bob") as ws:
                ws.receive_json()
        assert closed.value.code == 4404


def test_the_event_stream_refuses_anyone_who_does_not_sign_in_first(hosted):
    with TestClient(create_app(World().deps())) as client:
        run_id = client.post("/api/runs", json=SPEC, headers=bearer("token-alice")).json()["run_id"]
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(f"/api/runs/{run_id}/events") as ws:
                ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "approved"})
                ws.receive_json()
        assert closed.value.code == 4401
        with pytest.raises(WebSocketDisconnect) as closed:
            with open_events(client, run_id, token="forged") as ws:
                ws.receive_json()
        assert closed.value.code == 4401


def test_each_user_sees_only_their_own_kroger_cart_record(hosted):
    import asyncio
    asyncio.run(db.init_db())
    asyncio.run(db.ensure_user("user-alice"))
    asyncio.run(db.record_cart_sends("run_a", "user-alice", [("eggs", "111", "Eggs 12 ct", 2)]))
    with TestClient(create_app(World().deps())) as client:
        assert client.get("/api/kroger/cart", headers=bearer("token-alice")).json()["count"] == 2
        assert client.get("/api/kroger/cart", headers=bearer("token-bob")).json()["count"] == 0


async def test_oauth_state_belongs_to_one_user_works_once_and_expires(monkeypatch):
    await db.init_db()
    await db.put_oauth_state("s1", "user-alice")
    assert await db.take_oauth_state("s1") == "user-alice"
    assert await db.take_oauth_state("s1") is None                    # used once
    await db.put_oauth_state("s2", "user-bob")
    monkeypatch.setattr(time, "time", lambda: 10**12)                 # far in the future
    assert await db.take_oauth_state("s2") is None


async def test_kroger_tokens_are_encrypted_in_the_database(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    get_settings.cache_clear()
    await db.init_db()
    store = token_store("user-alice")
    assert isinstance(store, DbTokenStore)
    await store.save({"access_token": "secret-access", "refresh_token": "secret-refresh", "expires_at": 1})
    stored = await db.get_kroger_token("user-alice")
    assert "secret-refresh" not in stored and "secret-access" not in stored
    assert (await store.load())["refresh_token"] == "secret-refresh"
    other = DbTokenStore("user-alice", Fernet.generate_key().decode())   # a different key can't read it
    assert await other.load() is None
    await store.clear()
    assert await store.load() is None


def test_hosted_mode_without_an_encryption_key_refuses_to_keep_tokens(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.test")
    get_settings.cache_clear()
    with pytest.raises(KrogerAuthError, match="TOKEN_ENCRYPTION_KEY"):
        token_store("user-alice")
    get_settings.cache_clear()
