"use server";

// What the review page's buttons do (API: POST /merchants/{m}/disputes/{id}/decisions): a
// decision on the run awaiting approval, as `chargeresolve decide` makes it, recorded under
// the signed-in user. Returns the new status and an edit's warnings, or the API's reason if
// it refused, and refreshes the page.

import { refresh } from "next/cache";

import { type Decided, consoleAction } from "@/lib/console/api";

export type DecisionResult = { error?: string; decided?: Decided };

const FIELD = "field:"; // an edit's text for a field: field:<name>
const SOURCES = "sources:"; // and the sources it cites, one per line or comma-separated

export async function decide(
  merchant: string,
  disputeId: string,
  _previous: DecisionResult,
  form: FormData,
): Promise<DecisionResult> {
  const action = String(form.get("action") ?? "");
  const reason = String(form.get("reason") ?? "").trim() || null;
  let fields: Record<string, { text: string; sources: string[] }> | null = null;
  if (action === "edit") {
    fields = {};
    for (const [key, value] of form.entries()) {
      if (key.startsWith(FIELD)) {
        const name = key.slice(FIELD.length);
        const sources = String(form.get(`${SOURCES}${name}`) ?? "")
          .split(/[\n,]/)
          .map((s) => s.trim())
          .filter(Boolean);
        fields[name] = { text: String(value).trim(), sources };
      }
    }
  }
  const result = await consoleAction<Decided>(
    `/merchants/${encodeURIComponent(merchant)}/disputes/${encodeURIComponent(disputeId)}/decisions`,
    { action, reason, fields },
  );
  refresh();
  return "ok" in result ? { decided: result.ok } : result;
}

// The queue's "Open a sample dispute" (API: POST /merchants/{m}/sample-disputes): a new
// dispute at the merchant's simulated processor, which intake finds within two minutes.
export type SampleResult = { error?: string; opened?: string };

export async function openSample(
  merchant: string,
  _previous: SampleResult,
  form: FormData,
): Promise<SampleResult> {
  const kind = String(form.get("kind") ?? "");
  const result = await consoleAction<{ dispute_id: string }>(
    `/merchants/${encodeURIComponent(merchant)}/sample-disputes`,
    { kind },
  );
  refresh();
  return "ok" in result ? { opened: result.ok.dispute_id } : result;
}
