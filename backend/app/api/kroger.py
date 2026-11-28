"""Connect Kroger and pick a store, for the signed-in user.

GET  /api/kroger/status            {configured, connected, env}
POST /api/kroger/login             {"url": Kroger's sign-in page}; the page sends the browser there
GET  /api/kroger/callback          Kroger sends the browser back here with a code; the code is exchanged,
                                   tokens are saved for the user who started the sign-in, and the browser
                                   goes back to the page
POST /api/kroger/disconnect        forget the user's Kroger tokens
GET  /api/kroger/stores?zip=61820  Kroger-family stores near a ZIP
GET  /api/kroger/stores/{id}/check  {"online": bool}: whether the store's products can be searched
GET  /api/kroger/cart              what MealCart has added to the user's Kroger cart (its own record)
POST /api/kroger/cart/cleared      the user emptied the cart on kroger.com: MealCart's record says so too.
                                   Kroger's public API can't remove items (negative quantities are refused).

The sign-in happens on Kroger's own page: MealCart never sees the password. The callback carries no session
(it's a redirect from Kroger), so the OAuth `state` stored at login (db.oauth_states, 10 minutes, used once)
is what ties it to the user. Tokens are kept by kroger.token_store: encrypted in the database when hosted.
"""

import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from app import db
from app.auth import current_user
from app.config import get_settings
from app.shopping.kroger import CART_URL, KrogerClient, KrogerError

router = APIRouter(prefix="/api/kroger")


def _client(request: Request, user: str) -> KrogerClient:
    make = getattr(request.app.state, "make_kroger", None)
    return make(user) if make else KrogerClient(user_id=user)


def _page() -> str:
    return get_settings().web_origins.split(",")[0]


@router.get("/status")
async def status(request: Request, user: str = Depends(current_user)) -> dict:
    client = _client(request, user)
    try:
        return {"configured": client.configured, "connected": await client.is_connected(),
                "env": client.s.kroger_env}
    finally:
        await client.aclose()


@router.post("/login")
async def login(request: Request, user: str = Depends(current_user)) -> dict:
    client = _client(request, user)
    try:
        if not client.configured:
            raise HTTPException(400, "Kroger isn't set up: add KROGER_CLIENT_ID and KROGER_CLIENT_SECRET to .env")
        state = secrets.token_urlsafe(24)
        await db.put_oauth_state(state, user)
        return {"url": client.authorize_url(state)}
    finally:
        await client.aclose()


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
    user = await db.take_oauth_state(state) if state else None
    if error or not code:
        return RedirectResponse(f"{_page()}/?kroger=declined")
    if user is None:
        return RedirectResponse(f"{_page()}/?kroger=failed")
    client = _client(request, user)
    try:
        await client.finish_login(code)
    except KrogerError:
        return RedirectResponse(f"{_page()}/?kroger=failed")
    finally:
        await client.aclose()
    return RedirectResponse(f"{_page()}/?kroger=connected")


@router.post("/disconnect")
async def disconnect(request: Request, user: str = Depends(current_user)) -> dict:
    client = _client(request, user)
    try:
        await client.disconnect()
    finally:
        await client.aclose()
    return {"connected": False}


@router.get("/stores")
async def stores(request: Request, zip: str, user: str = Depends(current_user)) -> list[dict]:
    if not (len(zip) == 5 and zip.isdigit()):
        raise HTTPException(422, "zip must be 5 digits")
    client = _client(request, user)
    try:
        found = await client.locations(zip, radius_miles=50)
    except KrogerError as e:
        raise HTTPException(502, str(e)) from e
    finally:
        await client.aclose()
    return [{"id": s.location_id, "name": s.name, "chain": s.chain, "address": s.address} for s in found]


@router.get("/stores/{location_id}/check")
async def check_store(request: Request, location_id: str, user: str = Depends(current_user)) -> dict:
    client = _client(request, user)
    try:
        return {"online": await client.has_catalog(location_id)}
    except KrogerError as e:
        raise HTTPException(502, str(e)) from e
    finally:
        await client.aclose()


@router.get("/cart")
async def cart(user: str = Depends(current_user)) -> dict:
    held = await db.cart_held(user)
    return {"items": held, "count": sum(h["quantity"] for h in held), "cart_url": CART_URL}


@router.post("/cart/cleared")
async def cart_cleared(user: str = Depends(current_user)) -> dict:
    """Recorded as removals, so the duplicate-send check no longer counts those items as in the cart."""
    held = await db.cart_held(user)
    await db.record_cart_sends("cleared_on_kroger", user,
                               [(h["item"], h["upc"], h["product_name"], -h["quantity"]) for h in held])
    return {"forgotten": sum(h["quantity"] for h in held), "cart_url": CART_URL}
