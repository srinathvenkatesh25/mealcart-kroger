"""What the user's store sells: cuisine staples, the user's choice, and what the planner and validator see."""

from app import db
from app.nutrition import validator
from app.shopping import inventory as inv
from app.shopping.inventory import StoreContext
from fakes import ScriptedLLM, cand, fake_lookup, rough_day, week
from app.models import MealSpec


def found(*foods):
    """A store search that sells exactly these foods (by product name)."""
    async def search(names):
        return [[cand(0, f"Kroger {n.replace('_', ' ')}", "1 lb", 2.0, 453.6)] if n in foods else [] for n in names]
    return search


async def test_staples_report_counts_found_missing_and_core_missing():
    await db.init_db()
    sells = ["basmati_rice", "masoor_dal", "chickpeas", "ghee", "ginger", "cilantro"]
    report = await inv.check_cuisines(found(*sells), ["Indian"], None, None)
    r = report["indian"]
    assert set(r["found"]) == set(sells)
    assert "paneer" in r["core_missing"] and "curry_leaves" in r["missing"]
    assert "curry_leaves" not in r["core_missing"]           # extras never trigger the question


async def test_an_unlisted_cuisine_gets_staples_from_the_ai_once_then_from_the_cache():
    await db.init_db()
    llm = ScriptedLLM({"staples": [inv.Staples(core=["Injera", "berbere"], extra=["niter kibbeh"])]})
    first = await inv.staples_for("Ethiopian", llm, None)
    again = await inv.staples_for("ethiopian", llm, None)
    assert first == again == {"core": ["injera", "berbere"], "extra": ["niter_kibbeh"]}
    assert [p for p, _ in llm.calls] == ["staples"]


def ctx():
    return StoreContext(store_name="Kroger - Champaign", available=["basmati_rice"],
                        unavailable=["paneer", "curry_leaves"],
                        report={"indian": {"found": ["basmati_rice"], "missing": ["paneer", "curry_leaves"],
                                           "core_missing": ["paneer"]}})


def test_gap_prompt_names_the_missing_staples_and_the_choices():
    text = inv.gap_prompt(ctx())
    assert "Indian at Kroger - Champaign: 1/3 staples; missing: paneer, curry leaves." in text
    assert "paneer → extra firm tofu" in text
    assert "substitute" in text and "elsewhere" in text and "mix" in text


def test_choices_change_what_the_planner_may_use():
    assert inv.apply_choice(ctx(), "substitute").unavailable == ["paneer", "curry_leaves"]
    elsewhere = inv.apply_choice(ctx(), "elsewhere")
    assert elsewhere.buy_elsewhere == ["paneer", "curry_leaves"] and elsewhere.unavailable == []
    mix = inv.apply_choice(ctx(), "mix", {
        "american": {"found": ["eggs", "potatoes", "broccoli", "cheddar_cheese"], "missing": ["bacon"]},
        "mediterranean": {"found": ["feta_cheese"], "missing": ["tahini", "sumac", "bulgur"]}})
    assert mix.mix_cuisines == ["american"]                  # 4/5 staples; mediterranean has too few
    assert "potatoes" in mix.available


def test_not_sold_matches_variants_and_respects_buy_elsewhere():
    c = ctx()
    assert c.not_sold("Paneer cubes") == "paneer"
    assert c.not_sold("curry leaf") == "curry_leaves"
    assert c.not_sold("basmati_rice") is None
    assert inv.apply_choice(c, "elsewhere").not_sold("paneer") is None


async def test_validator_flags_ingredients_the_store_does_not_sell():
    spec = MealSpec(zip_code="12345", days=1, include_snacks=False, macros={"calories": 2000, "protein_g": 150})
    store = StoreContext(store_name="Kroger - Champaign", unavailable=["onion"])
    result = await validator.check(week(rough_day()), spec, fake_lookup, store)
    hints = [d for d in result.deltas if "not sold at" in d]
    assert hints and all(h.startswith("Monday ") for h in hints)     # grouped by day, so repair can target it
    assert not result.passed


def test_planner_prompt_block_lists_sold_missing_and_elsewhere():
    block = inv.prompt_block(StoreContext(store_name="Kroger - X", available=["basmati_rice"],
                                          unavailable=["toor_dal"], buy_elsewhere=["asafoetida"],
                                          mix_cuisines=["american"]))
    assert "Sold there, so prefer them: basmati rice." in block
    assert "NOT sold there, never use: toor dal. Close swaps it does sell: toor dal → masoor dal." in block
    assert "Bought at another shop, so fine to use: asafoetida." in block
    assert "Also plan some meals from these cuisines: american." in block
    assert inv.prompt_block(None) == ""
