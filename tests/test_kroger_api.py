"""Connect Kroger and pick a store, through the real API routes with a mocked Kroger."""

from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.shopping.kroger import KrogerClient, TokenStore
from test_api_run import World
from test_kroger import Kroger


def app_with(tmp_path, fake=None, **settings):
    fake = fake or Kroger()
    app = create_app(World().deps())
    s = Settings(_env_file=None, **({"kroger_client_id": "id", "kroger_client_secret": "secret"} | settings))
    app.state_factory = None

    def make():
        return KrogerClient(s, http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
                            tokens=TokenStore(tmp_path / "kroger_token.json"))
    return app, make, fake


def test_status_login_and_callback_save_the_sign_in(tmp_path):
    app, make, fake = app_with(tmp_path)
    with TestClient(app) as client:
        app.state.make_kroger = make
        assert client.get("/api/kroger/status").json() == {"configured": True, "connected": False,
                                                           "env": "certification"}
        go = client.get("/api/kroger/login", follow_redirects=False)
        assert go.status_code == 307
        url = urlparse(go.headers["location"])
        assert url.netloc == "api-ce.kroger.com" and url.path.endswith("/connect/oauth2/authorize")
        state = parse_qs(url.query)["state"][0]

        back = client.get(f"/api/kroger/callback?code=abc&state={state}", follow_redirects=False)
        assert back.headers["location"].endswith("/?kroger=connected")
        assert client.get("/api/kroger/status").json()["connected"] is True
        assert "access_token" not in client.get("/api/kroger/status").text   # tokens never reach the page

        client.post("/api/kroger/disconnect")
        assert client.get("/api/kroger/status").json()["connected"] is False


def test_callback_with_a_wrong_state_is_refused(tmp_path):
    app, make, fake = app_with(tmp_path)
    with TestClient(app) as client:
        app.state.make_kroger = make
        client.get("/api/kroger/login", follow_redirects=False)
        back = client.get("/api/kroger/callback?code=abc&state=forged", follow_redirects=False)
        assert back.headers["location"].endswith("/?kroger=failed")
        assert fake.token_grants == []                      # the code was never exchanged
        declined = client.get("/api/kroger/callback?error=access_denied", follow_redirects=False)
        assert declined.headers["location"].endswith("/?kroger=declined")


def test_login_without_app_credentials_says_what_to_set(tmp_path):
    app, _, fake = app_with(tmp_path)
    with TestClient(app) as client:
        app.state.make_kroger = lambda: KrogerClient(
            Settings(_env_file=None), tokens=TokenStore(tmp_path / "t.json"),
            http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))
        r = client.get("/api/kroger/login", follow_redirects=False)
        assert r.status_code == 400 and "KROGER_CLIENT_ID" in r.json()["detail"]


def test_stores_near_a_zip(tmp_path):
    app, make, _ = app_with(tmp_path)
    with TestClient(app) as client:
        app.state.make_kroger = make
        stores = client.get("/api/kroger/stores?zip=61820").json()
        assert stores[0] == {"id": "01400943", "name": "Kroger - Champaign", "chain": "KROGER",
                             "address": "2021 S Neil St, Champaign, IL, 61820"}
        assert client.get("/api/kroger/stores?zip=abc").status_code == 422


def test_cleared_on_kroger_resets_mealcarts_record_without_calling_kroger(tmp_path):
    import asyncio
    from app import db
    app, make, fake = app_with(tmp_path)
    with TestClient(app) as client:
        app.state.make_kroger = make
        asyncio.run(db.record_cart_sends("run_1", "user_default", [("eggs", "111", "Eggs 12 ct", 2),
                                                                   ("paneer", "222", "Nanak Paneer", 1)]))
        asyncio.run(db.record_cart_sends("run_2", "user_default", [("eggs", "111", "Eggs 12 ct", 1)]))
        before = client.get("/api/kroger/cart").json()
        assert before["count"] == 4 and {i["upc"]: i["quantity"] for i in before["items"]} == {"111": 3, "222": 1}

        # Kroger refuses negative quantities (CART-2012), so the user empties the cart on kroger.com.
        assert client.post("/api/kroger/cart/cleared").json()["forgotten"] == 4
        assert client.get("/api/kroger/cart").json()["count"] == 0
        assert client.post("/api/kroger/cart/cleared").json()["forgotten"] == 0
        assert [r for r in fake.requests if r.url.path.endswith("/cart/add")] == []   # Kroger never called

