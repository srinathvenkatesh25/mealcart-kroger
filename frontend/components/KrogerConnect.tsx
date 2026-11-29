"use client";

import { useEffect, useState } from "react";
import {
  ApiError, type HeldCart, krogerCartCleared, krogerDisconnect, krogerHeldCart, krogerLoginUrl, krogerStatus,
  krogerStoreOnline, krogerStores,
} from "@/lib/api";
import type { KrogerStatus, KrogerStore } from "@/lib/types";

const RETURN: Record<string, string> = {
  connected: "Kroger is connected.",
  declined: "Kroger sign-in was cancelled.",
  failed: "Kroger sign-in didn't finish. Try Connect Kroger again.",
};

interface Props {
  zip: string;
  storeId: string | null;
  storeName: string;
  onStore: (store: { id: string | null; name: string }) => void;
}

const CONFIRM_KEY = "mealcart.storeConfirmed";

/** The store the user last confirmed as their Kroger account's pickup store (remembered in this browser). */
function readConfirmed(): string | null {
  try {
    return localStorage.getItem(CONFIRM_KEY);
  } catch {
    return null;
  }
}

function writeConfirmed(id: string): void {
  try {
    localStorage.setItem(CONFIRM_KEY, id);
  } catch {
    // not remembered next time; fine
  }
}

/** Connect a Kroger account (sign-in happens on Kroger's own page) and pick the store to plan and shop for. */
export default function KrogerConnect({ zip, storeId, storeName, onStore }: Props) {
  const [status, setStatus] = useState<KrogerStatus | null>(null);
  const [stores, setStores] = useState<KrogerStore[] | null>(null);
  // Back from Kroger's sign-in page (?kroger=connected): say how it went. Rendered only in the browser.
  const [message, setMessage] = useState<string | null>(
    () => RETURN[new URLSearchParams(window.location.search).get("kroger") ?? ""] ?? null);
  const [looking, setLooking] = useState(false);
  const [offline, setOffline] = useState<string | null>(null);   // a picked store with no searchable products
  const [held, setHeld] = useState<HeldCart | null>(null);         // what MealCart has added to the Kroger cart
  const [clearing, setClearing] = useState(false);
  // Kroger's API can't tell which store the account uses, and the cart goes to that one: a run priced at
  // Oakland while the account picked up at Mt Zion came back with "out of stock" items. Make the user confirm.
  const [confirmed, setConfirmed] = useState(() => Boolean(storeId) && readConfirmed() === storeId);

  useEffect(() => {
    if (window.location.search.includes("kroger=")) window.history.replaceState(null, "", window.location.pathname);
    krogerStatus().then(setStatus).catch(() => setStatus(null));
    krogerHeldCart().then(setHeld).catch(() => setHeld(null));
  }, []);

  async function cartCleared() {
    setClearing(true);
    try {
      await krogerCartCleared();
      setMessage("Noted. MealCart won't treat those items as already in your cart.");
      setHeld(await krogerHeldCart());
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Couldn't reach the MealCart server.");
    } finally {
      setClearing(false);
    }
  }

  async function find() {
    setLooking(true);
    setMessage(null);
    try {
      const found = await krogerStores(zip);
      setStores(found);
      if (found.length === 0) setMessage(`No Kroger-family stores near ${zip}.`);
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Couldn't reach the MealCart server.");
    } finally {
      setLooking(false);
    }
  }

  async function connectKroger() {
    try {
      window.location.href = await krogerLoginUrl();      // Kroger's own sign-in page
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Couldn't reach the MealCart server.");
    }
  }

  async function disconnect() {
    await krogerDisconnect();
    setStatus((s) => (s ? { ...s, connected: false } : s));
  }

  const options = stores ?? (storeId ? [{ id: storeId, name: storeName, chain: "", address: "" }] : []);

  return (
    <fieldset className="grid kroger">
      <legend>Your Kroger store</legend>
      <div className="field field-wide">
        <span>Kroger account</span>
        {status === null ? (
          <small>Checking…</small>
        ) : !status.configured ? (
          <small className="warn">Kroger isn&apos;t set up yet: add KROGER_CLIENT_ID and KROGER_CLIENT_SECRET to .env and restart the server.</small>
        ) : status.connected ? (
          <p className="row">
            <span>✓ Connected{status.env !== "production" ? ` (${status.env})` : ""}</span>
            <button type="button" className="btn btn-quiet" onClick={disconnect}>Disconnect</button>
          </p>
        ) : (
          <p className="row">
            <button type="button" className="btn btn-primary" onClick={connectKroger}>Connect Kroger</button>
            <small>You sign in on Kroger&apos;s page; MealCart never sees your password.</small>
          </p>
        )}
      </div>

      {status?.connected && held && held.count > 0 && (
        <div className="cart-held field-wide" role="region" aria-label="Items already in your Kroger cart">
          <p>
            <b>Your Kroger cart already has {held.count} item{held.count === 1 ? "" : "s"} from earlier MealCart runs</b>
            {" "}({held.items.slice(0, 3).map((i) => i.product_name).join(", ")}{held.items.length > 3 ? ", …" : ""}).
            A new plan adds to them.
          </p>
          <p className="row">
            <a className="btn btn-primary" href={held.cart_url} target="_blank" rel="noreferrer">
              Open my Kroger cart to remove them
            </a>
            <button type="button" className="btn btn-quiet" disabled={clearing} onClick={cartCleared}>
              {clearing ? "Saving…" : "I've emptied it"}
            </button>
          </p>
          <small>
            Kroger doesn&apos;t let apps remove items from your cart, so you do this on Kroger. Then click
            &ldquo;I&apos;ve emptied it&rdquo; so MealCart stops counting them.
          </small>
        </div>
      )}

      <div className="field field-wide">
        <span>Store</span>
        <p className="row">
          <select required value={storeId ?? ""} aria-label="Kroger store"
            onChange={(e) => {
              const picked = options.find((o) => o.id === e.target.value);
              onStore({ id: picked?.id ?? null, name: picked?.name ?? "" });
              setOffline(null);
              setConfirmed(Boolean(picked) && readConfirmed() === picked?.id);
              if (picked) {
                krogerStoreOnline(picked.id)
                  .then((online) => setOffline(online ? null : picked.name))
                  .catch(() => setOffline(null));
              }
            }}>
            <option value="" disabled>{options.length ? "Choose a store" : "Find stores near your ZIP first"}</option>
            {options.map((o) => (
              <option key={o.id} value={o.id}>{o.name}{o.address ? `, ${o.address}` : ""}</option>
            ))}
          </select>
          <button type="button" className="btn btn-quiet" disabled={zip.length !== 5 || looking || !status?.configured}
            onClick={find}>{looking ? "Looking…" : "Find stores"}</button>
        </p>
        <small>Pick the store selected in your Kroger account: Kroger adds items to that store&apos;s cart.</small>
        {storeId && (
          <label className="store-confirm">
            <input type="checkbox" required checked={confirmed}
              onChange={(e) => {
                setConfirmed(e.target.checked);
                if (e.target.checked) writeConfirmed(storeId);
              }} />
            <span>
              {storeName || "This store"} is the pickup store in my Kroger account. Check the store name at the top of{" "}
              <a href="https://www.kroger.com/cart" target="_blank" rel="noreferrer">your Kroger cart</a>: prices and
              stock here are for this store.
            </span>
          </label>
        )}
        {offline && (
          <small className="warn" role="alert">
            {offline} has no products MealCart can search (some Kroger-family stores aren&apos;t on Kroger&apos;s online
            catalog). Pick another store.
          </small>
        )}
      </div>
      {message && <p className="notice" role="status">{message}</p>}
    </fieldset>
  );
}
