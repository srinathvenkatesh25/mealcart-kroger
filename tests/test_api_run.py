"""Whole runs through the real API and websocket, with a fake LLM and a fake Kroger store.

No live LLM, USDA or Kroger calls.
"""

from contextlib import asynccontextmanager, contextmanager

import pytest
from fastapi.testclient import TestClient

from app.graph.runner import Deps
from app.main import create_app
from app.models import DayPlan, MealSpec
from app.shopping import shopper
from app.shopping.kroger import KrogerAuthError
from fakes import FakeStore, ScriptedLLM, cand, fake_lookup, meal, rough_day, week

ITEMS = ["basmati_rice", "chicken_breast", "eggs", "masoor_dal", "onion", "turmeric_ground", "vegetable_oil"]


def catalog(without=()):
    return {i.replace("_", " "): [cand(0, f"Store {i.replace('_', ' ')}", "2 lb", 4.0, 907.2)]
            for i in ITEMS if i not in without}


def scripted_llm():
    return ScriptedLLM({
        "plan": [week(rough_day("Monday"))],
        # Products are picked before approval, and again after a repair or swap rebuilds the list.
        "pick": [shopper.Picks(picks=[shopper.Pick(item=i, index=0) for i in ITEMS]) for _ in range(4)],
    })


class World:
    """Fakes shared by the app under test."""

    def __init__(self, store: FakeStore | None = None):
        self.store = store or FakeStore(catalog())
        self.opened = 0
        self.llms: list[ScriptedLLM] = []

    def make_llm(self):
        llm = scripted_llm()
        self.llms.append(llm)
        return llm

    @asynccontextmanager
    async def open_site(self, spec):
        self.opened += 1
        yield self.store

    def deps(self) -> Deps:
        return Deps(make_llm=self.make_llm, lookup=fake_lookup, open_site=self.open_site)


SPEC = MealSpec(zip_code="12345", days=1, include_snacks=False, macros={"calories": 2000, "protein_g": 150},
                store_id="01400943", store_name="Kroger - Champaign").model_dump()


@contextmanager
def open_events(client, run_id: str, since: int = 0, token: str = ""):
    """The run's event stream, signed in first (local mode: an empty token is the built-in user)."""
    with client.websocket_connect(f"/api/runs/{run_id}/events?since={since}") as ws:
        ws.send_json({"type": "auth", "token": token})
        yield ws


def receive_until(ws, wanted: str, limit: int = 200) -> tuple[dict, list[dict]]:
    seen = []
    for _ in range(limit):
        msg = ws.receive_json()
        seen.append(msg)
        if msg["type"] == wanted:
            return msg, seen
        if msg["type"] == "run.failed":
            raise AssertionError(f"run failed: {msg}")
    raise AssertionError(f"no {wanted} in {[m['type'] for m in seen]}")


def start(client, spec=SPEC) -> str:
    resp = client.post("/api/runs", json=spec)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "running" and body["ws_url"] == f"/api/runs/{body['run_id']}/events"
    return body["run_id"]


def test_full_run_sends_to_the_kroger_cart_after_approval():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            plan, seen = receive_until(ws, "plan.ready")
            assert plan["per_day"]["Monday"]["calories"] > 0 and len(plan["grocery_list"]["items"]) == 7
            monday = plan["per_meal"]["Monday"]            # one entry per meal, with its ingredients
            assert [m["slot"] for m in monday] == ["breakfast", "lunch", "dinner"]
            assert sum(m["calories"] for m in monday) == pytest.approx(plan["per_day"]["Monday"]["calories"], abs=0.5)
            # Real store prices before approval: 7 items at $4.00 a pack, enough packs for the grams.
            assert plan["grocery_list"]["est_total_usd"] is not None
            assert all(i["est_price_usd"] for i in plan["grocery_list"]["items"])
            assert sum(1 for m in seen if m["type"] == "plan.ready") == 1   # shown once, after the store check

            approval, _ = receive_until(ws, "hitl.required")
            assert approval["kind"] == "plan_approval" and "7 items" in approval["prompt"]
            assert "Kroger cart" in approval["prompt"]
            assert client.get(f"/api/runs/{run_id}").json()["status"] == "awaiting_hitl"
            assert world.store.sends == []                 # nothing is added to the cart before approval
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "approved"})

            done, seen = receive_until(ws, "cart.ready")
            assert all(c["covered"] for c in done["report"]["coverage"])
            assert done["report"]["cart_url"].startswith("https://www.kroger.com")
            seqs = [m["seq"] for m in seen]
            assert seqs == sorted(seqs)

        assert len(world.store.sends) == 1 and len(world.store.sends[0]) == 7     # one batched add
        run = client.get(f"/api/runs/{run_id}").json()
        assert run["status"] == "cart_ready" and run["open_hitl_event"] is None
        assert run["nutrition_json"]["per_meal"]["Monday"][1]["ingredients"][0]["name"] == "chicken_breast"
        assert len(run["cart_report_json"]["lines"]) == 7


def test_missing_cuisine_staples_are_asked_about_before_planning():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client, {**SPEC, "cuisines": ["Indian"]})
        with open_events(client, run_id) as ws:
            gap, seen = receive_until(ws, "hitl.required")
            assert gap["kind"] == "cuisine_gap"
            assert "Indian at Kroger - Champaign" in gap["prompt"] and "paneer" in gap["prompt"]
            assert "basmati_rice" in gap["data"]["report"]["indian"]["found"]
            assert world.llms[0].calls == []               # no AI planning before you answer
            ws.send_json({"type": "hitl.response", "kind": "cuisine_gap", "value": "elsewhere",
                          "event_id": gap["event_id"]})
            receive_until(ws, "plan.ready")
            approval, _ = receive_until(ws, "hitl.required")
            assert approval["kind"] == "plan_approval"
        system = world.llms[0].systems[0]
        assert "Ingredients are bought at Kroger - Champaign." in system
        assert "Bought at another shop, so fine to use:" in system and "paneer" in system


def test_cuisine_gap_substitute_tells_the_planner_what_not_to_use():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client, {**SPEC, "cuisines": ["Indian"]})
        with open_events(client, run_id) as ws:
            gap, _ = receive_until(ws, "hitl.required")
            ws.send_json({"type": "hitl.response", "kind": "cuisine_gap", "value": "substitute",
                          "event_id": gap["event_id"]})
            receive_until(ws, "plan.ready")
        system = world.llms[0].systems[0]
        assert "NOT sold there, never use:" in system and "paneer" in system
        assert "paneer → extra firm tofu" in system              # from substitutions.yaml


def test_an_item_the_store_does_not_sell_is_replanned_before_approval():
    no_onion_day = DayPlan(day="Monday", meals=[
        meal("breakfast", [("eggs", 150), ("vegetable_oil", 5)]),
        meal("lunch", [("chicken_breast", 200), ("basmati_rice", 100), ("vegetable_oil", 10), ("turmeric_ground", 2)]),
        meal("dinner", [("masoor_dal", 80), ("basmati_rice", 80), ("vegetable_oil", 10)]),
    ])
    world = World(FakeStore(catalog(without=["onion"])))
    world.make_llm = lambda: _with(world, {"repair": [week(no_onion_day)]})
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            plan, seen = receive_until(ws, "plan.ready")
            progress = [m["message"] for m in seen if m["type"] == "run.progress"]
            assert any(p.startswith("Not sold at Kroger - Champaign: onion") for p in progress)
            assert "onion" not in {i["name"] for i in plan["grocery_list"]["items"]}
        assert [p for p, _ in world.llms[0].calls] == ["plan", "pick", "repair", "pick"]
        repair_prompt = next(user for purpose, user in world.llms[0].calls if purpose == "repair")
        assert "onion" in repair_prompt and "not sold at Kroger - Champaign" in repair_prompt


def _with(world, extra):
    llm = scripted_llm()
    llm.replies.update(extra)
    world.llms.append(llm)
    return llm


def test_edit_grocery_list_at_approval():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            plan, _ = receive_until(ws, "plan.ready")
            receive_until(ws, "hitl.required")
            edited = plan["grocery_list"]
            edited["items"] = [i for i in edited["items"] if i["name"] != "turmeric_ground"]  # have it already
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": {"edit": edited}})
            done, _ = receive_until(ws, "cart.ready")
        assert "Store turmeric ground" not in {l["product_name"] for l in done["report"]["lines"]}
        assert len(client.get(f"/api/runs/{run_id}").json()["grocery_list_json"]["items"]) == 6


def test_reject_cancels_without_shopping():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            receive_until(ws, "hitl.required")
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "rejected"})
            msg = ws.receive_json()
            while msg["type"] != "run.failed":
                msg = ws.receive_json()
        assert msg["error"] == "cancelled_by_user" and world.store.sends == []
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "failed"


def test_reconnect_replays_missed_events():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            _, first = receive_until(ws, "hitl.required")
        cut = first[1]["seq"]  # pretend we only saw the first two events
        with open_events(client, run_id, since=cut) as ws:
            approval, replayed = receive_until(ws, "hitl.required")
        assert [m["seq"] for m in replayed] == [m["seq"] for m in first if m["seq"] > cut]
        assert client.get(f"/api/runs/{run_id}").json()["last_seq"] == first[-1]["seq"]


def test_approval_survives_server_restart():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            receive_until(ws, "hitl.required")
    # server stopped while waiting for approval; a new process starts
    with TestClient(create_app(world.deps())) as client:
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "awaiting_hitl"
        with open_events(client, run_id) as ws:
            again, _ = receive_until(ws, "hitl.required")  # re-asked from the database
            assert again["kind"] == "plan_approval"
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "approved"})
            receive_until(ws, "cart.ready")
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "cart_ready"
    # the plan was not regenerated, and the products approved before the restart were sent without a new pick
    assert [p for p, _ in world.llms[0].calls] == ["plan", "pick"]


def test_kroger_sign_in_failure_is_reported_not_silent():
    world = World()

    async def expired(lines):
        raise KrogerAuthError("Kroger sign-in expired. Connect Kroger again.")

    world.store.add_to_cart = expired
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            receive_until(ws, "hitl.required")
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "approved"})
            msg = ws.receive_json()
            while msg["type"] != "run.failed":
                msg = ws.receive_json()
        assert msg["error"] == "KrogerAuthError" and "Connect Kroger again" in msg["detail"][0]
        assert client.get(f"/api/runs/{run_id}").json()["status"] == "failed"


def test_without_a_store_the_run_plans_but_says_so():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client, {**SPEC, "store_id": None, "store_name": ""})
        with open_events(client, run_id) as ws:
            plan, seen = receive_until(ws, "plan.ready")
        assert "No Kroger store chosen: planning without a store check" in [m.get("message") for m in seen]
        assert world.opened == 0


@pytest.mark.parametrize("body", [{"zip_code": "12345"}, {"text": ""}])
def test_bad_request_is_422(body):
    with TestClient(create_app(World().deps())) as client:
        assert client.post("/api/runs", json=body).status_code == 422


def test_unknown_run():
    with TestClient(create_app(World().deps())) as client:
        assert client.get("/api/runs/run_nope").status_code == 404


def test_swap_a_meal_before_approving():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            first_plan, _ = receive_until(ws, "plan.ready")
            assert "masoor_dal" in str(first_plan["meal_plan"]["days"][0]["meals"][2])
            receive_until(ws, "hitl.required")
            world.llms[0].replies["swap"] = [
                meal("dinner", [("chicken_breast", 150), ("basmati_rice", 80), ("onion", 50), ("vegetable_oil", 10)],
                     title="Chicken pulao"),
            ]
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": {"swap": {
                "day": "monday", "slot": "dinner", "reason": "not a fan of dal", "avoid": ["masoor dal"]}}})

            second_plan, seen = receive_until(ws, "plan.ready")
            progress = [m["message"] for m in seen if m["type"] == "run.progress"]
            assert "New dinner: Chicken pulao" in progress
            dinner = second_plan["meal_plan"]["days"][0]["meals"][2]
            assert dinner["title"] == "Chicken pulao" and dinner["slot"] == "dinner"
            before, after = first_plan["meal_plan"]["days"][0]["meals"], second_plan["meal_plan"]["days"][0]["meals"]
            assert [m["title"] for m in after[:2]] == [m["title"] for m in before[:2]]
            assert "masoor_dal" not in {i["name"] for i in second_plan["grocery_list"]["items"]}
            assert abs(second_plan["per_day"]["Monday"]["calories_delta"]) <= 100  # re-sized to target

            again, _ = receive_until(ws, "hitl.required")
            assert again["kind"] == "plan_approval" and world.store.sends == []  # still nothing sent
            ws.send_json({"type": "hitl.response", "kind": "plan_approval", "value": "approved"})
            receive_until(ws, "cart.ready")

        assert len(world.store.sends) == 1
        assert "masoor dal" in client.get(f"/api/runs/{run_id}").json()["meal_spec_json"]["dislikes"]
        planning = [p for p, _ in world.llms[0].calls if p != "pick"]
        assert planning == ["plan", "swap"]  # one call for the swap, no repairs needed
        swap_prompt = next(user for purpose, user in world.llms[0].calls if purpose == "swap")
        assert "not a fan of dal" in swap_prompt and "Monday's dinner" in swap_prompt


def test_swap_of_missing_meal_asks_again_without_llm():
    world = World()
    with TestClient(create_app(world.deps())) as client:
        run_id = start(client)
        with open_events(client, run_id) as ws:
            receive_until(ws, "hitl.required")
            ws.send_json({"type": "hitl.response", "kind": "plan_approval",
                          "value": {"swap": {"day": "Friday", "slot": "dinner"}}})  # 1-day plan
            again, seen = receive_until(ws, "hitl.required")
            assert again["kind"] == "plan_approval"
            assert "There's no dinner on Friday to swap" in [m.get("message") for m in seen]
        assert [p for p, _ in world.llms[0].calls] == ["plan", "pick"]   # no AI call for the impossible swap
