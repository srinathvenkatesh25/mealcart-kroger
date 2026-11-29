import { accessToken } from "./supabase";
import type { KrogerStatus, KrogerStore, MealSpec, RunRow } from "./types";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export class ApiError extends Error {}

/** fetch() to MealCart's API with the signed-in user's token (none in local mode). */
async function api(path: string, init: RequestInit = {}): Promise<Response> {
  const token = await accessToken();
  const headers = new Headers(init.headers);
  if (token) headers.set("authorization", `Bearer ${token}`);
  return fetch(`${API_URL}${path}`, { ...init, headers });
}

/**
 * Wait for the API to answer. Hosted on Render's free plan it sleeps when nobody uses it and takes about a
 * minute to wake; `onWaiting` is told once it's slower than a normal answer. Gives up after `limitMs`.
 */
export async function waitForServer(onWaiting: () => void, limitMs = 90_000): Promise<boolean> {
  const started = Date.now();
  // A sleeping Render service doesn't refuse the request: it holds it open while it wakes. So say "waking"
  // on a timer, not after an answer, and give each attempt its own time limit.
  const slow = setTimeout(onWaiting, 1500);
  try {
    while (Date.now() - started < limitMs) {
      try {
        const resp = await fetch(`${API_URL}/health`, { cache: "no-store", signal: AbortSignal.timeout(20_000) });
        if (resp.ok) return true;
      } catch {
        // asleep, waking or unreachable: try again
      }
      await new Promise((r) => setTimeout(r, 3000));
    }
    return false;
  } finally {
    clearTimeout(slow);
  }
}

/** Keep the hosted API awake while a run is open (it sleeps after 15 minutes without requests). */
export function pingServer(): void {
  fetch(`${API_URL}/health`, { cache: "no-store" }).catch(() => undefined);
}

async function asJson<T>(resp: Response): Promise<T> {
  if (resp.ok) return resp.json() as Promise<T>;
  let detail = `${resp.status} ${resp.statusText}`;
  try {
    const body = await resp.json();
    if (Array.isArray(body.detail)) {
      detail = body.detail.map((d: { loc: string[]; msg: string }) => `${d.loc.slice(1).join(".")}: ${d.msg}`).join("; ");
    } else if (body.detail) {
      detail = String(body.detail);
    }
  } catch {
    // keep the status text
  }
  throw new ApiError(detail);
}

export async function startRun(body: MealSpec | { text: string; store_id?: string | null; store_name?: string }): Promise<{ run_id: string }> {
  let resp: Response;
  try {
    resp = await api("/api/runs", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError(`Can't reach the MealCart server at ${API_URL}. Start it with: uvicorn app.main:app --app-dir backend`);
  }
  return asJson(resp);
}

export async function getRun(runId: string): Promise<RunRow | null> {
  const resp = await api(`/api/runs/${runId}`);
  if (resp.status === 404) return null;
  return asJson(resp);
}

export function eventsUrl(runId: string, since: number): string {
  return `${API_URL.replace(/^http/, "ws")}/api/runs/${runId}/events?since=${since}`;
}

/** Kroger's sign-in page for this user; the page sends the browser there. */
export async function krogerLoginUrl(): Promise<string> {
  const { url } = await asJson<{ url: string }>(await api("/api/kroger/login", { method: "POST" }));
  return url;
}

export async function krogerStatus(): Promise<KrogerStatus> {
  return asJson(await api(`/api/kroger/status`));
}

export async function krogerStores(zip: string): Promise<KrogerStore[]> {
  return asJson(await api(`/api/kroger/stores?zip=${encodeURIComponent(zip)}`));
}

export async function krogerDisconnect(): Promise<void> {
  await asJson(await api(`/api/kroger/disconnect`, { method: "POST" }));
}

/** Whether a store's products can be searched (some Kroger-family stores have no online catalog). */
export async function krogerStoreOnline(id: string): Promise<boolean> {
  const body = await asJson<{ online: boolean }>(await api(`/api/kroger/stores/${encodeURIComponent(id)}/check`));
  return body.online;
}

export interface HeldCart {
  items: { upc: string; product_name: string; item: string; quantity: number; last_sent: string }[];
  count: number;
  cart_url: string;
}

/** What MealCart has added to the Kroger cart, from its own record (Kroger's cart can't be read). */
export async function krogerHeldCart(): Promise<HeldCart> {
  return asJson(await api(`/api/kroger/cart`));
}

/** The user emptied the cart on kroger.com (Kroger's API can't remove items): reset MealCart's record. */
export async function krogerCartCleared(): Promise<{ forgotten: number; cart_url: string }> {
  return asJson(await api(`/api/kroger/cart/cleared`, { method: "POST" }));
}
