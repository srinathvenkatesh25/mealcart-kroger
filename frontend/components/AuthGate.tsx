"use client";

import type { Session } from "@supabase/supabase-js";
import { useEffect, useState } from "react";
import { waitForServer } from "@/lib/api";
import { supabase } from "@/lib/supabase";

/**
 * Hosted: sign in with Supabase (an email link), then wait for the API, which may be waking up on Render's
 * free plan. Local mode (no Supabase settings): render the page straight away.
 */
export default function AuthGate({ children }: { children: React.ReactNode }) {
  const [session, setSession] = useState<Session | null | undefined>(supabase ? undefined : null);
  const [server, setServer] = useState<"checking" | "waking" | "up" | "down">("checking");

  useEffect(() => {
    if (!supabase) return;
    supabase.auth.getSession().then(({ data }) => setSession(data.session));
    const { data } = supabase.auth.onAuthStateChange((_event, s) => setSession(s));
    return () => data.subscription.unsubscribe();
  }, []);

  useEffect(() => {
    let cancelled = false;
    waitForServer(() => !cancelled && setServer("waking")).then((up) => !cancelled && setServer(up ? "up" : "down"));
    return () => { cancelled = true; };
  }, []);

  if (supabase && session === undefined) return null;                // reading the saved session
  if (supabase && !session) return <SignIn />;
  if (server !== "up") return <ServerWait state={server} />;
  return (
    <>
      {supabase && session && (
        <div className="account-bar">
          <span>{session.user.email}</span>
          <button type="button" className="btn btn-quiet" onClick={() => supabase?.auth.signOut()}>Sign out</button>
        </div>
      )}
      {children}
    </>
  );
}

function ServerWait({ state }: { state: "checking" | "waking" | "down" }) {
  if (state === "checking") {
    return <main className="gate" aria-live="polite"><p className="wordmark">MealCart</p><p>Connecting…</p></main>;
  }
  return (
    <main className="gate" aria-live="polite">
      <p className="wordmark">MealCart</p>
      {state === "waking" ? (
        <>
          <h1>Waking up the server…</h1>
          <p>MealCart&apos;s server sleeps when nobody is using it. This takes about a minute.</p>
        </>
      ) : (
        <>
          <h1>Can&apos;t reach the server</h1>
          <p>It didn&apos;t answer within 90 seconds. Reload the page to try again.</p>
        </>
      )}
    </main>
  );
}

function SignIn() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function google() {
    setError(null);
    const { error: err } = await supabase!.auth.signInWithOAuth({
      provider: "google", options: { redirectTo: window.location.origin },
    });
    if (err) setError(err.message);
  }

  async function send(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    const { error: err } = await supabase!.auth.signInWithOtp({
      email, options: { emailRedirectTo: window.location.origin },
    });
    if (err) setError(err.message);
    else setSent(true);
  }

  return (
    <main className="gate">
      <p className="wordmark">MealCart</p>
      <h1>A week of meals that hits your numbers.</h1>
      <p>Sign in to plan your week around your Kroger store.</p>
      <button type="button" className="btn btn-primary" onClick={google}>Continue with Google</button>
      <p className="muted">or get a sign-in link by email</p>
      {sent ? (
        <p className="notice" role="status">Check {email} for a sign-in link. You can close this tab.</p>
      ) : (
        <form onSubmit={send} className="gate-form">
          <label className="field">
            <span>Email</span>
            <input type="email" required autoComplete="email" value={email} onChange={(e) => setEmail(e.target.value)} />
          </label>
          <button className="btn btn-quiet" type="submit">Email me a sign-in link</button>
          {error && <p className="form-error" role="alert">{error}</p>}
        </form>
      )}
    </main>
  );
}
