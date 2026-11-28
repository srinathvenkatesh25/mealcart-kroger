"""Who is asking: the signed-in Supabase user, or the one built-in user in local mode.

The page signs in with Supabase Auth and sends the session's access token as `Authorization: Bearer ...`
(on the WebSocket, as its first message: browsers can't set WebSocket headers, and a token in the URL would
end up in access logs). The token is checked with Supabase itself (GET /auth/v1/user), and the answer is
cached for a minute, so no JWT keys or libraries are needed here.

With SUPABASE_URL unset, every request is the built-in user (local runs and the tests).
"""

import time

import httpx
from fastapi import HTTPException, Request

from app import db
from app.config import get_settings

CACHE_S = 60
_cache: dict[str, tuple[str, float]] = {}       # access token -> (user id, expires at)
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=10)
    return _http


def use_client(client: httpx.AsyncClient | None) -> None:
    """Tests swap in a client with a mock transport."""
    global _http
    _http = client
    _cache.clear()


class SignInRequired(HTTPException):
    def __init__(self, detail: str = "Sign in to continue."):
        super().__init__(401, detail)


async def user_for_token(token: str) -> str:
    """The Supabase user id for an access token; raises SignInRequired if it isn't valid."""
    s = get_settings()
    if not s.supabase_url:
        return s.single_user_id
    if not token:
        raise SignInRequired()
    hit = _cache.get(token)
    if hit and hit[1] > time.time():
        return hit[0]
    try:
        r = await _client().get(f"{s.supabase_url.rstrip('/')}/auth/v1/user",
                                headers={"Authorization": f"Bearer {token}", "apikey": s.supabase_anon_key})
    except httpx.HTTPError as e:
        raise HTTPException(503, "Couldn't check your sign-in. Try again in a moment.") from e
    if r.status_code != 200 or not r.json().get("id"):
        raise SignInRequired("Your sign-in expired. Sign in again.")
    user_id = str(r.json()["id"])
    if len(_cache) > 1000:
        _cache.clear()
    _cache[token] = (user_id, time.time() + CACHE_S)
    await db.ensure_user(user_id)
    return user_id


async def current_user(request: Request) -> str:
    """FastAPI dependency: the signed-in user's id."""
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    return await user_for_token(token)
