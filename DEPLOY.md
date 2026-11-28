# Deploying MealCart (free tiers)

| Part | Where | Plan |
|---|---|---|
| The page (Next.js) | Vercel | Hobby (free) |
| The API and agent (FastAPI) | Render | Free web service |
| Database and sign-in | Supabase, project `mealcart` (us-east-1) | Free |

Why the API isn't on Vercel: a run takes 1 to 2 minutes, then waits up to 15 minutes for the user's approval
and streams progress over a WebSocket. Vercel's functions are short-lived and don't keep WebSockets open, so
the agent runs as an ordinary server on Render, and the page on Vercel talks to it.

Do the steps in this order: each one needs an address from the one before.

## 1. Supabase (already created)

- Project: `mealcart`, URL `https://pndpxnfluwnqsmvaagtw.supabase.co`. The tables come from the migration
  `001_schema`. Row-level security is on for every table with no policies, so the public key can sign people
  in but can't read MealCart's data; only the API, using the database password, can.
- **Database password:** in the Supabase dashboard, open Project Settings, then Database, then Reset
  database password. Keep it for step 2.
- **Connection string:** click **Connect** at the top of the dashboard, then **Session pooler**, and copy the
  URI. It looks like `postgresql://postgres.pndpxnfluwnqsmvaagtw:[YOUR-PASSWORD]@aws-…pooler.supabase.com:5432/postgres`.
  Use the session pooler, not "Direct connection": the direct address is IPv6-only and Render can't reach it.
- **Publishable key:** in Project Settings, open API Keys and use the `sb_publishable_…` key. It's public by
  design.

## 2. Render: the API

1. Push this repository to GitHub.
2. In Render, choose **New**, then **Blueprint**, pick the repository, and Render reads `render.yaml`.
3. Fill in the secret values:

| Variable | Value |
|---|---|
| `DATABASE_URL` | the session pooler URI from step 1, with the password filled in |
| `SUPABASE_URL` | `https://pndpxnfluwnqsmvaagtw.supabase.co` |
| `SUPABASE_ANON_KEY` | the `sb_publishable_…` key |
| `TOKEN_ENCRYPTION_KEY` | run `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` once and paste the output. **Keep it:** changing it means everyone reconnects Kroger. |
| `WEB_ORIGINS` | leave as `https://example.com` for now; set it to the Vercel address in step 4 |
| `LLM_API_KEY`, `GROQ_API_KEY`, `USDA_API_KEY` | the same values as your local `.env` |
| `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET` | from developer.kroger.com |
| `KROGER_REDIRECT_URI` | `https://<your-render-name>.onrender.com/api/kroger/callback` |

4. Deploy. Open `https://<your-render-name>.onrender.com/health`, which should show `{"status":"ok"}`. The
   first start creates LangGraph's checkpoint tables in Supabase.

## 3. Vercel: the page

1. In Vercel, choose **Add New**, then **Project**, and import the repository.
2. Set **Root Directory** to `frontend`. The framework (Next.js) is detected.
3. Add these environment variables before the first build. Next bakes them into the page when it builds, so
   changing one later needs a redeploy:

| Variable | Value |
|---|---|
| `NEXT_PUBLIC_API_URL` | `https://<your-render-name>.onrender.com` |
| `NEXT_PUBLIC_SUPABASE_URL` | `https://pndpxnfluwnqsmvaagtw.supabase.co` |
| `NEXT_PUBLIC_SUPABASE_ANON_KEY` | the `sb_publishable_…` key |

4. Deploy and note the address, e.g. `https://mealcart.vercel.app`.

## 4. Sign-in for other people

Supabase's built-in email only sends sign-in links to your own Supabase team's addresses, a few per hour.
Anyone else needs one of these (both free):

- **Google sign-in (recommended).** No email sending, and one click for users.
  1. In Google Cloud Console, create an OAuth client of type **Web application**.
  2. Add `https://pndpxnfluwnqsmvaagtw.supabase.co/auth/v1/callback` as an authorized redirect URI.
  3. In Supabase, open Authentication, then Sign In / Providers, then **Google**. Paste the client ID and
     secret, and enable it.

  The page's **Continue with Google** button then works.
- **Email links for everyone.** Set up custom SMTP with a free email service, such as Resend or Brevo, under
  Authentication, then Emails, then SMTP Settings. This needs a domain you control. The default limit is then
  30 emails an hour.

## 5. Connect them

- **Render:** set `WEB_ORIGINS` to the Vercel address (no trailing slash) and save; Render redeploys.
- **Supabase:** open Authentication, then URL Configuration. Set **Site URL** to the Vercel address, and add
  it under **Redirect URLs**. The sign-in email link returns there.
- **Kroger:** on developer.kroger.com, add `https://<your-render-name>.onrender.com/api/kroger/callback` to your
  app's redirect URIs. Keep the localhost one for local runs.

## 6. Check it

1. Open the Vercel address and sign in with Google, or with an email link to your own address.
2. Under **Your Kroger store**, click **Connect Kroger**, sign in on Kroger, and you land back on MealCart
   showing "Connected".
3. Find stores, pick yours, plan a week, approve, then check kroger.com/cart.
4. Sign in with a second email in a private window: it doesn't see the first account's plans.

## Free-tier limits

- **Render sleeps the API after 15 minutes without requests,** and waking takes about a minute. The page shows
  "Waking up the server…" and keeps the API awake while a plan is open. A plan waiting for approval survives a
  sleep or restart, because it's saved in Supabase. A question asked during shopping (a substitute, or sending
  items again) doesn't survive: that run stops and asks you to start again.
- **Render's free hours are 750 a month per workspace,** enough for one service running all month. Don't add a
  second free Render service.
- **Render's free plan has about 512 MB of memory.** If the API restarts under load, check its memory graph.
- **Supabase pauses a free project after about a week without use.** Restore it from the dashboard.
- **The AI free tiers are shared by everyone using this deployment** (about 20 requests per Gemini model a
  day). There are no per-user limits yet.
- **Kroger's API limits are per app:** products 10,000 and cart 5,000 calls a day, shared by all users. Ask
  Kroger (APISupport@kroger.com) before inviting many people.
- **Deploys restart the API.** Avoid deploying while someone is mid-shop.
