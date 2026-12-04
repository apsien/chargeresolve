// Stand-in for the mocked tests, called by the Next.js server (so not interceptable in the
// browser):
// - /oidc/*: an identity provider for the console's sign-in, whose sign-in page asks only
//   for a user name; like Keycloak, a sign-in session (a cookie on /oidc) signs in again
//   without the form, until /oidc/logout. `robin`'s tokens last 31 seconds (so the console
//   renews them at once), and POST /oidc/end-session?user=<name> refuses to renew theirs,
//   as Keycloak does once that user's session has ended elsewhere.
// - the console's API (apps/api) for the users below: /me, a merchant's disputes, one
//   dispute, decisions, and the dashboard.
// - sample disputes: opened in turn (dp_0101, dp_0102, ...), refused after the third, as the
//   processor refuses once its limit still awaits a response; /test/samples/reset starts over.
// - /test/decisions?dispute=<id>: the decisions posted on a dispute, for the tests to check.
// - /umami/script.js: a stand-in for Umami's script (site analytics), which the web app serves
//   at /stats/script.js; it records in window.counted what Umami's would send.
// Each decision test decides on a dispute of its own, since the tests run at the same time.
import { createHash } from "node:crypto";
import { createServer } from "node:http";

const PORT = 3159;
const BASE = `http://localhost:${PORT}`;
const ISSUER = `${BASE}/oidc`;
const CLIENT = `Basic ${Buffer.from("chargeresolve-console:chargeresolve-console-local-secret").toString("base64")}`;
const OUTDOOR = { id: "larkfield-outdoor", name: "Larkfield Outdoor", samples: true };
const STRIPE = { id: "larkfield-outdoor-stripe", name: "Larkfield Outdoor (Stripe)" };
const USERS = {
  sam: { username: "sam", name: "Sam Rivera", role: "analyst", merchants: [OUTDOOR, STRIPE] },
  alex: { username: "alex", name: "Alex Morgan", role: "supervisor", merchants: [OUTDOOR, STRIPE] },
  kim: { username: "kim", name: "Kim Lee", role: "analyst", merchants: [STRIPE] },
  nobody: { username: "nobody", name: "No Role", role: null, merchants: [OUTDOOR] },
  robin: { username: "robin", name: "Robin Hale", role: "analyst", merchants: [OUTDOOR] },
};
const codes = new Map(); // code -> { user, challenge, redirectUri }
const SSO = "mock_oidc_session"; // the sign-in session's cookie, on /oidc
const ended = new Set(); // users whose tokens aren't renewed: their session ended elsewhere
const HOUR = 3600 * 1000;

// The disputes. `hours` is the time left; a closed one has none.
const DRAFT = {
  product_description: { text: "A two-person tent, model Ridgeline 2.", sources: ["order:ord_1001"] },
  shipping_date: { text: "Shipped on 3 November.", sources: ["tracking:ord_1001:1"] },
};
const RECORDS = {
  "order:ord_1001": { id: "ord_1001", items: [{ name: "Ridgeline 2 tent" }], ships_to: "Leeds" },
  "tracking:ord_1001:1": { status: "shipped", at: "2026-11-03T10:00:00Z" },
};
function dispute(id, { hours, recommendation = "fight", status = "awaiting_approval", closed = null }) {
  return { id, hours, recommendation, status, closed };
}
const DISPUTES = {
  [OUTDOOR.id]: [
    dispute("dp_0001", { hours: 120 }), // approve
    dispute("dp_0002", { hours: 130 }), // edit
    dispute("dp_0003", { hours: 140, recommendation: "accept" }), // accept
    dispute("dp_0004", { hours: 150, recommendation: "accept" }), // fight
    dispute("dp_0005", { hours: 160 }), // drop
    dispute("dp_0006", { hours: 170 }), // refused: decided elsewhere
    dispute("dp_0007", { hours: 180 }), // the review page
  ],
  [STRIPE.id]: [
    dispute("du_0002", { hours: 72 }),
    dispute("du_0001", { hours: 10 }),
    dispute("du_0003", { hours: null, status: "submitted", closed: "won" }),
  ],
};
const DECISIONS = new Map(); // dispute id -> [{ body, by }]

function detailOf(d) {
  const decided = DECISIONS.get(d.id)?.at(-1);
  const status = decided ? (decided.body.action === "accept" ? "accepted" : decided.body.action === "drop" ? "dropped" : "submitted") : d.status;
  const draft = d.recommendation === "fight" ? DRAFT : null;
  const awaiting = status === "awaiting_approval";
  return {
    dispute: {
      dispute_id: d.id,
      reason_code: d.recommendation === "fight" ? "product_not_received" : "fraudulent",
      reason: "The cardholder says the order never arrived.",
      amount: "84.00 USD",
      status: d.closed ? d.closed : "needs_response",
      evidence_due_by: new Date(Date.now() + (d.hours ?? -24) * HOUR).toISOString(),
      days_left: d.hours === null ? null : Math.floor(d.hours / 24),
    },
    review: {
      thread_id: `${d.id}:run-1`,
      status,
      outcome: d.closed,
      assessment: {
        recommendation: d.recommendation,
        by: "assessor",
        reason: d.recommendation === "fight" ? "The tracking shows delivery to the cardholder's city." : "The card was used without the cardholder.",
        sources: ["order:ord_1001"],
        flagged: [],
        rules: { requirements: [{ name: "delivered_in_city", met: true, sources: ["tracking:ord_1001:1"] }], against: [] },
      },
      draft,
      review: draft ? { ok: false, fixes: ["Name the carrier in shipping_date."], by: "model" } : null,
      evidence: [{ agent: "shipping", source: "tracking:ord_1001:1", finding: "Shipped on 3 November.", tool: "get_tracking" }],
      dropped: [{ agent: "order", source: "order:ord_9999", finding: "A second order.", tool: "get_order" }],
      failed_agents: [],
      records: RECORDS,
      incomplete: false,
      submission: null,
    },
    runs: [
      {
        thread_id: `${d.id}:run-1`,
        round: 1,
        run: 1,
        status,
        outcome: d.closed,
        started_at: "2026-11-20T09:00:00Z",
        decisions: (DECISIONS.get(d.id) ?? []).map((x) => ({
          decision: x.body.action,
          decided_by: x.by,
          decided_at: x.at,
          reason: x.body.reason,
          waited_s: 300,
          recommendation: d.recommendation,
          edited_fields: null,
          warnings: null,
          answer: null,
        })),
      },
    ],
    choices: !awaiting ? [] : draft ? ["approve", "edit", "accept", "drop"] : ["accept", "fight", "drop"],
  };
}

function queueItem(d) {
  const detail = detailOf(d);
  const last = DECISIONS.get(d.id)?.at(-1);
  return {
    dispute_id: d.id,
    reason_code: detail.dispute.reason_code,
    amount: detail.dispute.amount,
    status: detail.dispute.status,
    deadline: detail.dispute.evidence_due_by,
    seconds_left: d.hours === null ? null : d.hours * 3600,
    latest_run: {
      thread_id: detail.review.thread_id,
      round: 1,
      status: detail.review.status,
      outcome: d.closed,
      recommendation: d.recommendation,
      decided_by: last?.by ?? null,
    },
    awaiting_decision: detail.review.status === "awaiting_approval",
  };
}

const DASHBOARD = (days) => ({
  days,
  disputes_by_status: { awaiting_approval: 3, submitted: 5, accepted: 2 },
  decisions_by_action: { approve: 4, accept: 2, drop: 1 },
  decisions_by_decider: { analyst: 5, policy: 2 },
  outcomes: { won: 3, lost: 1 },
  recovered: (252 * (days / 30)).toFixed(2),
  cost_per_dispute: "0.1050",
  disputes_costed: 10,
  decision_wait_s: { decisions: 5, median: 1800, mean: 2400 },
});

function json(response, status, body) {
  response.writeHead(status, { "Content-Type": "application/json" }).end(JSON.stringify(body));
}

async function read(request) {
  let body = "";
  for await (const chunk of request) body += chunk;
  return body;
}

async function oidc(request, response, url) {
  const path = url.pathname.slice("/oidc".length);
  if (path === "/.well-known/openid-configuration") {
    return json(response, 200, {
      issuer: ISSUER,
      authorization_endpoint: `${ISSUER}/auth`,
      token_endpoint: `${ISSUER}/token`,
      end_session_endpoint: `${ISSUER}/logout`,
    });
  }
  if (path === "/auth") {
    const q = url.searchParams;
    const session = (request.headers.cookie ?? "").match(new RegExp(`${SSO}=(\\w+)`))?.[1];
    if (session) {
      // Signed in already: straight back, as Keycloak does.
      return redirectWithCode(response, session, q.get("code_challenge"), q.get("redirect_uri"), q.get("state"));
    }
    response.writeHead(200, { "Content-Type": "text/html" }).end(
      `<form method="post" action="/oidc/login">
         <label>User name <input id="username" name="username"></label>
         <input type="hidden" name="state" value="${q.get("state")}">
         <input type="hidden" name="challenge" value="${q.get("code_challenge")}">
         <input type="hidden" name="redirect_uri" value="${q.get("redirect_uri")}">
         <button id="kc-login">Sign in</button>
       </form>`,
    );
    return;
  }
  if (path === "/login") {
    const f = new URLSearchParams(await read(request));
    ended.delete(f.get("username"));
    response.setHeader("Set-Cookie", `${SSO}=${f.get("username")}; Path=/oidc; HttpOnly`);
    return redirectWithCode(response, f.get("username"), f.get("challenge"), f.get("redirect_uri"), f.get("state"));
  }
  if (path === "/end-session" && request.method === "POST") {
    ended.add(url.searchParams.get("user"));
    return json(response, 200, { ended: url.searchParams.get("user") });
  }
  if (path === "/token") {
    const f = new URLSearchParams(await read(request));
    if (request.headers.authorization !== CLIENT) return json(response, 401, { error: "invalid_client" });
    let user;
    if (f.get("grant_type") === "authorization_code") {
      const login = codes.get(f.get("code"));
      codes.delete(f.get("code"));
      const challenge = createHash("sha256").update(f.get("code_verifier") ?? "").digest("base64url");
      if (!login || login.challenge !== challenge || login.redirectUri !== f.get("redirect_uri")) {
        return json(response, 400, { error: "invalid_grant" });
      }
      user = login.user;
    } else {
      user = (f.get("refresh_token") ?? "").replace(/^refresh-/, "");
      if (ended.has(user)) return json(response, 400, { error: "invalid_grant", error_description: "Session not active" });
    }
    return json(response, 200, {
      access_token: `token-${user}`,
      refresh_token: `refresh-${user}`,
      id_token: `id-${user}`,
      expires_in: user === "robin" ? 31 : 300,
    });
  }
  if (path === "/logout") {
    response.setHeader("Set-Cookie", `${SSO}=; Path=/oidc; Max-Age=0`);
    response.writeHead(302, { Location: url.searchParams.get("post_logout_redirect_uri") }).end();
    return;
  }
  response.writeHead(404).end();
}

function redirectWithCode(response, user, challenge, redirectUri, state) {
  const code = crypto.randomUUID();
  codes.set(code, { user, challenge, redirectUri });
  const back = new URL(redirectUri);
  back.search = new URLSearchParams({ code, state }).toString();
  response.writeHead(302, { Location: back.href }).end();
}

async function api(request, response, url) {
  const user = USERS[(request.headers.authorization ?? "").replace(/^Bearer token-/, "")];
  if (!user) return json(response, 401, { detail: "Sign in to use the console" });
  if (!user.role) return json(response, 403, { detail: "This needs the analyst role" });
  if (url.pathname === "/me") return json(response, 200, user);
  const [, kind, merchant, view, id, action] = url.pathname.split("/");
  if (kind !== "merchants" || !DISPUTES[merchant]) return json(response, 404, { detail: "Not Found" });
  if (!user.merchants.some((m) => m.id === merchant)) {
    return json(response, 403, { detail: "You don't work on this merchant's disputes" });
  }
  if (view === "sample-disputes" && request.method === "POST") {
    const { kind } = JSON.parse(await read(request));
    if (!["fight", "accept", "instructions"].includes(kind)) return json(response, 422, { detail: "kind" });
    if (SAMPLES.length >= 3) {
      return json(response, 409, {
        detail: { code: "too_many", message: "8 disputes opened today still need a response: decide one first" },
      });
    }
    SAMPLES.push(kind);
    return json(response, 201, { dispute_id: `dp_${String(100 + SAMPLES.length).padStart(4, "0")}`, kind });
  }
  if (view === "dashboard") {
    if (user.role !== "supervisor") return json(response, 403, { detail: "This needs the supervisor role" });
    return json(response, 200, DASHBOARD(Number(url.searchParams.get("days"))));
  }
  if (view !== "disputes") return json(response, 404, { detail: "Not Found" });
  if (!id) {
    // As the API orders them: soonest deadline first, closed ones last.
    const items = DISPUTES[merchant].map(queueItem);
    items.sort((a, b) => (a.seconds_left ?? Infinity) - (b.seconds_left ?? Infinity));
    return json(response, 200, { disputes: items });
  }
  const d = DISPUTES[merchant].find((x) => x.id === id);
  if (!d) return json(response, 404, { detail: { code: "not_found", message: `No dispute ${id}` } });
  if (action === "decisions" && request.method === "POST") {
    const body = JSON.parse(await read(request));
    const detail = detailOf(d);
    if (id === "dp_0006" || !detail.choices.includes(body.action)) {
      return json(response, 409, {
        detail: { code: "not_awaiting", message: `${id}:run-1 isn't awaiting approval: it's submitted` },
      });
    }
    DECISIONS.set(id, [...(DECISIONS.get(id) ?? []), { body, by: user.username, at: new Date().toISOString() }]);
    const after = detailOf(d);
    const warnings =
      body.action === "edit" && body.fields?.shipping_date?.sources?.includes("tracking:ord_1001:9")
        ? ["shipping_date cites tracking:ord_1001:9, which no tool returned"]
        : [];
    return json(response, 200, {
      thread_id: after.review.thread_id,
      status: after.review.status,
      outcome: null,
      warnings,
      choices: after.choices,
    });
  }
  return json(response, 200, detailOf(d));
}

const SAMPLES = [];

// Like Umami's script: a page view on load, passed through the page's data-before-send filter
// first.
const UMAMI_SCRIPT = `(function () {
  var filter = window[document.currentScript.getAttribute("data-before-send")];
  window.counted = [];
  var kept = filter("event", { url: location.href });
  if (kept) window.counted.push(new URL(kept.url).pathname);
})();`;

createServer(async (request, response) => {
  const url = new URL(request.url, BASE);
  if (url.pathname === "/healthz") return json(response, 200, { ok: true });
  if (url.pathname.startsWith("/oidc")) return oidc(request, response, url);
  if (url.pathname === "/umami/script.js") {
    response.writeHead(200, { "Content-Type": "application/javascript" }).end(UMAMI_SCRIPT);
    return;
  }
  if (url.pathname === "/test/samples/reset") {
    SAMPLES.length = 0;
    return json(response, 200, { ok: true });
  }
  if (url.pathname === "/test/decisions") {
    return json(response, 200, DECISIONS.get(url.searchParams.get("dispute")) ?? []);
  }
  return api(request, response, url);
}).listen(PORT);
