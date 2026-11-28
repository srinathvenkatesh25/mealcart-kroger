import type { KrogerStatus, KrogerStore, MealSpec, RunRow } from "./types";

export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export class ApiError extends Error {}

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
    resp = await fetch(`${API_URL}/api/runs`, {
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
  const resp = await fetch(`${API_URL}/api/runs/${runId}`);
  if (resp.status === 404) return null;
  return asJson(resp);
}

export function eventsUrl(runId: string, since: number): string {
  return `${API_URL.replace(/^http/, "ws")}/api/runs/${runId}/events?since=${since}`;
}

/** Where the "Connect Kroger" button goes: the server redirects to Kroger's own sign-in page. */
export const krogerLoginUrl = `${API_URL}/api/kroger/login`;

export async function krogerStatus(): Promise<KrogerStatus> {
  return asJson(await fetch(`${API_URL}/api/kroger/status`));
}

export async function krogerStores(zip: string): Promise<KrogerStore[]> {
  return asJson(await fetch(`${API_URL}/api/kroger/stores?zip=${encodeURIComponent(zip)}`));
}

export async function krogerDisconnect(): Promise<void> {
  await asJson(await fetch(`${API_URL}/api/kroger/disconnect`, { method: "POST" }));
}

/** Whether a store's products can be searched (some Kroger-family stores have no online catalog). */
export async function krogerStoreOnline(id: string): Promise<boolean> {
  const body = await asJson<{ online: boolean }>(await fetch(`${API_URL}/api/kroger/stores/${encodeURIComponent(id)}/check`));
  return body.online;
}

export interface HeldCart {
  items: { upc: string; product_name: string; item: string; quantity: number; last_sent: string }[];
  count: number;
  cart_url: string;
}

/** What MealCart has added to the Kroger cart, from its own record (Kroger's cart can't be read). */
export async function krogerHeldCart(): Promise<HeldCart> {
  return asJson(await fetch(`${API_URL}/api/kroger/cart`));
}

/** The user emptied the cart on kroger.com (Kroger's API can't remove items): reset MealCart's record. */
export async function krogerCartCleared(): Promise<{ forgotten: number; cart_url: string }> {
  return asJson(await fetch(`${API_URL}/api/kroger/cart/cleared`, { method: "POST" }));
}
