# MealCart Agent: project report

## 1. What it is

A single-user web app. You give it daily calorie and protein targets plus how you like to cook
(cuisine, time per meal, equipment, dislikes). It plans a week of meals, checks every day against
USDA nutrition data, then fills your Instacart cart using a real Chrome session. It stops at a
filled, verified cart. **It has no checkout code path, and the browser it opens refuses checkout
and payment pages.**

Size: about 3,500 lines of Python, 1,300 lines of TypeScript, 233 automated tests.

## 2. How a run works

```
form or sentence
  → intake        resolves contradictions (e.g. chicken + vegetarian), warns about odd targets
  → plan          AI picks meals and ingredients in raw grams
  → solve         software sizes every portion to the day's calories and protein
  → validate      deterministic checks; failures go back to the AI as specific hints (max 3 rounds)
  → consolidate   one grocery list for the week, pantry removed, substitutes attached
  → approve       you see the week and the list; approve, edit, swap a meal, or cancel
  → shop          Chrome on Instacart: pick a store, pick products, add to cart
  → verify        read the cart back from the page and compare it with the list
```

Nothing touches Instacart before you approve. Swapping a meal sends the run back through
solve → validate → consolidate and asks you again.

## 3. Design decisions that matter

| Decision | Why |
|---|---|
| **The AI never does arithmetic.** Portions come from a bounded least-squares solver over USDA numbers. | Language models are unreliable at gram-level maths across 35 meals. The solver makes "within 5% calories, 10 g protein" reachable on the first pass. |
| **Everything the AI is told, Python checks.** Allergies, dislikes, diet, prep time, equipment, step count, variety. | A prompt is a request, not a guarantee. Each failure becomes a named repair hint. |
| **Only calories and protein are targets.** Carbs and fat are shown, never gated. | Product decision: two targets are far easier to hit exactly, and these are the numbers the user cares about. |
| **Raw weights everywhere, "raw" in every USDA search.** | Rice is about 365 kcal per 100 g raw and 130 cooked; mixing them silently breaks the totals. |
| **No browser-agent framework.** Playwright runs fixed steps; the AI only chooses among scraped search results. | Deterministic, cheap (a few calls per run), debuggable, and checkout can't be reached because no code path exists. |
| **Pauses keep the browser open.** Login codes, CAPTCHAs, substitutions and "clear your cart?" wait in memory; the plan approval is checkpointed to disk. | Restarting the browser to ask a question would lose the session; secrets must never reach disk. |
| **Free AI only, with fallback across models and providers.** | The project is meant to cost nothing to run. |

## 4. Risks, and what we actually hit

| Risk | What happened | Mitigation |
|---|---|---|
| **Accidental purchase** | Not triggered, but the browser is logged in. | No checkout code path; a request guard aborts checkout, order and payment URLs and GraphQL operations (tested against a real browser); no saved card on the account; the guard fails closed. |
| **Guard crashing the login** | Instacart sends some POST bodies as binary; the guard read them as text and crashed mid-login. | Bodies decoded leniently; any request the guard can't check is blocked, not allowed. A binary request is now part of the browser tests. |
| **Site behaviour differs from assumptions** | The login code step has no Continue button; an item already in the cart shows only a collapsed "Quantity" button instead of Add. The second broke re-runs: they reported every item "unavailable". | Both handled and unit-tested from text captured live; a re-run of an already-filled cart adds nothing and verifies. |
| **Wrong nutrition match** | USDA's top hit for "turmeric, ground" was bison; "paneer" matched cream cheese; "sweet potato" matched the leaves. | Results must contain the food's own words; USDA's head name must match; raw preferred; aliases for staples; paneer taken from two USDA brand labels. 38 staples re-checked live. |
| **AI quota** | Gemini's free tier allows about 20 requests per model per day. A first design spent 6 on one plan. | Whole week per call, one call per repair round; four Gemini models in order, then Groq; a per-run cap of 40 calls; usage shown on the page. |
| **Small free tiers** | Groq caps a request at 8,000 tokens and 8,000 per minute. A repair of 7 days was 17,428 tokens and killed a run. | Oversized requests split in halves automatically (plan and repair); short rate limits are waited out, long ones switch model; every switch appears in the activity feed. |
| **Contradictory input** | "Vegetarian" ticked with "Main protein: chicken": every chicken meal failed validation and a full-week repair was attempted. | Conflicts resolved at intake with a visible notice; the prompt spells out what each restriction forbids. |
| **Optimistic AI timings** | "One-pot chicken pulao" labelled 5 minutes; "2-minute" snacks made from dried chickpeas. | Minimum cooking times for rice, dal, dried beans, raw meat and potato; meals can only be raised, and impossible ones are swapped. On real saved plans this corrected 10 to 14 of 35 meals and flagged 2 as impossible. |
| **Lost work on restart** | Stopping the server while waiting for approval resolved the question and failed the run on restart. | An unanswered approval stays open in the database; the run resumes from its checkpoint without re-planning. Other interrupted runs fail visibly. |
| **Stale server** | A fix didn't take effect because the server was never restarted. | RUNNING.md says to restart after backend changes and lists the symptoms. |
| **Hidden vs visible browser** | Shopping first opened a visible Chrome window, which is unnecessary when you're signed in. | `BROWSER_MODE`: `auto` (default) shops hidden and opens a window only for sign-in; `hidden`; `visible`. Hidden Chrome is easier for a site to flag as a bot and can't pass a CAPTCHA, so a human check mid-run stops the run with an explanation instead of reporting items as "unavailable". Live runs against Instacart worked hidden. |
| **Terms of service** | Instacart's terms discourage automated access. | Personal, human-paced use on one account, one run at a time (profile lock); the AI never solves CAPTCHAs, you do. |
| **Layout changes** | Selectors can break when Instacart changes its pages. | Role and accessible-name selectors, all in one file ([instacart.py](../backend/app/shopping/instacart.py)); parsers tested on captured page text. |

## 5. What was verified

- **233 automated tests.** Unit tests for the validator, solver, USDA ranking, pack-size parsing,
  consolidator, timing floors and the checkout guard; graph tests for repair, swap and approval;
  full API and websocket runs (login pause, approval after a server restart, reconnect replay,
  secrets absent from the database); and browser tests of login, saved sessions and the guard in
  real headless Chrome against a local fake site.
- **Live checks** against the real services: a 7-day plan from Gemini and from Groq passing every
  check; 38 USDA lookups; a real 5-item Instacart cart filled, re-run twice with nothing added,
  and read back as covered; the checkout guard blocking real checkout traffic; Groq's real 413.
- **Not covered by automation:** a full live plan-to-cart run is done by hand (it depends on live
  quotas and your Instacart session), and the web page was checked with scripted browser runs and
  screenshots rather than a UI test suite.

## 6. Known limits

- Mac and `http://localhost:3000` only. The server has no password and can drive your logged-in
  Instacart session, so it is deliberately not reachable from other devices.
- Depends on free AI tiers: a heavy day can use every model's quota, and Groq alone makes a full
  week slow (it waits for its per-minute allowance).
- Prices and totals are before fees and tax; the estimate before shopping needs prices from an
  earlier cart.
- The ZIP code is checked against the delivery address saved on your Instacart account, not used to change it; a mismatch is a warning. Stores and prices follow the account's address.
- Store choice is lazy: one AI call shortlists stores in the order to try them, the first gets the whole list, and only the items it lacks are looked for at the next stores, up to three; each store is a separate cart with its own fees.
- Pack sizes with unreadable text default to one pack with a note; loose produce uses an estimated
  weight per item (onion about 150 g), which affects how many are bought, never the nutrition.
- Carbs and fat are reported per day, per meal and per ingredient, but not targeted.

## 6b. Not built, on purpose

- Hosting for many users and learning preferences over time: planned as the next phases (accounts,
  encrypted per-user Kroger tokens, a paid AI key with per-user limits, Kroger's consent for volume).
- Access from a phone or another device (needs a login step before the server is exposed).

## 7. v2: from Instacart automation to Kroger's public API

**Why.** v1 drove Instacart's website with Playwright. Instacart's terms do not authorise automated systems
("bots, scripts, … agentic browsers … AI-powered systems") on a user's account without permission, and v1
needed Chrome and a saved sign-in on every machine. Instacart's own Developer Platform can only create a
shopping-list link, not fill a cart. Kroger publishes a self-serve public API where the user signs in on
Kroger's page (OAuth2) and the app may search products and add to that user's cart.

**What changed.**
- `shopping/kroger.py` is the only module that knows Kroger: sign-in tokens (kept in a private file),
  store locations, product search (cached per store and term), and one batched cart add.
- The store shapes the plan: `inventory` checks the cuisine's staples (`shopping/cuisines.yaml`) before
  planning, and `cuisine_gap` asks the user what to do if core ones are missing (substitute, buy elsewhere,
  or mix in cuisines the store fully stocks). The planner is told what the store sells and doesn't, and the
  validator rejects ingredients the store is known not to sell.
- `stock_check` searches every grocery item before approval: real Kroger prices for the budget check, and
  items the store doesn't sell go back to the repair loop.
- The shopper is one store, one AI pick call, one cart add. Removed: Playwright, the Chrome profile, the
  login, CAPTCHA and cart-clearing pauses, multi-store shopping, and the checkout guard (Kroger's public API
  has no ordering endpoint).

**Trade-offs accepted.**
- Kroger's cart API is add-only and can't be read back. The report shows what was sent; every send is
  recorded, and sending the same products again within a week needs a yes. Kroger's FAQ says a negative
  quantity removes items, but the live API refuses it (CART-2012, 2026-11-28), so emptying the cart is done
  on kroger.com: the form links there and the user tells MealCart when it's done.
- Items go to the store selected in the user's Kroger account, so the user must pick that same store.
- Kroger-family stores only; per-app daily limits (products 10,000, cart 5,000), shared by all users once
  hosted; fulfilment flags are "approved for", not "in stock".
- Kroger's FAQ says products carry no nutrition data, but live results do include nutrition and allergen
  fields. USDA stays the one nutrition source; the allergen fields are a candidate for checking allergens on
  the exact product, a Checkpoint 2 feature that v1 couldn't do.

**Verified so far.** 251 automated tests with a mocked Kroger API, a fake store and a scripted AI, plus
TypeScript and lint checks. A read-only check against Kroger's production API (2026-11-27) confirmed the app
token, store search and product search, and its responses are now test fixtures. It also found that the
Kroger-family store nearest Champaign (a Ruler Foods) has no searchable catalog, and that a paneer search
returns a ready meal and pans; both are now handled. **Not yet verified live:** the Kroger sign-in and a cart
add, and how per-pound produce quantities behave in the cart.

## 8. Phase 2: hosted for other people, on free tiers

- **Where it runs:** the page on Vercel, the agent on Render (one free web service), and data and sign-in on
  Supabase. Vercel can't host the agent: runs take minutes, approvals wait up to 15 minutes, and progress
  streams over a WebSocket.
- **Two modes, one codebase:** with no Supabase settings it runs locally as before (SQLite, one built-in user).
  Hosted, `db.py` runs the same SQL on Supabase Postgres through the session pooler, and LangGraph's
  checkpoints are stored there too.
- **Sign-in:** an email link through Supabase Auth. The API checks every request's token with Supabase, takes
  the user from it, never from the request, and treats anyone else's run as not existing. The WebSocket's
  first message is the sign-in, so tokens never appear in URLs or logs.
- **Kroger per user:** tokens are encrypted before they reach the database. The Kroger sign-in is tied to the
  user through a stored OAuth state that works once and expires.
- **Locked down:** row-level security is on for every table, including LangGraph's, with no policies, so the
  public key in the page can sign people in and nothing more.
- **Free-tier trade-off:** Render sleeps the API after 15 idle minutes. The page wakes it, with a message,
  and keeps it awake while a plan is open. Approvals survive a sleep; a question pending mid-shop doesn't.
- **Not built yet:** usage limits per user, more than one API instance (that needs a job queue and a shared
  event bus), and preference learning.

## 9. Running it

Locally: [RUNNING.md](../RUNNING.md). Hosted on free tiers: [DEPLOY.md](../DEPLOY.md).
