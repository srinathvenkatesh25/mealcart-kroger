# Running MealCart locally

> Product overview, personas and design decisions: see the [README](README.md). This page is the
> setup and run guide for your own machine (one user, no sign-in). To host it for other people on free
> tiers (Vercel, Render, Supabase), see [DEPLOY.md](DEPLOY.md).

MealCart plans a week of meals that hit your calorie and protein targets around what your Kroger store
sells, checks every day against USDA nutrition data, and adds the groceries to your Kroger cart through
Kroger's public API. **It never checks out. You do that yourself on Kroger.**

- How it was built and why: [docs/project-report.md](docs/project-report.md)
- Full spec: [docs/build-plan.md](docs/build-plan.md)

## What you need

- Python 3.11 and Node 20+ (no browser automation: nothing else to install)
- A Kroger customer account with your usual store selected (Kroger, Ralphs, Fred Meyer, King Soopers and
  other Kroger-family stores)
- Free API keys:
  - **Gemini** (the AI that plans meals): https://aistudio.google.com/apikey
  - **USDA FoodData Central** (nutrition data): https://api.data.gov/signup/
  - **Groq** (optional backup AI): https://console.groq.com
  - **Kroger Developer** app: https://developer.kroger.com (see below)

## Setup (once)

```bash
cd ~/mealcart-agent
python3.11 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
cp .env.example .env
cd frontend
npm install
```

Only copy `.env.example` the first time; never over an existing `.env`. Open `.env` and fill in
`LLM_API_KEY` (your Gemini key), `USDA_API_KEY`, and optionally `GROQ_API_KEY`.

### Register a Kroger app (about 15 minutes)

1. Create a free account at https://developer.kroger.com and register an application.
2. Turn on the **Products**, **Locations**, **Cart** and **Identity** APIs.
3. Set the redirect URI to `http://localhost:8000/api/kroger/callback`. If Kroger won't accept it, use the
   one it allows and put the same value in `KROGER_REDIRECT_URI`.
4. Copy the client ID and secret into `.env`:

```bash
KROGER_CLIENT_ID=
KROGER_CLIENT_SECRET=
KROGER_ENV=certification
KROGER_REDIRECT_URI=http://localhost:8000/api/kroger/callback
```

`certification` is Kroger's test environment, and only accepts keys made for it. If the form says Kroger
refused the sign-in and your app is a production app, set `KROGER_ENV=production`. Production means real
carts: items MealCart adds appear in your Kroger cart (it still never checks out).

## Run

Two terminals. Put nothing after the commands: zsh treats `#` comments as arguments.

Terminal 1, the server (leave it running; don't add `--reload`, which would kill a run mid-shop):

```bash
cd ~/mealcart-agent
source .venv/bin/activate
uvicorn app.main:app --app-dir backend
```

Terminal 2, the page:

```bash
cd ~/mealcart-agent/frontend
npm run dev
```

Open http://localhost:3000. **After changing any backend code, restart terminal 1.**

## Try it end to end

1. **Connect Kroger.** Under **Your Kroger store**, click **Connect Kroger** and sign in on Kroger's page.
   You come back to MealCart showing "Connected". MealCart never sees your password.
2. **Pick your store.** Enter your ZIP, click **Find stores**, and choose the store selected in your Kroger
   account. Kroger adds items to that store's cart, so the two must match.
3. **Set targets and a cuisine**, then click **Plan my week**.
4. **Cuisine check.** Before any AI planning, MealCart checks the cuisine's staples at your store. If core
   ones are missing (for example paneer or toor dal), it asks you to choose: use substitutes, buy those
   elsewhere, or mix in cuisines the store fully stocks.
5. **Read the week.** Every day is checked against your calories and protein. Click a meal for its
   ingredients, grams and steps. Swap a meal you don't like.
6. **Check the grocery list.** Every item has already been searched at your store, so the estimate uses
   real Kroger prices, and anything the store doesn't sell was replanned. Untick what you have.
7. **Confirm.** MealCart picks a product for each item and adds them all to your Kroger cart in one
   request. Items you chose to buy elsewhere are listed separately and never sent.
8. **Open your Kroger cart** (the button on the review) and check it. Kroger's API can't read a cart back,
   so the review shows what MealCart sent. Check out on Kroger yourself.
9. **Run again** and MealCart warns you before sending the same products a second time, because Kroger's
   API can't remove items. To start from an empty cart, use **Open my Kroger cart to remove them** on the
   form, empty it on Kroger, then click **I've emptied it**.

## When something goes wrong

| What you see | Why, and what to do |
|---|---|
| `zsh: number expected` or a folder named `#` | A `#` comment was pasted after a command. Run the commands exactly as written above. |
| "Can't reach the MealCart server" | Terminal 1 isn't running, or was stopped. Start it again. |
| A fix doesn't seem to apply | The server doesn't reload itself. Press Ctrl+C in terminal 1 and start it again. |
| "Kroger isn't set up yet" on the form | `KROGER_CLIENT_ID` or `KROGER_CLIENT_SECRET` is missing in `.env`. Add them and restart terminal 1. |
| Kroger's page says the redirect URI is invalid | The URI on your Kroger app and `KROGER_REDIRECT_URI` differ. Make them identical. |
| "Kroger sign-in didn't finish" | Click **Connect Kroger** again. |
| "Kroger needs you to sign in again" | Your sign-in expired. Click **Connect Kroger**, then start a new plan. |
| "Kroger's daily limit for this app is used up" | Kroger limits each app per day (products 10,000, cart 5,000). Searches are cached; try again tomorrow. |
| No stores found | Kroger-family stores only, within 50 miles. Try a nearby ZIP. |
| "has no products MealCart can search" after picking a store | Some Kroger-family stores (for example Ruler Foods) aren't in Kroger's online catalog. Pick a Kroger store. |
| Items missing from your Kroger cart | The cart is the store selected in your Kroger account. Make sure it's the store you picked in MealCart. |
| "AI model: ... quota used up. Switching to ..." | Normal. Gemini's free tier gives each model about 20 requests a day. The run continues on the next model. |
| "Every AI model ... is out of free quota" | All models are used up for today. Wait (the message says how long) or add another key. |
| "Heads up: Main protein 'chicken' conflicts with your restriction..." | Your protein and diet contradict. The protein was ignored. Fix the form to avoid this. |

## Tests

```bash
cd ~/mealcart-agent
source .venv/bin/activate
pytest -q          # all tests, about 5 seconds; fake AI, fake Kroger store, no network
cd frontend && npx next typegen && npx tsc --noEmit && npx eslint .
```

## Project layout

```
backend/app/   api/ graph/ intake/ nutrition/ planner/ shopping/ hitl/ + config, db, models
frontend/      Next.js page (app/, components/, lib/)
prompts/       every AI prompt, model settings and reply schemas (generated from the code)
tests/         unit, graph and API tests; fixtures/kroger_*.json
docs/          project report, build plan, original plan and review
```
