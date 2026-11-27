"use client";

import { useEffect, useRef } from "react";
import type { CartReport, CoverageRow, LlmUsage } from "@/lib/types";
import UsageLine from "./UsageLine";

const name = (s: string) => s.replace(/_/g, " ");
const usd = (n: number) => `$${n.toFixed(2)}`;

export default function CartReview({ report, complete, budget, usage }: {
  report: CartReport; complete: boolean; budget: number | null; usage: LlmUsage | null;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  // The cart appears at the top of the page; bring it into view once, when it arrives.
  useEffect(() => {
    heading.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    heading.current?.focus({ preventScroll: true });
  }, []);
  const missing = report.coverage.filter((c) => !c.covered);
  const lineFor = (item: string) => report.lines.find((l) => l.grocery_item === item);
  const stores = report.stores?.length ? report.stores : [report.store];
  const multi = stores.length > 1;
  const elsewhere = report.buy_elsewhere ?? [];
  // With several stores, items are grouped under the store whose cart they're in.
  const groups: { store: string | null; rows: CoverageRow[] }[] = multi
    ? [
        ...stores.map((store) => ({ store, rows: report.coverage.filter((c) => c.store === store) })),
        { store: null, rows: report.coverage.filter((c) => !c.store) },
      ].filter((g) => g.rows.length > 0)
    : [{ store: null, rows: report.coverage }];

  const row = (c: CoverageRow) => {
    const line = lineFor(c.item);
    return (
      <tr key={c.item} className={c.covered ? undefined : "is-missing"}>
        <td>
          <span className="tick" aria-label={c.covered ? "covered" : "not covered"}>{c.covered ? "✓" : "✗"}</span>
          {name(c.item)}
        </td>
        <td>
          {line ? <>{line.product_name} <span className="muted">({line.pack_size}) × {line.packs}</span></> : "—"}
          {line?.substituted_for && <span className="sub-note">substitute</span>}
        </td>
        <td className="num mono">{Math.round(c.grams_needed)} / {Math.round(c.grams_in_cart)} g</td>
        <td className="num mono">{line ? usd(line.line_total_usd) : "—"}</td>
      </tr>
    );
  };

  return (
    <section className="cart" aria-labelledby="cart-heading">
      <div className="section-head">
        <h2 id="cart-heading" ref={heading} tabIndex={-1}>{complete ? "Sent to your Kroger cart" : "Your cart needs a look"}</h2>
        <p>
          At <b>{stores.join(" and ")}</b> · subtotal <span className="mono">{usd(report.subtotal_usd)}</span>
          {budget !== null && (report.over_budget_by_usd
            ? <> · <span className="over">{usd(report.over_budget_by_usd)} over your {usd(budget)} budget</span></>
            : <> · within your {usd(budget)} budget</>)}
        </p>
      </div>

      <div className="cart-sum">
        <div><strong>{usd(report.subtotal_usd)}</strong><small>subtotal before fees</small></div>
        <div><strong>{report.coverage.length - missing.length}/{report.coverage.length}</strong><small>items sent</small></div>
        <div><strong>{elsewhere.length}</strong><small>to buy elsewhere</small></div>
        {budget !== null && (
          <div>
            <strong className={report.over_budget_by_usd ? "over" : undefined}>
              {report.over_budget_by_usd ? `+${usd(report.over_budget_by_usd)}` : usd(Math.max(0, budget - report.subtotal_usd))}
            </strong>
            <small>{report.over_budget_by_usd ? `over your ${usd(budget)} budget` : `left of your ${usd(budget)} budget`}</small>
          </div>
        )}
        {budget !== null && budget > 0 && (
          <div className="cart-sum-bar">
            <div className={`bar${report.over_budget_by_usd ? " is-over" : ""}`}>
              <span style={{ width: `${Math.min(100, (report.subtotal_usd / budget) * 100)}%` }} />
            </div>
          </div>
        )}
      </div>

      {!complete && missing.length > 0 && (
        <p className="callout">
          {missing.length} item{missing.length > 1 ? "s aren't" : " isn't"} fully in the cart:{" "}
          {missing.map((m) => name(m.item)).join(", ")}. Add {missing.length > 1 ? "them" : "it"} yourself on Kroger,
          or start a new plan.
        </p>
      )}

      <table className="receipt">
        <thead>
          <tr><th scope="col">For</th><th scope="col">Sent to your cart</th><th scope="col" className="num">Need / sent</th>
            <th scope="col" className="num">Price</th></tr>
        </thead>
        {groups.map((g) => (
          <tbody key={g.store ?? "none"}>
            {multi && (
              <tr className="store-row">
                <th scope="rowgroup" colSpan={3}>{g.store ?? "Not found at any store"}</th>
                <td className="num mono">{g.store && report.subtotals ? usd(report.subtotals[g.store] ?? 0) : ""}</td>
              </tr>
            )}
            {g.rows.map(row)}
          </tbody>
        ))}
        <tfoot>
          <tr><th scope="row" colSpan={3}>Subtotal before fees{multi ? `, ${stores.length} stores` : ""}</th>
            <td className="num mono">{usd(report.subtotal_usd)}</td></tr>
        </tfoot>
      </table>

      {elsewhere.length > 0 && (
        <section className="elsewhere" aria-labelledby="elsewhere-heading">
          <h3 id="elsewhere-heading">Buy these at another shop</h3>
          <p className="muted">You chose to keep these for your cuisine; {stores[0]} doesn&apos;t sell them, so they weren&apos;t sent.</p>
          <ul>{elsewhere.map((e) => <li key={e}>{name(e)}</li>)}</ul>
        </section>
      )}

      {report.notes.length > 0 && (
        <ul className="notes">{report.notes.map((n) => <li key={n}>{n}</li>)}</ul>
      )}

      <UsageLine usage={usage} />

      <div className="checkout">
        <p>
          Kroger doesn&apos;t let apps read your cart, so this is what MealCart sent. Open your Kroger cart to check the
          items and quantities, then check out there. MealCart never checks out.
        </p>
        <a className="btn btn-primary" href={report.cart_url || "https://www.kroger.com/cart"} target="_blank" rel="noreferrer">
          Open my Kroger cart
        </a>
      </div>
    </section>
  );
}
