import type { Metadata } from "next";
import localFont from "next/font/local";
import "./globals.css";

// Franklin Gothic is the nutrition-label typeface; Libre Franklin is its open revival. Both fonts are bundled
// (SIL Open Font License, Latin subset) instead of fetched from Google at build time: next/font/google's
// build-time download fails intermittently under Turbopack (vercel/next.js#99114), which would break deploys.
const franklin = localFont({
  src: "./fonts/LibreFranklin-latin.woff2", variable: "--font-franklin", weight: "100 900", display: "swap",
});
const plexMono = localFont({
  src: [
    { path: "./fonts/IBMPlexMono-400-latin.woff2", weight: "400", style: "normal" },
    { path: "./fonts/IBMPlexMono-500-latin.woff2", weight: "500", style: "normal" },
  ],
  variable: "--font-mono", display: "swap",
});

export const metadata: Metadata = {
  title: "MealCart",
  description: "Plan a macro-accurate week of meals around your Kroger store and fill your Kroger cart.",
};

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${franklin.variable} ${plexMono.variable}`}>
      <body>{children}</body>
    </html>
  );
}
