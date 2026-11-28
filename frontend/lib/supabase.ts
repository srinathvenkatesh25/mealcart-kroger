import { createClient, type SupabaseClient } from "@supabase/supabase-js";

// Hosted: Supabase Auth signs people in. These two values are public by design (row-level security keeps
// MealCart's tables closed to them); Next inlines them at build time, so they must be set when building.
// Unset: local mode, one built-in user, no sign-in.
const url = process.env.NEXT_PUBLIC_SUPABASE_URL;
const anonKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

export const supabase: SupabaseClient | null = url && anonKey ? createClient(url, anonKey) : null;

/** The signed-in user's access token for MealCart's API ("" in local mode or when signed out). */
export async function accessToken(): Promise<string> {
  if (!supabase) return "";
  const { data } = await supabase.auth.getSession();
  return data.session?.access_token ?? "";
}
