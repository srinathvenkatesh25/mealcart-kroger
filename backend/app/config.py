from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Any OpenAI-compatible endpoint: Gemini free tier, local Ollama, Groq, OpenRouter...
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_key: str = ""
    llm_model: str = "gemini-3.8-flash"
    # Tried in order when the current model's quota is used up or it's overloaded.
    # "model" = same provider as LLM_BASE_URL; "provider:model" = another provider
    # (groq, cerebras, deepseek, openrouter, ollama, gemini), using that provider's key below.
    # Entries whose provider has no key set are skipped, so listing more is harmless.
    # Gemini's free tier gives each model its own daily quota, so more models = more runs a day.
    llm_fallbacks: str = "gemini-3.7-flash,gemini-3.6-flash,gemini-3.5-flash,groq:openai/gpt-oss-120b"
    llm_max_tokens: int = 16000  # a 7-day plan is ~11k output tokens
    # A free model can accept a request and never answer; give up on it after this and try the next one.
    # Generous on purpose: Gemini Flash has taken ~220 s to write a full week (~5k tokens).
    llm_timeout_s: float = 300
    # Store choice, product picks and intake write a few hundred tokens; a minute and a half is plenty.
    llm_short_timeout_s: float = 90
    # A model that is silent this long is "slow": the same request also goes to the next model and the first
    # answer wins. (A healthy model can take minutes before its first byte, so waiting alone can't tell slow
    # from dead.) Small tasks hedge sooner because their answers are tiny.
    llm_hedge_after_s: float = 45
    llm_hedge_after_short_s: float = 20
    llm_stall_s: float = 60   # longest silence allowed once an answer has started streaming
    # A model to try first for everything (a label from LLM_FALLBACKS, e.g. "deepseek:deepseek-flash").
    # The others stay as backups, in their usual order.
    llm_preferred: str = ""
    # Small tasks try this provider's model first (a label prefix from LLM_FALLBACKS), then the usual order.
    llm_short_tasks_first: str = "groq:"
    # Hard stop on AI calls in one run, so a repair loop can't quietly burn a day's free quota.
    # A normal run makes 5 to 10.
    llm_max_calls_per_run: int = 40
    groq_api_key: str = ""
    cerebras_api_key: str = ""      # free trial tier, very fast: https://cloud.cerebras.ai
    # pay-as-you-go (a small one-time free grant for new accounts); DS_API_KEY is accepted as a short name
    deepseek_api_key: str = Field("", validation_alias=AliasChoices("deepseek_api_key", "ds_api_key"))
    openrouter_api_key: str = ""
    gemini_api_key: str = ""  # only needed if Gemini is a fallback rather than LLM_BASE_URL
    # Days planned per LLM call. 7 = one call per week (free tiers cap requests/day);
    # use 1 for small local models that struggle with long replies.
    llm_days_per_call: int = 7
    usda_api_key: str = ""
    # Kroger public API (https://developer.kroger.com): the app's ID and secret; the user signs in on Kroger.
    kroger_client_id: str = ""
    kroger_client_secret: str = ""
    kroger_env: str = "certification"     # certification (api-ce.kroger.com) or production (api.kroger.com)
    kroger_redirect_uri: str = "http://localhost:8000/api/kroger/callback"
    profile_root: str = "profiles"   # per-user private files: the Kroger sign-in tokens
    database_path: str = "./mealcart.db"
    # Hosted: Supabase Postgres (the pooler's session-mode connection string, with the database password).
    # Empty = local SQLite at database_path / checkpoint_path.
    database_url: str = ""
    # Hosted: Supabase Auth checks each request's sign-in. Empty = local mode with one built-in user.
    supabase_url: str = ""
    supabase_anon_key: str = ""          # public by design; sent with the sign-in check
    # Encrypts each user's Kroger tokens in the database (Fernet key; see DEPLOY.md to generate one).
    token_encryption_key: str = ""
    checkpoint_path: str = "./checkpoints.db"
    single_user_id: str = "user_default"
    web_origins: str = "http://localhost:3000,http://127.0.0.1:3000"


def web_origins() -> list[str]:
    """WEB_ORIGINS as clean origins. A browser's Origin header has no trailing slash, quotes or spaces, so
    "https://x.vercel.app/" in the setting would silently block the page (CORS); tolerate those slips."""
    return [o.strip().strip("'\"").rstrip("/") for o in get_settings().web_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
