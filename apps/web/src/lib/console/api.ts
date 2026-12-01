// The console's API (apps/api: chargeresolve_api/routes.py), called by the Next.js server
// with the signed-in user's access token.

import "server-only";

import { cookies } from "next/headers";
import { notFound, redirect } from "next/navigation";

import { SESSION_COOKIE, type Session, unseal } from "./session";

export type Role = "analyst" | "supervisor";
export type Merchant = { id: string; name: string; samples?: boolean }; // samples: opens sample disputes
export type Me = { username: string; name: string; role: Role; merchants: Merchant[] };

type Json = Record<string, unknown>;

// GET /merchants/{m}/disputes
export type QueueItem = {
  dispute_id: string;
  reason_code: string;
  amount: string; // "84.00 USD"
  status: string; // the processor's: needs_response, under_review, won, lost, ...
  deadline: string;
  seconds_left: number | null; // none once the dispute isn't open
  latest_run: {
    thread_id: string;
    round: number;
    status: string;
    outcome: string | null;
    recommendation: string | null;
    decided_by: string | null;
  } | null;
  awaiting_decision: boolean;
};

// GET /merchants/{m}/disputes/{id}
export type Dispute = Json & {
  dispute_id: string;
  reason_code: string;
  reason: string;
  amount: string;
  status: string;
  evidence_due_by: string;
  days_left: number | null;
  round?: number;
};
export type DraftField = { text: string; sources: string[] };
export type Requirement = { name: string; met: boolean; sources: string[] };
export type Assessment = {
  recommendation?: "fight" | "accept" | null;
  by?: "rules" | "assessor" | "incomplete";
  reason?: string;
  sources?: string[];
  flagged?: string[];
  rules?: { requirements?: Requirement[]; against?: { fact: string; sources: string[] }[] };
};
export type EvidenceItem = { agent: string; source: string; finding: string; tool: string };
export type DecisionMade = {
  decision: string;
  decided_by: string;
  decided_at: string;
  reason: string | null;
  waited_s: number | null;
  recommendation: string | null;
  edited_fields: string[] | null;
  warnings: string[] | null;
  answer: Json | null;
};
export type Run = {
  thread_id: string;
  round: number;
  run: number;
  status: string;
  outcome: string | null;
  started_at: string;
  decisions: DecisionMade[];
};
export type Review = {
  thread_id: string;
  status: string;
  outcome: string | null;
  assessment: Assessment | null;
  draft: Record<string, DraftField> | null;
  review: { ok: boolean; fixes: string[]; by?: string } | null;
  evidence: EvidenceItem[];
  dropped: EvidenceItem[];
  failed_agents: string[];
  records: Record<string, unknown>;
  incomplete: boolean;
  submission: Json | null;
};
export type DisputeDetail = {
  dispute: Dispute;
  review: Review | null;
  runs: Run[];
  choices: string[];
};

// GET /merchants/{m}/dashboard
export type Dashboard = {
  days: number;
  disputes_by_status: Record<string, number>;
  decisions_by_action: Record<string, number>;
  decisions_by_decider: Record<string, number>;
  outcomes: Record<string, number>;
  recovered: string;
  cost_per_dispute: string;
  disputes_costed: number;
  decision_wait_s: { decisions: number; median: number | null; mean: number | null };
};

// POST /merchants/{m}/disputes/{id}/decisions
export type Decided = {
  thread_id: string;
  status: string;
  outcome: string | null;
  warnings: string[];
  choices: string[];
};

export function apiUrl(): string {
  return process.env.CHARGERESOLVE_API_URL ?? "http://localhost:8107";
}

async function token(): Promise<string> {
  const session = unseal<Session>((await cookies()).get(SESSION_COOKIE)?.value);
  if (!session) {
    redirect("/auth/login");
  }
  return session.accessToken;
}

/** The endpoint's answer, or "forbidden" (403). Signs in again on 401; 404 is not found. */
export async function consoleApi<T>(path: string): Promise<T | "forbidden"> {
  const response = await fetch(`${apiUrl()}${path}`, {
    headers: { Authorization: `Bearer ${await token()}` },
    cache: "no-store",
  });
  if (response.status === 401) {
    redirect("/auth/login");
  }
  if (response.status === 403) {
    return "forbidden";
  }
  if (response.status === 404) {
    notFound();
  }
  if (!response.ok) {
    throw new Error(`The API answered ${response.status} for ${path}`);
  }
  return (await response.json()) as T;
}

/** The signed-in user and one of their merchants; not found if they don't work on it. */
export async function signedInFor(merchantId: string): Promise<{ me: Me; merchant: Merchant }> {
  const me = await consoleApi<Me>("/me");
  const merchant = me === "forbidden" ? undefined : me.merchants.find((m) => m.id === merchantId);
  if (me === "forbidden" || !merchant) {
    notFound();
  }
  return { me, merchant };
}

/** Posts to an endpoint: its answer, or the API's reason if it refused. Signs in again on 401. */
export async function consoleAction<T>(
  path: string,
  body: object,
): Promise<{ ok: T } | { error: string }> {
  const response = await fetch(`${apiUrl()}${path}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${await token()}`, "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  if (response.status === 401) {
    redirect("/auth/login");
  }
  if (response.ok) {
    return { ok: (await response.json()) as T };
  }
  const detail = (await response.json().catch(() => null))?.detail;
  if (typeof detail?.message === "string") {
    return { error: detail.message }; // a refusal (409): {code, message}
  }
  if (response.status === 502) {
    return { error: "A system the console depends on didn't answer. Try again in a moment." };
  }
  if (typeof detail === "string") {
    return { error: detail };
  }
  // A request the API's validation refused (422): its first problem.
  const first = Array.isArray(detail) ? detail[0] : null;
  return { error: first ? `${first.loc?.at(-1) ?? "input"}: ${first.msg}` : "That didn't work." };
}
