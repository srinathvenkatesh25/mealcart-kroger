"use client";

import type { HitlKind, Question } from "@/lib/types";

const TITLES: Record<HitlKind, string> = {
  plan_approval: "Approve the grocery list",
  cuisine_gap: "Your store is missing some staples",
  substitution_approval: "Approve a substitute",
  resend_approval: "Already in your Kroger cart",
};

const words = (xs: string[]) => xs.map((x) => x.replaceAll("_", " ")).join(", ");

/** The staples check, before any AI planning: what the store has and lacks, and what to do about it. */
function CuisineGap({ q, answer }: { q: Question; answer: (v: string) => void }) {
  const report = q.data?.report ?? {};
  return (
    <>
      <p>
        MealCart checked the staples of your cuisine{Object.keys(report).length > 1 ? "s" : ""} at{" "}
        <b>{q.data?.store ?? "your store"}</b> before planning.
      </p>
      <ul className="gap-list">
        {Object.entries(report).map(([cuisine, r]) => (
          <li key={cuisine}>
            <b>{cuisine[0].toUpperCase() + cuisine.slice(1)}:</b> {r.found.length} of {r.found.length + r.missing.length} found.
            {r.missing.length > 0 && <> Missing: {words(r.missing)}.</>}
          </li>
        ))}
      </ul>
      <div className="choices">
        <button className="btn btn-primary" onClick={() => answer("substitute")}>
          Use substitutes
          <small>Plan with similar foods this store sells, shown in the plan</small>
        </button>
        <button className="btn btn-quiet" onClick={() => answer("elsewhere")}>
          Buy those elsewhere
          <small>Keep the cuisine; the missing items go on a separate list</small>
        </button>
        <button className="btn btn-quiet" onClick={() => answer("mix")}>
          Mix in other cuisines
          <small>Add meals from cuisines this store fully stocks</small>
        </button>
      </div>
    </>
  );
}

/** A pause that needs you during a run. Plan approval is the Grocery list step. */
export default function QuestionCard({ question, onAnswer }: {
  question: Question; onAnswer: (kind: HitlKind, value: unknown) => void;
}) {
  const q = question;
  const answer = (value: unknown) => onAnswer(q.kind, value);

  let body: React.ReactNode = <p>{q.prompt}</p>;
  switch (q.kind) {
    case "cuisine_gap":
      body = <CuisineGap q={q} answer={answer} />;
      break;
    case "substitution_approval":
      body = (
        <>
          <p>{q.prompt.replace(/\s*\(yes\/no\)\s*$/i, "")}</p>
          <div className="row">
            <button className="btn btn-primary" onClick={() => answer("yes")}>Use the substitute</button>
            <button className="btn btn-quiet" onClick={() => answer("no")}>Skip this item</button>
          </div>
        </>
      );
      break;
    case "resend_approval":
      body = (
        <>
          <p>{q.prompt.replace(/\s*Send them again\?.*$/i, "")}</p>
          <div className="row">
            <button className="btn btn-primary" onClick={() => answer("no")}>Skip those, send the rest</button>
            <button className="btn btn-quiet" onClick={() => answer("yes")}>Send them again</button>
          </div>
        </>
      );
      break;
  }

  return (
    <section className="question" aria-live="assertive" aria-labelledby="question-title">
      <p className="eyebrow">Your answer is needed</p>
      <h2 id="question-title">{TITLES[q.kind]}</h2>
      {body}
    </section>
  );
}
