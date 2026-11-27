"""Shared test doubles: an offline USDA table, a scripted LLM and a fake Kroger store."""

from app.models import DayPlan, Ingredient, Meal, MealPlan
from app.nutrition.usda import FoodMacros, UnknownIngredientError
from contextlib import asynccontextmanager

from app.shopping.kroger import Candidate

PER_100G = {
    "chicken_breast": (120, 22.5, 0.0, 2.6),
    "basmati_rice": (365, 7.1, 80.0, 0.7),
    "masoor_dal": (352, 24.6, 63.1, 1.1),
    "vegetable_oil": (884, 0.0, 0.0, 100.0),
    "button_mushrooms": (22, 3.1, 3.3, 0.3),
    "onion": (40, 1.1, 9.3, 0.1),
    "turmeric_ground": (312, 9.7, 67.1, 3.3),
    "eggs": (143, 12.6, 0.7, 9.5),
}


async def fake_lookup(name: str) -> FoodMacros:
    if name not in PER_100G:
        raise UnknownIngredientError(name)
    kcal, p, c, f = PER_100G[name]
    return FoodMacros(calories=kcal, protein_g=p, carbs_g=c, fat_g=f, fdc_id=0, description=name)


def meal(slot, ingredients, **kw) -> Meal:
    defaults = dict(title=f"{slot} meal", prep_minutes=20, equipment_used=["stove"], steps=["cook"])
    return Meal(slot=slot, ingredients=[Ingredient(name=n, grams=g) for n, g in ingredients], **{**defaults, **kw})


def rough_day(name="Monday", extra=()) -> DayPlan:
    """A sensible day whose portions are deliberately off target."""
    return DayPlan(day=name, meals=[
        meal("breakfast", [("eggs", 100), ("onion", 50), ("vegetable_oil", 5)]),
        meal("lunch", [("chicken_breast", 200), ("basmati_rice", 100), ("vegetable_oil", 10),
                       ("turmeric_ground", 2), *extra]),
        meal("dinner", [("masoor_dal", 80), ("basmati_rice", 80), ("onion", 50), ("vegetable_oil", 10)]),
    ])


def week(*days: DayPlan) -> MealPlan:
    return MealPlan(days=list(days))


class ScriptedLLM:
    """Returns queued replies per purpose; records every call."""

    def __init__(self, replies: dict[str, list]):
        self.replies = {k: list(v) for k, v in replies.items()}
        self.calls: list[tuple[str, str]] = []
        self.systems: list[str] = []              # the system prompt of each call, in the same order

    async def structured(self, schema, system, user, *, purpose, run_id=None, temperature=0.3):
        self.calls.append((purpose, user))
        self.systems.append(system)
        reply = self.replies[purpose].pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def cand(i, name, size, price, grams, in_stock=True, upc=None):
    return Candidate(index=i, name=name, size=size, price=price, pack_grams=grams, unit="ct", in_stock=in_stock,
                     upc=upc or f"upc-{name}")


class FakeStore:
    """A Kroger store in memory: search results per term, and an add-only cart, like Kroger's public API."""

    def __init__(self, catalog: dict[str, list[Candidate]], store_name: str = "Kroger - Champaign"):
        self.catalog = catalog
        self.store_name = store_name
        self.searched: list[str] = []
        self.sends: list[list[tuple[str, int]]] = []      # each add_to_cart call: [(upc, quantity), ...]

    @property
    def cart(self) -> dict[str, int]:
        """upc -> total quantity added (the API can only add, so repeats accumulate)."""
        total: dict[str, int] = {}
        for send in self.sends:
            for upc, qty in send:
                total[upc] = total.get(upc, 0) + qty
        return total

    async def search(self, term, item, max_age_s=86400):
        self.searched.append(term)
        return self.catalog.get(term, [])

    async def add_to_cart(self, lines):
        self.sends.append(list(lines))


def opener(store: FakeStore):
    """An open_site for the graph that always opens this fake store."""
    @asynccontextmanager
    async def open_site(spec):
        yield store
    return open_site
