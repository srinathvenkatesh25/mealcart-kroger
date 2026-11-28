"""Connect Kroger and pick a store.

GET  /api/kroger/status            {configured, connected, env}
GET  /api/kroger/login             redirect to Kroger's sign-in page
GET  /api/kroger/callback          Kroger sends the user back here with a code; tokens are saved, then the
                                   browser goes back to the page
POST /api/kroger/disconnect        forget the tokens
GET  /api/kroger/stores?zip=61820  Kroger-family stores near a ZIP
GET  /api/kroger/stores/{id}/check  {"online": bool}: whether the store's products can be searched
GET  /api/kroger/cart              what MealCart has added to the Kroger cart (its own record)
POST /api/kroger/cart/clear        take those items back out (Kroger can't empty a cart; this removes
                                   only what MealCart added, never what the user added on kroger.com)

The sign-in happens on Kroger's own page: MealCart never sees the password. Tokens go to a private file
(kroger.TokenStore), never to the database, logs or the browser.
"""

import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import db
from app.config import get_settings
from app.shopping.kroger import CART_URL, KrogerClient, KrogerError

router = APIRouter(prefix="/api/kroger")


def _client(request: Request) -> KrogerClient:
    make = getattr(request.app.state, "make_kroger", None)
    return make() if make else KrogerClient()


def _page() -> str:
    return get_settings().web_origins.split(",")[0]


@router.get("/status")
async def status(request: Request) -> dict:
    client = _client(request)
    try:
        return {"configured": client.configured, "connected": client.connected, "env": client.s.kroger_env}
    finally:
        await client.aclose()


@router.get("/login")
async def login(request: Request) -> RedirectResponse:
    client = _client(request)
    try:
        if not client.configured:
            raise HTTPException(400, "Kroger isn't set up: add KROGER_CLIENT_ID and KROGER_CLIENT_SECRET to .env")
        state = secrets.token_urlsafe(16)
        request.app.state.kroger_login_state = state          # one sign-in at a time; single user
        return RedirectResponse(client.authorize_url(state))
    finally:
        await client.aclose()


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
    expected = getattr(request.app.state, "kroger_login_state", None)
    request.app.state.kroger_login_state = None
    if error or not code:
        return RedirectResponse(f"{_page()}/?kroger=declined")
    if not expected or not secrets.compare_digest(state, expected):
        return RedirectResponse(f"{_page()}/?kroger=failed")
    client = _client(request)
    try:
        await client.finish_login(code)
    except KrogerError:
        return RedirectResponse(f"{_page()}/?kroger=failed")
    finally:
        await client.aclose()
    return RedirectResponse(f"{_page()}/?kroger=connected")


@router.post("/disconnect")
async def disconnect(request: Request) -> dict:
    client = _client(request)
    client.disconnect()
    await client.aclose()
    return {"connected": False}


@router.get("/stores")
async def stores(request: Request, zip: str) -> list[dict]:
    if not (len(zip) == 5 and zip.isdigit()):
        raise HTTPException(422, "zip must be 5 digits")
    client = _client(request)
    try:
        found = await client.locations(zip, radius_miles=50)
    except KrogerError as e:
        raise HTTPException(502, str(e)) from e
    finally:
        await client.aclose()
    return [{"id": s.location_id, "name": s.name, "chain": s.chain, "address": s.address} for s in found]


@router.get("/stores/{location_id}/check")
async def check_store(request: Request, location_id: str) -> dict:
    client = _client(request)
    try:
        return {"online": await client.has_catalog(location_id)}
    except KrogerError as e:
        raise HTTPException(502, str(e)) from e
    finally:
        await client.aclose()


@router.get("/cart")
async def cart() -> dict:
    held = await db.cart_held(get_settings().single_user_id)
    return {"items": held, "count": sum(h["quantity"] for h in held), "cart_url": CART_URL}


@router.post("/cart/clear")
async def clear_cart(request: Request) -> dict:
    user = get_settings().single_user_id
    held = await db.cart_held(user)
    if not held:
        return {"removed": 0, "cart_url": CART_URL}
    client = _client(request)
    try:
        await client.remove_from_cart([(h["upc"], h["quantity"]) for h in held])
    except KrogerError as e:
        raise HTTPException(502, str(e)) from e
    finally:
        await client.aclose()
    await db.record_cart_sends("clear", user, [(h["item"], h["upc"], h["product_name"], -h["quantity"]) for h in held])
    return {"removed": sum(h["quantity"] for h in held), "cart_url": CART_URL}
