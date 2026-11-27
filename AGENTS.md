# AGENTS.md

Guidance for AI coding tools (and people) working in this repository.

MealCart plans a week of meals to a calorie and protein target around what the user's Kroger store
sells, checks every day against USDA data, and adds the groceries to the user's Kroger cart through
Kroger's public API. It is single-user and runs on the user's own machine. **It never checks out.**

## Layout

```
backend/app/
  api/         REST (runs.py) and the per-run websocket (ws.py)
  graph/       LangGraph flow (graph.py, nodes.py), background runner, pause registry
  intake/      request → MealSpec, conflict and feasibility checks
  nutrition/   USDA lookup + cache, validator, portion solver, cooking-time floors, maps
  planner/     LLM client with model fallback (llm.py), prompts, plan/repair/swap
  shopping/    grocery list, pack sizes, Kroger API client, store inventory and cuisine staples, shopper
  hitl/        event shapes and the replayable event bus
frontend/      Next.js 16 page (app/, components/, lib/)
tests/         pytest; fakes.py holds the fake LLM, fake Kroger store and offline USDA table
docs/          build-plan.md (spec), project-report.md
```

## Commands

```bash
source .venv/bin/activate                     # Python 3.11
uvicorn app.main:app --app-dir backend        # API on :8000. Never add --reload: it kills a run mid-shop
cd frontend && npm run dev                    # page on :3000

pytest -q                                     # all tests, ~5 s, no network
cd frontend && npx tsc --noEmit && npx eslint .
```

The backend does not reload itself. After changing backend code, restart uvicorn, and only when no
run is in progress (`runs.status` is `running` or `awaiting_hitl`).

## Rules that must not be broken

1. **No checkout path.** The app calls only Kroger's product search, store locations, sign-in and
   cart *add* endpoints (`shopping/kroger.py`). Never add a call that orders, checks out or touches
   payment, and never automate kroger.com or any other site's pages: only Kroger's public API.
2. **Secrets stay in `.env`.** API keys never go in code, tests, docs, logs, commit messages or any
   `NEXT_PUBLIC_*` variable (those ship to the browser). `.env` is gitignored and kept read-only.
   Never overwrite it, e.g. with `cp .env.example .env`, when it already exists.
3. **Kroger sign-in tokens stay private.** They live in `profiles/<user>/kroger_token.json` (mode
   0600, gitignored), never in the database, checkpoints, logs or anything sent to the page. The
   user signs in on Kroger's own page; MealCart never sees a password.
4. **The LLM never does arithmetic.** Portions, macros, pack counts, prices and timings are computed
   in Python. Anything the LLM is told to respect is also checked in `nutrition/validator.py`.
5. **Tests never call live services.** Use `tests/fakes.py` (`ScriptedLLM`, `FakeStore`,
   `fake_lookup`) and `httpx.MockTransport` for Kroger. Live AI calls spend a small free quota (about
   20 requests per Gemini model a day), and Kroger's daily limits are per app.
6. **All Kroger API knowledge lives in `shopping/kroger.py`:** endpoints, scopes, field names and the
   JSON → `Candidate` mapping, tested on Kroger-shaped JSON in `tests/fixtures/kroger_*.json`. When
   Kroger's API changes, update the mapping and its fixture together.

## Conventions

- Ingredient names are canonical `snake_case`; grams are always **raw/dry** weights.
- Calories and protein are the only gated targets; carbs and fat are reported, not gated.
- One Kroger store per run: the one selected in the user's Kroger account (the cart API adds to that
  store and takes none of its own). The cart API is add-only, so sends are recorded in `cart_sends`.
- Pause kinds are the `HitlKind` literal in `backend/app/models.py`; add new ones there first.
- Cuisine staples live in `shopping/cuisines.yaml`; `core` ones missing at the store trigger the
  `cuisine_gap` question, `extra` ones only inform the planner.
- Match the surrounding style: small modules, docstrings that say why, no new dependencies
  without a reason.
- Commit messages: a plain summary of what changed and why. No tool attribution or co-author
  trailers.

## Next.js 16

This Next.js version has breaking changes from older releases. Before writing frontend code, read
the relevant guide in `frontend/node_modules/next/dist/docs/` rather than relying on memory.
`agentRules: false` in `frontend/next.config.ts` stops the dev server from writing its own
instruction files into `frontend/`; keep it.
