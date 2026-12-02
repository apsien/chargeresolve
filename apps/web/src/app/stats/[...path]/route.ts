// Umami's script and its reports (site analytics), through this app's own address: the pages
// name no other host, and blockers of third-party trackers leave them alone. Only these two;
// the rest of Umami (its dashboard and API) is at its own address.

import type { NextRequest } from "next/server";

const UMAMI_URL = process.env.CHARGERESOLVE_ANALYTICS_URL ?? "http://localhost:3103";

const ROUTES: Record<string, string> = { "script.js": "GET", "api/send": "POST" };

// What Umami counts with: the browser, its language, the visitor's address (for a visitor
// hash that changes daily; Umami doesn't store it), and the country CloudFront found for it.
const FORWARDED = [
  "user-agent",
  "accept-language",
  "content-type",
  "x-forwarded-for",
  "cloudfront-viewer-country",
];

type Context = { params: Promise<{ path: string[] }> };

export async function GET(request: NextRequest, context: Context) {
  return forward(request, context);
}

export async function POST(request: NextRequest, context: Context) {
  return forward(request, context);
}

async function forward(request: NextRequest, context: Context) {
  const route = (await context.params).path.join("/");
  if (!process.env.CHARGERESOLVE_ANALYTICS_WEBSITE_ID || ROUTES[route] !== request.method) {
    return new Response("Not found", { status: 404 });
  }
  const headers = new Headers();
  request.headers.forEach((value, name) => {
    if (FORWARDED.includes(name) || name.startsWith("x-umami-")) {
      headers.set(name, value);
    }
  });
  let response: Response;
  try {
    response = await fetch(`${UMAMI_URL}/${route}`, {
      method: request.method,
      headers,
      body: request.method === "POST" ? await request.text() : undefined,
      cache: "no-store",
    });
  } catch {
    return new Response("Analytics unavailable", { status: 502 });
  }
  const returned = new Headers();
  for (const name of ["content-type", "cache-control"]) {
    const value = response.headers.get(name);
    if (value) {
      returned.set(name, value);
    }
  }
  return new Response(response.body, { status: response.status, headers: returned });
}
