"""The Kroger shopper: search, AI picks, substitutes, one batched add, and the duplicate-send check."""

import pytest

from app import db
from app.models import GroceryItem, GroceryList, MealPlan, MealSpec
from app.shopping import shopper
from fakes import FakeStore, ScriptedLLM, cand, fake_lookup, rough_day


def spec(**kw):
    return MealSpec(zip_code="12345", days=1, include_snacks=False, budget_weekly_usd=30,
                    macros={"calories": 2000, "protein_g": 150}, store_id="01400943",
                    store_name="Kroger - Champaign", **kw)


GROCERIES = GroceryList(items=[
    GroceryItem(name="chicken_breast", total_grams=1400, purchase_qty="≈ 3.25 lb"),
    GroceryItem(name="paneer", total_grams=300, purchase_qty="≈ 11 oz"),
    GroceryItem(name="masoor_dal", total_grams=80, purchase_qty="≈ 3 oz", substitutes=["toor_dal"]),
])

CATALOG = {
    "paneer": [cand(0, "Deep Paneer Tikka Masala", "9 oz", 5.12, 255),
               cand(1, "Nanak Paneer Cheese", "12 oz", 8.79, 340.2)],
    "chicken breast": [cand(0, "Kroger Boneless Skinless Chicken Breast", "2 lb", 9.99, 907.2)],
    "masoor dal": [cand(0, "Deep Masoor Dal", "4 lb", 7.99, 1814.4, in_stock=False)],
    "toor dal": [cand(0, "Rani Toor Dal", "32 oz", 5.99, 907.2)],
}


def shopping_llm(sub_index=0):
    return ScriptedLLM({
        "pick": [shopper.Picks(picks=[
            shopper.Pick(item="chicken_breast", index=0),
            shopper.Pick(item="paneer", index=1),       # not the tikka masala
            shopper.Pick(item="masoor_dal", index=0),   # out of stock -> substitute
        ])],
        "substitute": [shopper.Picks(picks=[shopper.Pick(item="masoor_dal -> toor_dal", index=sub_index)])],
    })


async def run(store, llm, ask_answers=None, groceries=GROCERIES, run_id="run_a", elsewhere=None):
    await db.init_db()
    asked, events = [], []

    async def ask(kind, prompt, shot):
        asked.append((kind, prompt))
        return (ask_answers or {})[kind]

    async def emit(e):
        events.append(e["message"])

    report, complete = await shopper.fill_cart(
        spec(), MealPlan(days=[rough_day()]), groceries, site=store, llm=llm, lookup=fake_lookup, ask=ask,
        emit=emit, run_id=run_id, elsewhere=elsewhere)
    return report, complete, asked, events


async def test_everything_goes_to_the_kroger_cart_in_one_request():
    store = FakeStore(CATALOG)
    report, complete, asked, events = await run(store, shopping_llm(), {"substitution_approval": "yes"})
    assert len(store.sends) == 1                                   # one batched add
    assert store.cart == {"upc-Kroger Boneless Skinless Chicken Breast": 2,   # 1400 g / 907 g -> 2 packs
                          "upc-Nanak Paneer Cheese": 1, "upc-Rani Toor Dal": 1}
    assert complete
    assert [line.product_name for line in report.lines] == [
        "Kroger Boneless Skinless Chicken Breast", "Nanak Paneer Cheese", "Rani Toor Dal"]
    assert report.lines[2].substituted_for == "masoor_dal"
    assert report.subtotal_usd == round(9.99 * 2 + 8.79 + 5.99, 2)
    assert report.over_budget_by_usd is None or report.over_budget_by_usd > 0
    assert report.cart_url.startswith("https://www.kroger.com")
    assert any(e.startswith("Added at Kroger - Champaign: Nanak Paneer Cheese (12 oz) × 1") for e in events)


async def test_declined_substitution_leaves_the_item_out():
    store = FakeStore(CATALOG)
    llm = ScriptedLLM({"pick": shopping_llm().replies["pick"],
                       "substitute": [shopper.Picks(picks=[shopper.Pick(item="masoor_dal -> toor_dal", index=0)])]})
    # Force the re-validation to fail so the swap needs a yes: toor dal has no USDA entry in the fake table.
    report, complete, asked, _ = await run(store, llm, {"substitution_approval": "no"})
    assert [k for k, _ in asked] == ["substitution_approval"]
    assert not complete
    assert "upc-Rani Toor Dal" not in store.cart
    assert any("Not found at Kroger - Champaign: masoor_dal" in n for n in report.notes)


async def test_sending_the_same_products_again_asks_first_and_no_skips_them():
    first = FakeStore(CATALOG)
    await run(first, shopping_llm(), {"substitution_approval": "yes"}, run_id="run_1")
    second = FakeStore(CATALOG)
    report, complete, asked, _ = await run(second, shopping_llm(),
                                           {"substitution_approval": "yes", "resend_approval": "no"},
                                           run_id="run_2")
    kinds = [k for k, _ in asked]
    assert kinds[-1] == "resend_approval"
    assert "already sent to your Kroger cart" in asked[-1][1]
    assert second.sends == []                                     # nothing re-added
    assert complete                                                # skipped items are in the cart already
    assert any("Skipped 3 item(s) already sent" in n for n in report.notes)


async def test_saying_yes_sends_them_again():
    await run(FakeStore(CATALOG), shopping_llm(), {"substitution_approval": "yes"}, run_id="run_1")
    again = FakeStore(CATALOG)
    await run(again, shopping_llm(), {"substitution_approval": "yes", "resend_approval": "yes"}, run_id="run_2")
    assert len(again.sends) == 1 and len(again.sends[0]) == 3


async def test_items_to_buy_elsewhere_are_never_searched_or_sent():
    store = FakeStore(CATALOG)
    llm = ScriptedLLM({"pick": [shopper.Picks(picks=[shopper.Pick(item="chicken_breast", index=0),
                                                     shopper.Pick(item="masoor_dal", index=None)])],
                       "substitute": [shopper.Picks(picks=[shopper.Pick(item="masoor_dal -> toor_dal", index=0)])]})
    report, _, _, _ = await run(store, llm, {"substitution_approval": "yes"}, elsewhere=lambda n: n == "paneer")
    assert "paneer" not in store.searched
    assert "upc-Nanak Paneer Cheese" not in store.cart
    assert report.buy_elsewhere == ["paneer"]
    assert [c.item for c in report.coverage] == ["chicken_breast", "masoor_dal"]


async def test_a_product_without_a_upc_cannot_be_added_and_is_reported():
    no_upc = cand(0, "Nanak Paneer Cheese", "12 oz", 8.79, 340.2)
    no_upc.upc = ""                                  # Kroger listed it without a UPC: the cart API can't take it
    catalog = {**CATALOG, "paneer": [no_upc]}
    store = FakeStore(catalog)
    llm = ScriptedLLM({"pick": [shopper.Picks(picks=[shopper.Pick(item="chicken_breast", index=0),
                                                     shopper.Pick(item="paneer", index=0),
                                                     shopper.Pick(item="masoor_dal", index=None)])],
                       "substitute": [shopper.Picks(picks=[shopper.Pick(item="masoor_dal -> toor_dal", index=None)])]})
    report, complete, _, _ = await run(store, llm)
    assert not complete
    assert any("Not found at Kroger - Champaign: paneer" in n for n in report.notes)


async def test_produce_sold_by_weight_is_counted_in_pieces_and_odd_packs_get_a_note():
    # A live Kroger cart counts "each" for these: 1 = one onion; a meat tray of unknown weight can be 10 lb.
    from app.shopping.kroger import Candidate
    onions = Candidate(0, "Jumbo Yellow Onions", "each, about 150 g", 0.36, 150.0, "ct", True, upc="onion",
                       sold_by="WEIGHT")
    tray = Candidate(0, "Family Pack Chicken Thighs", "sold by weight, pack size varies", 2.29, None, "ct", True,
                     upc="tray", sold_by="WEIGHT")
    store = FakeStore({"onion": [onions], "chicken thigh": [tray]})
    llm = ScriptedLLM({"pick": [shopper.Picks(picks=[shopper.Pick(item="onion", index=0),
                                                     shopper.Pick(item="chicken_thigh", index=0)])]})
    report, _, _, _ = await run(store, llm, groceries=GroceryList(items=[
        GroceryItem(name="onion", total_grams=550, purchase_qty="4"),
        GroceryItem(name="chicken_thigh", total_grams=900, purchase_qty="2 lb")]))
    assert store.cart == {"onion": 4, "tray": 1}                    # 550 g / 150 g a piece -> 4 onions
    assert not any("Jumbo Yellow Onions" in n for n in report.notes)
    assert any("Family Pack Chicken Thighs is sold by weight in packs of varying size" in n for n in report.notes)


def test_weight_packs_of_unknown_size_are_offered_only_when_nothing_else_is_buyable():
    from app.shopping.kroger import Candidate
    tray = Candidate(0, "Chicken Breasts Family Pack", "sold by weight", 2.29, None, "ct", True, upc="t", sold_by="WEIGHT")
    fixed = cand(1, "Kroger Chicken Breasts 1.5 lb", "1.5 lb", 6.99, 680)
    shown, positions = shopper._buyable([tray, fixed])
    assert [c.name for c in shown] == ["Kroger Chicken Breasts 1.5 lb"] and positions == [1]
    shown, _ = shopper._buyable([tray])
    assert [c.name for c in shown] == ["Chicken Breasts Family Pack"]


async def test_products_approved_with_the_list_are_sent_without_a_new_search_or_pick():
    from app.models import Product
    store = FakeStore(CATALOG)
    groceries = GroceryList(items=[GroceryItem(
        name="paneer", total_grams=300, purchase_qty="11 oz",
        product=Product(name="Nanak Paneer Cheese", size="12 oz", upc="upc-Nanak Paneer Cheese", price_usd=8.79,
                        pack_grams=340.2, packs=1))])
    llm = ScriptedLLM({})                                           # any LLM call would fail: none expected
    report, complete, _, _ = await run(store, llm, groceries=groceries)
    assert store.searched == [] and llm.calls == []
    assert store.cart == {"upc-Nanak Paneer Cheese": 1} and complete


def test_pick_prompt_asks_for_the_named_cut():
    assert '"breast" is not "thigh"' in shopper.PICK_SYSTEM


@pytest.mark.parametrize("reply", [
    "onion",                                # copied exactly
    "item: onion",                          # echoed with the prefix
    "onion (need about 900 g)",             # the header line as written by today's Groq and Gemini replies
    "item: onion (need about 900 g)",
    "  Onion  ".lower(),
])
def test_pick_labels_match_however_the_model_echoes_them(reply):
    assert shopper._resolve(reply, ["chicken_breast", "onion", "onion_powder"]) == "onion"


def test_pick_label_prefers_the_longest_matching_key_and_ignores_unknowns():
    keys = ["masoor_dal", "masoor_dal -> toor_dal"]
    assert shopper._resolve("masoor_dal -> toor_dal (need about 80 g)", keys) == keys[1]
    assert shopper._resolve("something else entirely", keys) is None


async def test_picks_survive_a_model_that_echoes_the_whole_header_line():
    # The incident: Groq and Gemini answered "onion (need about 900 g)", every item looked unavailable, and
    # a cart with onions, eggs and tomatoes in the store came back "needs a look".
    class EchoingLLM:
        async def structured(self, schema, system, user, *, purpose, run_id=None, temperature=0.3):
            assert "item: onion\n  need about 900 g" in user          # the label is on a line of its own
            return shopper.Picks(picks=[shopper.Pick(item="onion (need about 900 g)", index=0),
                                        shopper.Pick(item="item: egg", index=1)])

    got = await shopper._pick(EchoingLLM(), [("onion", 900, [cand(0, "Yellow Onion 3 lb", "3 lb", 2.99, 1360)]),
                                             ("egg", 480, [cand(0, "A", "6 ct", 1.0, 300), cand(1, "B", "12 ct", 1.6, 600)])],
                              "pick", None)
    assert got == {"onion": 0, "egg": 1}


async def test_items_removed_since_are_not_treated_as_already_in_the_cart():
    await run(FakeStore(CATALOG), shopping_llm(), {"substitution_approval": "yes"}, run_id="run_1")
    held = await db.cart_held("user_default")
    await db.record_cart_sends("clear", "user_default",
                               [(h["item"], h["upc"], h["product_name"], -h["quantity"]) for h in held])
    again = FakeStore(CATALOG)
    _, _, asked, _ = await run(again, shopping_llm(), {"substitution_approval": "yes"}, run_id="run_2")
    assert "resend_approval" not in [k for k, _ in asked]          # nothing of ours is left in the cart
    assert len(again.sends) == 1


async def test_the_ai_only_sees_buyable_products_and_its_pick_maps_back():
    # Kroger - Oakland, 2026-11-28: the cheapest eggs were out of stock. Shown everything, the model picked them
    # and eggs came back "not found" in a store that had eggs.
    import json
    from pathlib import Path
    from app.shopping.kroger import to_candidates
    live = json.loads((Path(__file__).parent / "fixtures" / "kroger_live_eggs_oakland.json").read_text())
    cands = to_candidates(live, "eggs")
    assert not cands[0].in_stock and cands[2].in_stock

    class SeesOnlyBuyable:
        async def structured(self, schema, system, user, *, purpose, run_id=None, temperature=0.3):
            assert "Kroger® Grade A Large White Eggs — 12 ct" not in user     # out of stock: not offered
            assert user.splitlines()[2].startswith("  [0] Simple Truth")
            return shopper.Picks(picks=[shopper.Pick(item="eggs", index=0)])

    got = await shopper._pick(SeesOnlyBuyable(), [("eggs", 760, cands)], "pick", None)
    assert got == {"eggs": 2}                                              # index in the original results
    assert cands[got["eggs"]].in_stock


def test_non_food_results_are_dropped():
    import json
    from pathlib import Path
    from app.shopping.kroger import to_candidates
    live = json.loads((Path(__file__).parent / "fixtures" / "kroger_live_cumin_seeds.json").read_text())
    assert to_candidates(live, "cumin_seeds") == []                        # a hair conditioner, tagged Beauty
