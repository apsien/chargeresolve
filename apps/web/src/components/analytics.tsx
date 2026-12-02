// Site analytics: on the home page and the tour (/try), when CHARGERESOLVE_ANALYTICS_WEBSITE_ID
// is set (on AWS, and locally with Umami up); never on the console or sign-in.
// public/analytics.js loads Umami's script; a line says the visits are counted.

import Script from "next/script";
import { connection } from "next/server";

export async function Analytics() {
  // Read per request: the image is the same in every environment.
  await connection();
  const websiteId = process.env.CHARGERESOLVE_ANALYTICS_WEBSITE_ID;
  if (!websiteId) {
    return null;
  }
  return (
    <>
      <p className="mt-12 text-xs text-muted-foreground">
        Visits to these pages are counted, without cookies or anything that identifies you.
      </p>
      <Script src="/analytics.js" data-website-id={websiteId} strategy="afterInteractive" />
    </>
  );
}
