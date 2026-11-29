"""Kroger API client, against a mock transport with Kroger-shaped JSON. Never calls Kroger."""

import json
import stat
import time
from pathlib import Path

import httpx
import pytest

from app import db
from app.config import Settings
from app.shopping import kroger
from app.shopping.kroger import KrogerAuthError, KrogerClient, KrogerQuotaError, TokenStore

FIX = Path(__file__).parent / "fixtures"
PRODUCTS = json.loads((FIX / "kroger_products_paneer.json").read_text())
LOCATIONS = json.loads((FIX / "kroger_locations.json").read_text())


def settings(**kw) -> Settings:
    return Settings(_env_file=None, kroger_client_id="id", kroger_client_secret="secret", **kw)


class Kroger:
    """A fake Kroger API: records requests, answers from fixtures."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.cart_status = 204
        self.product_status = 200
        self.token_grants: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/connect/oauth2/token"):
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            self.token_grants.append(form["grant_type"])
            body = {"access_token": f"tok-{form['grant_type']}-{len(self.token_grants)}", "expires_in": 1800}
            if form["grant_type"] != "client_credentials":
                body["refresh_token"] = "refresh-1"
            return httpx.Response(200, json=body)
        if path.endswith("/products"):
            return httpx.Response(self.product_status, json=PRODUCTS)
        if path.endswith("/locations"):
            return httpx.Response(200, json=LOCATIONS)
        if path.endswith("/cart/add"):
            return httpx.Response(self.cart_status)
        return httpx.Response(404)


@pytest.fixture
async def world(tmp_path):
    await db.init_db()
    fake = Kroger()
    client = KrogerClient(settings(), http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
                          tokens=TokenStore(tmp_path / "kroger_token.json"))
    yield fake, client
    await client.aclose()


def test_search_json_becomes_candidates_with_promo_price_sizes_and_stock():
    cands = kroger.to_candidates(PRODUCTS, "paneer")
    assert [c.name for c in cands] == ["Deep Spinach Paneer", "Nanak Paneer Cheese", "Nanak Paneer Cheese Cubes"]
    assert cands[1].price == 7.99                           # promo below regular wins
    assert cands[0].price == 6.99                           # no promo: regular
    assert round(cands[1].pack_grams) == 340                # "12 oz"
    assert cands[1].upc == "0081032801002"
    assert [c.in_stock for c in cands] == [True, True, False]   # temporarily out of stock


def test_names_food_needs_every_word_of_the_item():
    assert kroger.names_food("Nanak Paneer Cheese", "paneer")
    assert kroger.names_food("Rani Toor Dal 2 lb", "toor_dal")
    assert not kroger.names_food("Rani Masoor Dal", "toor_dal")
    assert kroger.names_food("Kroger Ground Cumin", "cumin_ground")       # "ground" is a form word, not required
    assert not kroger.names_food("Anything", "")


async def test_locations_by_zip(world):
    fake, client = world
    stores = await client.locations("61820")
    assert stores[0].location_id == "01400943" and stores[0].address.endswith("Champaign, IL, 61820")
    assert fake.requests[-1].url.params["filter.zipCode.near"] == "61820"


async def test_search_uses_an_app_token_once_and_caches_per_store_and_term(world):
    fake, client = world
    first = await client.search("01400943", "paneer", "paneer")
    again = await client.search("01400943", "Paneer", "paneer")
    other_store = await client.search("01400376", "paneer", "paneer")
    product_calls = [r for r in fake.requests if r.url.path.endswith("/products")]
    assert len(product_calls) == 2                            # the repeat at the same store came from the cache
    assert product_calls[0].url.params["filter.locationId"] == "01400943"
    assert fake.token_grants == ["client_credentials"]        # one app token, reused
    assert [c.name for c in first] == [c.name for c in again] == [c.name for c in other_store]


async def test_cart_needs_a_kroger_sign_in(world):
    _, client = world
    with pytest.raises(KrogerAuthError, match="Connect your Kroger account"):
        await client.add_to_cart([("0081032801002", 1)])


async def test_sign_in_saves_tokens_privately_and_cart_add_sends_one_batch(world, tmp_path):
    fake, client = world
    assert "response_type=code" in client.authorize_url("xyz") and "state=xyz" in client.authorize_url("xyz")
    await client.finish_login("the-code")
    path = tmp_path / "kroger_token.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert await client.is_connected()
    await client.add_to_cart([("0081032801002", 2), ("0001111041700", 1)])
    put = [r for r in fake.requests if r.url.path.endswith("/cart/add")][0]
    assert put.method == "PUT"
    assert json.loads(put.content) == {"items": [
        {"upc": "0081032801002", "quantity": 2, "modality": "PICKUP"},
        {"upc": "0001111041700", "quantity": 1, "modality": "PICKUP"}]}
    assert put.headers["authorization"] == "Bearer tok-authorization_code-1"


async def test_expired_user_token_is_refreshed_before_the_cart_call(world, tmp_path):
    fake, client = world
    await client.tokens.save({"access_token": "old", "refresh_token": "refresh-1", "expires_at": time.time() - 5})
    await client.add_to_cart([("0081032801002", 1)])
    assert fake.token_grants == ["refresh_token"]
    assert (await client.tokens.load())["refresh_token"] == "refresh-1"    # kept when Kroger doesn't send a new one


async def test_daily_limit_and_rejected_requests_become_clear_errors(world):
    fake, client = world
    fake.product_status = 429
    with pytest.raises(KrogerQuotaError, match="daily limit"):
        await client.search("01400943", "ghee", "ghee")
    await client.tokens.save({"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 999})
    fake.cart_status = 401
    with pytest.raises(KrogerAuthError, match="Connect Kroger again"):
        await client.add_to_cart([("1", 1)])


async def test_missing_app_credentials_say_what_to_set(tmp_path):
    client = KrogerClient(Settings(_env_file=None), tokens=TokenStore(tmp_path / "t.json"),
                          http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    with pytest.raises(KrogerAuthError, match="KROGER_CLIENT_ID"):
        await client.locations("61820")
    await client.aclose()


# --- captured from Kroger's production API (2026-11-27), trimmed ----------------------------------
LIVE_EGGS = json.loads((FIX / "kroger_live_eggs.json").read_text())
LIVE_PANEER = json.loads((FIX / "kroger_live_paneer.json").read_text())
LIVE_LOCATIONS = json.loads((FIX / "kroger_live_locations.json").read_text())


def test_live_egg_results_map_to_prices_sizes_and_upcs():
    eggs = kroger.to_candidates(LIVE_EGGS, "eggs")
    first = eggs[0]
    assert first.name == "Kroger® Grade A Large White Eggs" and first.upc == "0001111060903"
    assert first.price == 1.49                                  # real prices carry no "promo" key off-sale
    assert round(first.pack_grams) == 600                       # "12 ct" x 50 g
    assert first.in_stock and first.sold_by == "UNIT"
    assert round(eggs[2].pack_grams) == 680                     # "12 ct / 24 oz": the weight wins
    assert all(kroger.names_food(c.name, "eggs") for c in eggs)


def test_a_paneer_search_that_finds_only_a_ready_meal_and_pans_does_not_count_as_paneer():
    results = kroger.to_candidates(LIVE_PANEER, "paneer")
    assert any("Palak Paneer" in c.name for c in results)
    assert not any(kroger.names_food(c.name, "paneer") for c in results)
    assert kroger.names_food("Nanak Paneer Cheese", "paneer")
    assert kroger.names_food("Old El Paso Taco Seasoning Mix", "taco_seasoning")   # the item itself is a mix


def test_live_locations_include_a_store_with_no_catalog_and_real_krogers():
    stores = [kroger.to_store(l) for l in LIVE_LOCATIONS["data"]]
    assert stores[0].chain == "RULER"
    assert any(s.chain == "KROGER" for s in stores)


async def test_a_store_whose_searches_return_nothing_has_no_catalog(tmp_path):
    await db.init_db()

    def handler(request):
        if request.url.path.endswith("/connect/oauth2/token"):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 1800})
        empty = request.url.params.get("filter.locationId") == "09000290"
        return httpx.Response(200, json={"data": []} if empty else LIVE_EGGS)

    client = KrogerClient(settings(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                          tokens=TokenStore(tmp_path / "t.json"))
    assert await client.has_catalog("09000290") is False
    assert await client.has_catalog("02100946") is True
    await client.aclose()


def test_weight_items_are_priced_per_piece_and_pickup_is_required():
    payload = {"data": [
        {"upc": "1", "description": "Jumbo Yellow Onions", "items": [{"size": "1 lb", "soldBy": "WEIGHT",
         "price": {"regular": 1.09}, "fulfillment": {"curbside": True, "inStore": True}}]},
        {"upc": "2", "description": "Fresh Bunch of Bananas - 5-7 Bananas", "items": [{"size": "1 lb",
         "soldBy": "WEIGHT", "price": {"regular": 0.49}, "fulfillment": {"curbside": True}}]},
        {"upc": "3", "description": "Heritage Farm Boneless Skinless Chicken Breasts", "items": [{"size": "1 lb",
         "soldBy": "WEIGHT", "price": {"regular": 2.29}, "fulfillment": {"curbside": True}}]},
        {"upc": "4", "description": "Store Onions In Store Only", "items": [{"size": "3 lb",
         "price": {"regular": 2.89}, "fulfillment": {"curbside": False, "inStore": True}}]},
    ]}
    onion, bananas = kroger.to_candidates(payload, "onion")[0], kroger.to_candidates(payload, "banana")[1]
    assert onion.pack_grams == 150 and onion.price == round(1.09 * 150 / 453.592, 2)   # about $0.36 an onion
    assert bananas.pack_grams == 450 and bananas.size == "each, about 450 g"            # a bunch counts as one
    chicken = kroger.to_candidates(payload, "chicken_breast_boneless_skinless")[2]
    assert chicken.pack_grams is None and chicken.size == "sold by weight, pack size varies"
    assert kroger.to_candidates(payload, "onion")[3].in_stock is False                    # not available for pickup
