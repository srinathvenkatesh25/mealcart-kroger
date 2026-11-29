"""Kroger's public API: everything MealCart knows about Kroger lives here.

Kroger's public API is the authorised way to shop: the user signs in on Kroger's own page (OAuth2
authorization code), and the app may then search products and *add* to that user's cart. Nothing else:
- The cart API is add-only. It can't read, change or clear a cart, and returns no body, so MealCart keeps
  its own record of what it sent (db.cart_sends) and the user checks the cart on kroger.com. Kroger's FAQ
  says a negative quantity reduces an item; live, it is refused ("CART-2012: Quantity must be at least 1",
  2026-11-28), so removing items is the user's job on kroger.com.
- Items go to the store currently selected in the user's Kroger account; the call takes no store. Prices
  and availability are read for the store the user picked in MealCart, so the two must be the same.
- There is no checkout or ordering endpoint. Checkout happens on Kroger's site, by the user.
- Live product results (2026-11-27) also carry nutrition and allergen fields, despite Kroger's FAQ. MealCart
  keeps USDA as its one nutrition source (nutrition/usda.py); the allergen fields could later back a
  product-level allergen check.
- Daily limits are per app (products 10,000, cart 5,000, locations 1,600), so searches are cached.

Field names and paths follow Kroger's public API reference. The test fixtures in tests/fixtures/kroger_*.json
are shaped like the documented examples until they are replaced with captured responses.
"""

import asyncio
import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx

from app import db
from app.config import Settings, get_settings
from app.nutrition.maps import _tokens
from app.shopping.packs import each_grams, parse_size

BASE_URLS = {"certification": "https://api-ce.kroger.com/v1", "production": "https://api.kroger.com/v1"}
APP_SCOPE = "product.compact"
USER_SCOPE = "cart.basic:write profile.compact product.compact"
MODALITY = "PICKUP"            # what the cart add asks for; the user can change it on kroger.com
SEARCH_LIMIT = 10              # products per search
OUT_OF_STOCK = "TEMPORARILY_OUT_OF_STOCK"
TIMEOUT_S = 20
CART_URL = "https://www.kroger.com/cart"


class KrogerError(Exception):
    """Kroger refused or failed a request; the message is shown to the user."""


class KrogerAuthError(KrogerError):
    """No usable sign-in: connect Kroger again."""


class KrogerQuotaError(KrogerError):
    """The app's daily call limit for this API is used up (HTTP 429)."""


@dataclass
class Candidate:
    """One product in a search, as the shopper and the product-picking AI see it."""

    index: int
    name: str
    size: str
    price: float | None
    pack_grams: float | None
    unit: str
    in_stock: bool
    upc: str = ""
    sold_by: str = "UNIT"      # UNIT, or WEIGHT for produce priced per pound


@dataclass
class Store:
    location_id: str
    name: str
    chain: str
    address: str


# --- sign-in tokens ---------------------------------------------------------------------------
# A refresh token can add to the user's cart: never logged, never sent to the page. Locally it's a file only
# this user can read; hosted, it's encrypted (Fernet, TOKEN_ENCRYPTION_KEY) before it reaches the database.

class TokenStore:
    """Local mode: the tokens in a private file (profiles/ is gitignored)."""

    def __init__(self, path: Path):
        self.path = path

    async def load(self) -> dict | None:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            return None

    async def save(self, tokens: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(tokens, f)

    async def clear(self) -> None:
        self.path.unlink(missing_ok=True)


class DbTokenStore:
    """Hosted: the tokens encrypted in the database, one row per user."""

    def __init__(self, user_id: str, key: str):
        from cryptography.fernet import Fernet
        self.user_id, self.fernet = user_id, Fernet(key.encode())

    async def load(self) -> dict | None:
        from cryptography.fernet import InvalidToken
        ciphertext = await db.get_kroger_token(self.user_id)
        if ciphertext is None:
            return None
        try:
            return json.loads(self.fernet.decrypt(ciphertext.encode()))
        except (InvalidToken, ValueError):          # key rotated or row damaged: connect again
            return None

    async def save(self, tokens: dict) -> None:
        await db.put_kroger_token(self.user_id, self.fernet.encrypt(json.dumps(tokens).encode()).decode())

    async def clear(self) -> None:
        await db.delete_kroger_token(self.user_id)


def token_store(user_id: str, settings: Settings | None = None) -> "TokenStore | DbTokenStore":
    s = settings or get_settings()
    if s.token_encryption_key:
        return DbTokenStore(user_id, s.token_encryption_key)
    if s.supabase_url:
        raise KrogerAuthError("The server isn't set up to keep Kroger sign-ins: TOKEN_ENCRYPTION_KEY is missing.")
    return TokenStore(Path(s.profile_root) / user_id / "kroger_token.json")


# --- mapping Kroger's JSON --------------------------------------------------------------------
def _price(item: dict) -> float | None:
    price = item.get("price") or {}
    regular, promo = price.get("regular") or 0, price.get("promo") or 0
    best = promo if 0 < promo < regular or (promo and not regular) else regular
    return round(float(best), 2) if best else None


def _available(item: dict) -> bool:
    """Can be added for pickup, the modality MealCart uses. Best effort: a fulfillment flag means "approved
    for pickup", and the stock level is the store's estimate. In-store-only items showed up as unavailable
    in a pickup cart, so pickup (curbside) is required."""
    if (item.get("inventory") or {}).get("stockLevel") == OUT_OF_STOCK:
        return False
    f = item.get("fulfillment") or {}
    return bool(f.get("curbside")) if f else True


LB_G = 453.592


def piece_grams(product_name: str, item: str) -> float | None:
    """Typical weight of one piece of a product Kroger sells by weight but counts "each" in the cart.

    A live cart (2026-11-28) showed what quantity means for these: "Jumbo Yellow Onions × 1" is one onion
    (about $0.55), "Bananas × 2" is two bunches (avg 1.03 lb each), and "Chicken Breasts × 2" was two family
    packs of about 10 lb each. So for produce, quantity counts pieces of a known typical weight; for packs of
    unknown weight (meat), there's no safe number and the shopper prefers fixed-size packs instead.
    """
    if "bunch" in product_name.lower():
        return 450.0
    return each_grams(item)


# Kroger's own product categories that are never groceries. Live searches returned a hair conditioner for
# "cumin seeds" (Beauty), dog food for "ground chicken" (Pet Care) and baking pans for "paneer" (Kitchen).
NON_FOOD = frozenset({"Kitchen", "Pet Care", "Beauty", "Personal Care", "Baby", "Household", "Health",
                      "Health & Wellness", "Cleaning", "Home", "Electronics", "Toys", "Floral", "Party"})


def to_candidates(payload: dict, item: str) -> list[Candidate]:
    """Kroger product search JSON → candidates, one per food product (its first sellable item)."""
    out: list[Candidate] = []
    for product in payload.get("data", []):
        if NON_FOOD & set(product.get("categories") or []):
            continue
        items = product.get("items") or [{}]
        first = items[0]
        size = first.get("size") or ""
        name = product.get("description") or ""
        sold_by = first.get("soldBy") or "UNIT"
        price, pack_grams = _price(first), (parse_size(size, item) if size else None)
        if sold_by == "WEIGHT":                       # priced per pound, counted per piece in the cart
            grams = piece_grams(name, item)
            pack_grams = grams
            if grams and price:
                price = round(price * grams / LB_G, 2)
            size = f"each, about {grams:.0f} g" if grams else "sold by weight, pack size varies"
        out.append(Candidate(
            index=len(out), name=name, size=size, price=price, pack_grams=pack_grams, unit="ct",
            in_stock=_available(first), upc=product.get("upc") or product.get("productId") or "",
            sold_by=sold_by))
    return out


# Words that make a product something made *from* the food, not the food: a search for paneer at Kroger
# returns "Amy's Indian Palak Paneer Frozen Meal". Allowed when the item is itself one (taco seasoning mix).
PREPARED = frozenset({"meal", "entree", "dinner", "sauce", "mix", "kit", "soup", "seasoning", "snack", "chip",
                      "bar", "flavored", "dip", "dressing", "marinade", "pan", "skillet", "pot", "tray"})


def names_food(product_name: str, item: str) -> bool:
    """True if a product's name contains every word of the item and isn't a dish or tool made from it,
    e.g. "Nanak Paneer Cheese" for paneer but not "Palak Paneer Frozen Meal".

    Used to judge whether a store sells a food at all (the inventory check), without an AI call. Which
    product to buy is still the AI's pick (shopper._pick), over the same search results.
    """
    words = set(_tokens(product_name))
    item_words = set(_tokens(item))
    need = [t for t in item_words if t not in {"dry", "raw", "fresh", "ground", "whole"}]
    if words & PREPARED and not item_words & PREPARED:    # a dish or tool, unless the item is one too
        return False
    return bool(need) and all(t in words for t in need)


def to_store(loc: dict) -> Store:
    a = loc.get("address") or {}
    address = ", ".join(x for x in (a.get("addressLine1"), a.get("city"), a.get("state"), a.get("zipCode")) if x)
    return Store(location_id=str(loc.get("locationId", "")), name=loc.get("name") or "",
                 chain=loc.get("chain") or "", address=address)


# --- the client -------------------------------------------------------------------------------
class KrogerClient:
    def __init__(self, settings: Settings | None = None, *, http: httpx.AsyncClient | None = None,
                 tokens: "TokenStore | DbTokenStore | None" = None, user_id: str | None = None):
        self.s = settings or get_settings()
        self.base = BASE_URLS.get(self.s.kroger_env, BASE_URLS["certification"])
        self.http = http or httpx.AsyncClient(timeout=TIMEOUT_S)
        self.tokens = tokens or token_store(user_id or self.s.single_user_id, self.s)
        self._app_token: tuple[str, float] | None = None
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.s.kroger_client_id and self.s.kroger_client_secret)

    async def is_connected(self) -> bool:
        return bool((await self.tokens.load() or {}).get("refresh_token"))

    def _basic(self) -> str:
        raw = f"{self.s.kroger_client_id}:{self.s.kroger_client_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    async def _token_request(self, form: dict) -> dict:
        if not self.configured:
            raise KrogerAuthError("Kroger isn't set up: add KROGER_CLIENT_ID and KROGER_CLIENT_SECRET to .env")
        r = await self.http.post(f"{self.base}/connect/oauth2/token", data=form,
                                 headers={"Authorization": self._basic(),
                                          "Content-Type": "application/x-www-form-urlencoded"})
        if r.status_code in (400, 401):
            raise KrogerAuthError("Kroger refused the sign-in. Connect Kroger again.")
        self._raise_for(r)
        return r.json()

    # app token: products and locations
    async def app_token(self) -> str:
        if self._app_token and self._app_token[1] > time.time() + 30:
            return self._app_token[0]
        body = await self._token_request({"grant_type": "client_credentials", "scope": APP_SCOPE})
        self._app_token = (body["access_token"], time.time() + float(body.get("expires_in", 1800)))
        return self._app_token[0]

    # user sign-in: the cart
    def authorize_url(self, state: str) -> str:
        query = urlencode({"scope": USER_SCOPE, "response_type": "code", "client_id": self.s.kroger_client_id,
                           "redirect_uri": self.s.kroger_redirect_uri, "state": state})
        return f"{self.base}/connect/oauth2/authorize?{query}"

    async def finish_login(self, code: str) -> None:
        body = await self._token_request({"grant_type": "authorization_code", "code": code,
                                          "redirect_uri": self.s.kroger_redirect_uri})
        await self._save_user_tokens(body)

    async def _save_user_tokens(self, body: dict) -> None:
        old = await self.tokens.load() or {}
        await self.tokens.save({"access_token": body["access_token"],
                          "refresh_token": body.get("refresh_token") or old.get("refresh_token"),
                          "expires_at": time.time() + float(body.get("expires_in", 1800))})

    async def user_token(self) -> str:
        async with self._lock:
            t = await self.tokens.load()
            if not t or not t.get("refresh_token"):
                raise KrogerAuthError("Connect your Kroger account first (Connect Kroger on the form).")
            if t.get("expires_at", 0) > time.time() + 30:
                return t["access_token"]
            body = await self._token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
            await self._save_user_tokens(body)
            return body["access_token"]

    async def disconnect(self) -> None:
        await self.tokens.clear()

    # calls
    def _raise_for(self, r: httpx.Response) -> None:
        if r.status_code == 429:
            raise KrogerQuotaError("Kroger's daily limit for this app is used up. Try again tomorrow.")
        if r.status_code == 401:
            raise KrogerAuthError("Kroger sign-in expired. Connect Kroger again.")
        if r.status_code >= 400:
            raise KrogerError(f"Kroger returned {r.status_code}: {r.text[:200]}")

    async def _get(self, path: str, params: dict) -> dict:
        r = await self.http.get(f"{self.base}{path}", params=params,
                                headers={"Authorization": f"Bearer {await self.app_token()}",
                                         "Accept": "application/json"})
        if r.status_code == 401:            # app token expired early: get a new one once
            self._app_token = None
            r = await self.http.get(f"{self.base}{path}", params=params,
                                    headers={"Authorization": f"Bearer {await self.app_token()}",
                                             "Accept": "application/json"})
        self._raise_for(r)
        return r.json()

    async def locations(self, zip_code: str, limit: int = 10, radius_miles: int | None = None) -> list[Store]:
        params = {"filter.zipCode.near": zip_code, "filter.limit": limit}
        if radius_miles:              # Kroger's default radius can find only a store with no online catalog
            params["filter.radiusInMiles"] = radius_miles
        body = await self._get("/locations", params)
        return [to_store(loc) for loc in body.get("data", [])]

    async def search_raw(self, location_id: str, term: str, max_age_s: float) -> dict:
        """Product search JSON for one store, cached per (store, term) to save the daily quota."""
        key = f"{location_id}|{term.lower()}"
        cached = await db.get_kroger_cache(key, max_age_s)
        if cached is not None:
            return cached
        body = await self._get("/products", {"filter.term": term[:80], "filter.locationId": location_id,
                                             "filter.limit": SEARCH_LIMIT})
        await db.put_kroger_cache(key, body)
        return body

    async def search(self, location_id: str, term: str, item: str, max_age_s: float = 86400) -> list[Candidate]:
        return to_candidates(await self.search_raw(location_id, term, max_age_s), item)

    async def has_catalog(self, location_id: str) -> bool:
        """Whether a store's products can be searched at all. Some Kroger-family banners (Ruler Foods near
        Champaign, IL, on 2026-11-27) return nothing even for eggs, so planning there would find no food."""
        for term in ("eggs", "milk"):
            if (await self.search_raw(location_id, term, 7 * 86400)).get("data"):
                return True
        return False

    async def add_to_cart(self, lines: list[tuple[str, int]]) -> None:
        """Add (upc, quantity) lines to the user's Kroger cart, in one request. Add-only: no undo."""
        body = {"items": [{"upc": upc, "quantity": qty, "modality": MODALITY} for upc, qty in lines]}
        for attempt in range(2):
            r = await self.http.put(f"{self.base}/cart/add", json=body,
                                    headers={"Authorization": f"Bearer {await self.user_token()}",
                                             "Content-Type": "application/json"})
            if r.status_code == 401 and attempt == 0:   # access token went stale: refresh and retry once
                t = await self.tokens.load() or {}
                t["expires_at"] = 0
                await self.tokens.save(t)
                continue
            self._raise_for(r)
            return

    async def aclose(self) -> None:
        await self.http.aclose()
