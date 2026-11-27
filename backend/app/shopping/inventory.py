"""What the user's Kroger store sells, checked before planning.

Kroger's API can search a store but not list its stock, so MealCart asks about each chosen cuisine's
staples (cuisines.yaml). The result becomes a StoreContext: the planner prefers what's sold, avoids what
isn't, and the validator flags any ingredient the store is known not to sell.

Whether a store "sells" a food is judged without an AI call: an in-stock product whose name contains every
word of the food (kroger.names_food). Searches are cached for a week, so repeat runs cost almost no quota.
"""

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.nutrition.maps import canonical_key, contains_term, normalize
from app.shopping import kroger
from app.shopping.consolidator import substitution_table

CUISINES_FILE = Path(__file__).with_name("cuisines.yaml")
STAPLES_MAX_AGE_S = 7 * 86400
MIX_CUISINES = ("american", "mediterranean")   # offered when a cuisine's staples are missing
MIX_MIN_SHARE = 0.8


class Staples(BaseModel):
    core: list[str] = Field(description="up to 8 ingredients the cuisine can't do without, snake_case")
    extra: list[str] = Field(default=[], description="up to 8 more common ingredients, snake_case")


STAPLES_SYSTEM = """List a cuisine's staple grocery ingredients, as a US grocery shopper would search for them.
Reply only with JSON. Use plain snake_case food names (e.g. "basmati_rice", "fish_sauce"), never dishes or
brands. "core" is what the cuisine can't do without; "extra" is common but optional."""


class StoreContext(BaseModel):
    """The store and what it sells, carried in the run's state (checkpointed)."""

    store_name: str
    available: list[str] = []          # staples found at the store
    unavailable: list[str] = []        # foods known not to be sold there (staples, then any item checked)
    buy_elsewhere: list[str] = []      # foods the user will buy at another shop: allowed, never sent to Kroger
    mix_cuisines: list[str] = []       # cuisines added because the chosen one is short of staples
    report: dict[str, dict[str, list[str]]] = {}   # cuisine -> {"found": [...], "missing": [...], "core_missing": [...]}

    def sold_elsewhere(self, ingredient: str) -> bool:
        return any(contains_term(ingredient, e) or canonical_key(e) == canonical_key(ingredient)
                   for e in self.buy_elsewhere)

    def not_sold(self, ingredient: str) -> str | None:
        """The unavailable food this ingredient is, or None. Foods to buy elsewhere are fine."""
        if self.sold_elsewhere(ingredient):
            return None
        return next((u for u in self.unavailable
                     if contains_term(ingredient, u) or canonical_key(u) == canonical_key(ingredient)), None)

    @property
    def core_missing(self) -> list[str]:
        return [m for r in self.report.values() for m in r.get("core_missing", [])]


@lru_cache
def cuisine_table() -> dict[str, dict[str, list[str]]]:
    raw = yaml.safe_load(CUISINES_FILE.read_text()) or {}
    return {normalize(k): {"core": v.get("core", []), "extra": v.get("extra", [])} for k, v in raw.items()}


async def staples_for(cuisine: str, llm: Any, run_id: str | None) -> dict[str, list[str]] | None:
    """The cuisine's staples: from cuisines.yaml, or suggested once by the AI and cached."""
    key = normalize(cuisine)
    if key in cuisine_table():
        return cuisine_table()[key]
    from app import db
    cached = await db.get_kroger_cache(f"staples|{key}", 365 * 86400)
    if cached is not None:
        return cached
    if llm is None:
        return None
    reply = await llm.structured(Staples, STAPLES_SYSTEM, f"Cuisine: {cuisine}", purpose="staples",
                                 run_id=run_id, temperature=0)
    staples = {"core": [normalize(s) for s in reply.core[:8]], "extra": [normalize(s) for s in reply.extra[:8]]}
    await db.put_kroger_cache(f"staples|{key}", staples)
    return staples


def sold(cands: list[kroger.Candidate], food: str) -> bool:
    return any(c.in_stock and kroger.names_food(c.name, food) for c in cands)


async def check_cuisines(search, cuisines: list[str], llm: Any,
                         run_id: str | None) -> dict[str, dict[str, list[str]]]:
    """search(food) -> candidates at the store. Returns cuisine -> found / missing / core_missing."""
    report: dict[str, dict[str, list[str]]] = {}
    for cuisine in cuisines:
        staples = await staples_for(cuisine, llm, run_id)
        if not staples:
            continue
        foods = list(dict.fromkeys(staples["core"] + staples["extra"]))
        results = await search(foods)
        found = [f for f, c in zip(foods, results) if sold(c, f)]
        missing = [f for f in foods if f not in found]
        report[normalize(cuisine)] = {"found": found, "missing": missing,
                                      "core_missing": [f for f in staples["core"] if f in missing]}
    return report


def gap_prompt(ctx: StoreContext) -> str:
    lines = []
    for cuisine, r in ctx.report.items():
        total = len(r["found"]) + len(r["missing"])
        if r["missing"]:
            lines.append(f"{cuisine.title()} at {ctx.store_name}: {len(r['found'])}/{total} staples; "
                         f"missing: {', '.join(n.replace('_', ' ') for n in r['missing'])}.")
    subs = {m: substitution_table().get(canonical_key(m), []) for m in ctx.core_missing}
    with_subs = [f"{m.replace('_', ' ')} → {s[0].replace('_', ' ')}" for m, s in subs.items() if s]
    return ("\n".join(lines) + "\nHow should MealCart plan? substitute = use similar foods the store sells"
            + (f" ({'; '.join(with_subs)})" if with_subs else "")
            + "; elsewhere = keep the cuisine and list the missing items to buy at another shop; "
            "mix = add meals from cuisines this store fully stocks.")


def apply_choice(ctx: StoreContext, choice: str, mix_report: dict[str, dict[str, list[str]]] | None = None
                 ) -> StoreContext:
    """Turn the user's answer to the cuisine question into planner and checker inputs."""
    missing = list(dict.fromkeys(m for r in ctx.report.values() for m in r["missing"]))
    if choice == "elsewhere":
        return ctx.model_copy(update={"buy_elsewhere": missing, "unavailable": []})
    if choice == "mix":
        mixes = [c for c, r in (mix_report or {}).items()
                 if r["found"] and len(r["found"]) / (len(r["found"]) + len(r["missing"])) >= MIX_MIN_SHARE]
        found = [f for r in (mix_report or {}).values() for f in r["found"]]
        return ctx.model_copy(update={"mix_cuisines": mixes,
                                      "available": list(dict.fromkeys(ctx.available + found))})
    return ctx                                           # substitute: plan around what's missing


def prompt_block(ctx: StoreContext | None) -> str:
    """Lines for the planner's system prompt."""
    if ctx is None:
        return ""
    def words(xs): return ", ".join(x.replace("_", " ") for x in xs)  # noqa: E704
    out = [f"Ingredients are bought at {ctx.store_name}."]
    if ctx.available:
        out.append(f"- Sold there, so prefer them: {words(ctx.available)}.")
    if ctx.unavailable:
        subs = [f"{u.replace('_', ' ')} → {s[0].replace('_', ' ')}"
                for u in ctx.unavailable if (s := substitution_table().get(canonical_key(u)))]
        out.append(f"- NOT sold there, never use: {words(ctx.unavailable)}."
                   + (f" Close swaps it does sell: {'; '.join(subs)}." if subs else ""))
    if ctx.buy_elsewhere:
        out.append(f"- Bought at another shop, so fine to use: {words(ctx.buy_elsewhere)}.")
    if ctx.mix_cuisines:
        out.append(f"- Also plan some meals from these cuisines: {words(ctx.mix_cuisines)}.")
    return "\n".join(out)
