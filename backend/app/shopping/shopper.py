"""Fill the user's Kroger cart from a grocery list, through Kroger's public API. Never checks out.

One store (the one the user picked, which must be the store selected in their Kroger account). Every item is
searched at that store, one LLM call picks the products, allowed substitutes cover what the store lacks, and
everything is added to the cart in one request. Items the user chose to buy elsewhere are never sent.

Kroger's cart API is add-only and can't be read back, so the report is built from what was sent, every send is
recorded (db.cart_sends), and sending the same products again within a week needs the user's yes.

LLM calls (kept few for free-tier quotas): 1 to pick products, and at most 1 more to pick substitutes.
Everything else (searching, pack counts, prices, the report) is deterministic.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app import db
from app.hitl import events
from app.hitl.events import Emit
from app.models import CartReport, GroceryItem, GroceryList, MealPlan, MealSpec, Product
from app.nutrition import validator
from app.nutrition.maps import canonical_key
from app.nutrition.usda import MacroLookup, UnknownIngredientError
from app.planner.planner import StructuredLLM
from app.shopping.kroger import Candidate, KrogerClient, KrogerError
from app.shopping.packs import packs_needed
from app.shopping.verify import Sent, build_report

MAX_SUBSTITUTES_TRIED = 2
RESEND_WINDOW = timedelta(days=7)
PARALLEL_SEARCHES = 6

Ask = Callable[[str, str, bytes | None], Awaitable[Any]]


class Site(Protocol):
    store_name: str

    async def search(self, term: str, item: str, max_age_s: float = 86400) -> list[Candidate]: ...
    async def add_to_cart(self, lines: list[tuple[str, int]]) -> None: ...


class KrogerSite:
    """The user's chosen Kroger store, for one run."""

    def __init__(self, client: KrogerClient, location_id: str, store_name: str):
        self.client, self.location_id, self.store_name = client, location_id, store_name

    async def search(self, term: str, item: str, max_age_s: float = 86400) -> list[Candidate]:
        return await self.client.search(self.location_id, term, item, max_age_s)

    async def add_to_cart(self, lines: list[tuple[str, int]]) -> None:
        await self.client.add_to_cart(lines)


@asynccontextmanager
async def open_kroger(spec: MealSpec):
    if not spec.store_id:
        raise KrogerError("Pick your Kroger store on the form first.")
    client = KrogerClient(user_id=spec.user_id)
    try:
        yield KrogerSite(client, spec.store_id, spec.store_name or "Kroger")
    finally:
        await client.aclose()


@dataclass
class Assignment:
    cand: Candidate
    substituted_for: str | None = None   # the grocery item this product stands in for, if a substitute


class Pick(BaseModel):
    item: str
    index: int | None = Field(description="candidate index, or null if no candidate is this food")
    reason: str = ""


class Picks(BaseModel):
    picks: list[Pick]


PICK_SYSTEM = """You match grocery items to products in a store's search results. Reply only with JSON.
For each item choose the candidate that IS that food in a plain, ordinary form:
- brand and package size may differ; prefer store brands and better value;
- match the cut or type the item names: "breast" is not "thigh", "ground" is not "whole", "toor dal" is
  not "masoor dal". Prefer a product whose name states the cut. Take an unspecified one (e.g. just
  "boneless chicken") only when no candidate names it;
- never a ready meal, sauce, mix or snack made from it (e.g. "Palak Paneer" is not paneer);
- never an ingredient that merely appears alongside it in results;
- if no candidate is that food, use null.
Copy each `item` value exactly as given. Do not compute quantities; software does that."""


def search_query(item: str) -> str:
    return item.replace("_", " ")


def _render_candidates(rows: list[tuple[str, float, list[Candidate]]]) -> str:
    blocks = []
    for key, grams, cands in rows:
        opts = "\n".join(f"  [{c.index}] {c.name} — {c.size or '?'} — ${c.price}" for c in cands)
        need = f"\n  need about {grams:.0f} g" if grams else ""
        blocks.append(f"item: {key}{need}\n{opts}")
    return "\n\n".join(blocks)


async def search_all(site: Site, items: list[str], max_age_s: float = 86400) -> list[list[Candidate]]:
    """Search several items at once (a few in flight at a time, to be gentle with the API)."""
    gate = asyncio.Semaphore(PARALLEL_SEARCHES)

    async def one(name: str) -> list[Candidate]:
        async with gate:
            return await site.search(search_query(name), name, max_age_s=max_age_s)

    return list(await asyncio.gather(*(one(n) for n in items)))


async def _substitution_ok(spec: MealSpec, plan: MealPlan, original: str, substitute: str,
                           lookup: MacroLookup) -> tuple[bool, str]:
    """Re-validate the week with the swap applied; the substitute's macros come from USDA."""
    key = canonical_key(original)
    swapped = plan.model_copy(deep=True)
    for day in swapped.days:
        for meal in day.meals:
            for ing in meal.ingredients:
                if canonical_key(ing.name) == key:
                    ing.name = substitute
    try:
        result = await validator.check(swapped, spec, lookup)
    except UnknownIngredientError:
        return False, f"no nutrition data for {substitute}"
    return result.passed, "; ".join(result.deltas[:3])


def _usable(picks: dict[str, int | None], key: str, cands: list[Candidate]) -> Candidate | None:
    idx = picks.get(key)
    if idx is None or not (0 <= idx < len(cands)) or not cands[idx].in_stock or not cands[idx].upc:
        return None
    return cands[idx]


async def pick_products(site: Site, llm: StructuredLLM, items: list[GroceryItem], run_id: str | None
                        ) -> tuple[dict[str, Candidate], list[GroceryItem]]:
    """Search every item at the store, then one LLM call picks a buyable product for each.
    Returns the picks by item name, and the items nothing was picked for."""
    found = list(zip(items, await search_all(site, [i.name for i in items])))
    picks = await _pick(llm, [(i.name, i.total_grams, c) for i, c in found if c], "pick", run_id)
    picked: dict[str, Candidate] = {}
    missing: list[GroceryItem] = []
    for item, cands in found:
        cand = _usable(picks, item.name, cands)
        if cand:
            picked[item.name] = cand
        else:
            missing.append(item)
    return picked, missing


def packs_for(item: GroceryItem, cand: Candidate) -> tuple[int, list[str]]:
    """How many to add (Python arithmetic, never the LLM), and anything the user should check."""
    if cand.pack_grams:
        return packs_needed(item.total_grams, cand.pack_grams), []
    if cand.sold_by == "WEIGHT":
        return 1, [f"{cand.name} is sold by weight in packs of varying size; check the amount in your Kroger cart"]
    return 1, [f"Could not read the size of {cand.name}; added 1, check the amount"]


def as_product(item: GroceryItem, cand: Candidate) -> Product:
    packs, _ = packs_for(item, cand)
    return Product(name=cand.name, size=cand.size, upc=cand.upc, price_usd=cand.price,
                   pack_grams=cand.pack_grams, packs=packs, sold_by=cand.sold_by)


def _from_product(p: Product) -> Candidate:
    return Candidate(index=0, name=p.name, size=p.size, price=p.price_usd, pack_grams=p.pack_grams, unit="ct",
                     in_stock=True, upc=p.upc, sold_by=p.sold_by)


async def fill_cart(spec: MealSpec, plan: MealPlan, grocery_list: GroceryList, *, site: Site,
                    llm: StructuredLLM, lookup: MacroLookup, ask: Ask, emit: Emit,
                    run_id: str | None = None, elsewhere: Callable[[str], bool] | None = None,
                    ) -> tuple[CartReport, bool]:
    """Returns the report and whether every item to buy at Kroger was sent (cart_ready).

    Items that already carry the product picked before approval are sent as approved, with no new search
    or LLM call; the rest are searched and picked here.
    """
    rid = run_id or ""
    notes: list[str] = []
    store = site.store_name
    is_elsewhere = elsewhere or (lambda _: False)
    to_buy = [i for i in grocery_list.items if not is_elsewhere(i.name)]
    buy_elsewhere = [i.name for i in grocery_list.items if is_elsewhere(i.name)]
    await emit(events.progress(rid, "shop", f"Shopping at {store}"))

    # 1. Products approved with the list go in as they are; the rest are searched and picked now.
    assigned: dict[str, Assignment] = {i.name: Assignment(_from_product(i.product)) for i in to_buy if i.product}
    unpicked = [i for i in to_buy if i.name not in assigned]
    missing: list[GroceryItem] = []
    if unpicked:
        picked, missing = await pick_products(site, llm, unpicked, run_id)
        assigned |= {name: Assignment(cand) for name, cand in picked.items()}

    # 2. Substitutes only for what the store lacks: search, one LLM call, then re-validate macros.
    sub_rows = []
    for item in missing:
        subs = item.substitutes[:MAX_SUBSTITUTES_TRIED]
        for sub, cands in zip(subs, await search_all(site, subs)):
            if cands:
                sub_rows.append((item, sub, cands))
    if sub_rows:
        sub_picks = await _pick(llm, [(f"{i.name} -> {s}", i.total_grams, c) for i, s, c in sub_rows],
                                "substitute", run_id)
        for item, sub, cands in sub_rows:
            cand = _usable(sub_picks, f"{item.name} -> {sub}", cands)
            if item.name in assigned or cand is None:
                continue
            ok, why = await _substitution_ok(spec, plan, item.name, sub, lookup)
            if not ok:
                answer = await ask("substitution_approval",
                                   f"{store} doesn't have {item.name}. Use {cand.name} ({sub}) instead? "
                                   f"It breaks the plan's checks: {why}. (yes/no)", None)
                if not str(answer).strip().lower().startswith("y"):
                    continue
            assigned[item.name] = Assignment(cand, item.name)
            notes.append(f"Substituted {sub} for {item.name}: {cand.name}")
    for item in to_buy:
        if item.name not in assigned:
            notes.append(f"Not found at {store}: {item.name}")

    # 3. Pack counts (Python arithmetic), then catch a second send of the same products.
    items_by_name = {i.name: i for i in to_buy}
    order: list[tuple[str, Assignment, int]] = []
    for name, a in assigned.items():
        packs, check = packs_for(items_by_name[name], a.cand)
        notes += check
        order.append((name, a, packs))

    since = (datetime.now(timezone.utc) - RESEND_WINDOW).isoformat()
    earlier = {h["upc"]: h for h in await db.cart_held(spec.user_id) if h["last_sent"] >= since}
    repeats = [(n, a, p) for n, a, p in order if a.cand.upc in earlier]
    if repeats:
        when = min(earlier[a.cand.upc]["last_sent"][:10] for _, a, _ in repeats)
        answer = await ask(
            "resend_approval",
            f"{len(repeats)} of these products were already sent to your Kroger cart (since {when}): "
            f"{', '.join(a.cand.name for _, a, _ in repeats[:5])}. Kroger can't remove items, so sending again "
            "adds more. Send them again? (yes = send all, no = skip those)", None)
        if not str(answer).strip().lower().startswith("y"):
            skipped = {id(a) for _, a, _ in repeats}
            order = [o for o in order if id(o[1]) not in skipped]
            notes.append(f"Skipped {len(repeats)} item(s) already sent to your Kroger cart")

    # 4. One request adds everything. Add-only: what was sent is the record.
    sent: dict[str, Sent] = {}
    if order:
        await site.add_to_cart([(a.cand.upc, p) for _, a, p in order])
        await db.record_cart_sends(rid, spec.user_id, [(n, a.cand.upc, a.cand.name, p) for n, a, p in order])
        for name, a, packs in order:
            c = a.cand
            sent[name] = Sent(c.name, c.size, c.pack_grams or 0.0, packs, c.price or 0.0, a.substituted_for)
            price = f" — ${c.price * packs:.2f}" if c.price else ""
            await emit(events.progress(rid, "shop", f"Added at {store}: {c.name} ({c.size}) × {packs}{price}"))
            if c.price and c.pack_grams:
                await db.record_price(spec.user_id, canonical_key(name), c.name, c.pack_grams, c.price)
    if buy_elsewhere:
        notes.append(f"Buy elsewhere (not sent to Kroger): {', '.join(buy_elsewhere)}")
    skipped_names = {n for n, _, _ in repeats} - set(sent)
    return build_report(to_buy, sent, store, spec.budget_weekly_usd, notes, buy_elsewhere, skipped_names)


def _resolve(label: str, keys: list[str]) -> str | None:
    """Map what the model wrote back to the item key it was given.

    Models don't always copy the key exactly: they echo "item: onion", or the whole header line
    ("onion (need about 900 g)"). Matching only exact strings turned every such reply into "not
    available". Try exact, then the label with the "item:" prefix and any trailing "(...)" removed, then
    the longest key the label starts with.
    """
    label = label.strip()
    if label in keys:
        return label
    cleaned = re.sub(r"^item\s*:\s*", "", label, flags=re.I)
    cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", cleaned).strip()
    if cleaned in keys:
        return cleaned
    starts = [k for k in keys if cleaned.startswith(k)]
    return max(starts, key=len) if starts else None


def _buyable(cands: list[Candidate]) -> tuple[list[Candidate], list[int]]:
    """What can actually go in the cart (in stock, with a UPC), renumbered from 0 for the prompt, and
    each one's position in the original list."""
    keep = [i for i, c in enumerate(cands) if c.in_stock and c.upc]
    # Packs sold by weight with no typical piece size (meat trays) can be anything from 1 to 10+ lb: a live
    # cart got two 10 lb family packs of chicken for 2 lb needed. Offer them only when nothing else is buyable.
    sized = [i for i in keep if not (cands[i].sold_by == "WEIGHT" and not cands[i].pack_grams)]
    keep = sized or keep
    return [replace(cands[i], index=n) for n, i in enumerate(keep)], keep


async def _pick(llm: StructuredLLM, rows, purpose: str, run_id: str | None) -> dict[str, int | None]:
    """One LLM call picks a product per item. The model sees only buyable products: shown everything, it
    chose the cheapest store-brand eggs at Kroger - Oakland, which were out of stock, so eggs, onion and ginger
    came back "not found" in stores that had them. Returned indexes point into each row's original list."""
    shown, back = [], {}
    for key, grams, cands in rows:
        buy, positions = _buyable(cands)
        if buy:
            shown.append((key, grams, buy))
            back[key] = positions
    if not shown:
        return {}
    reply = await llm.structured(Picks, PICK_SYSTEM, _render_candidates(shown), purpose=purpose,
                                 run_id=run_id, temperature=0)
    keys = [k for k, _, _ in shown]
    picks: dict[str, int | None] = {}
    for p in reply.picks:
        key = _resolve(p.item, keys)
        if key is None or picks.get(key) is not None:
            continue
        ok = p.index is not None and 0 <= p.index < len(back[key])
        picks[key] = back[key][p.index] if ok else None
    return picks
