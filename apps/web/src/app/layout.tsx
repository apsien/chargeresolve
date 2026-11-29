import type { Metadata } from "next";

import "./globals.css";

export const metadata: Metadata = {
  title: "ChargeResolve",
  description: "The analysts' console for chargeback disputes",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="antialiased">{children}</body>
    </html>
  );
}
