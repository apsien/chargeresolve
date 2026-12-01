"use client";

// "Open a sample dispute", for a demo's visitors (the tour, /try): one of three kinds, opened
// at the merchant's simulated processor. Intake finds it within two minutes, and its round
// takes about three more; the queue refreshes itself.

import { useActionState } from "react";

import { type SampleResult, openSample } from "@/app/console/actions";
import { Button } from "@/components/ui/button";

const KINDS = [
  { value: "fight", label: "A dispute to fight" },
  { value: "accept", label: "A dispute to accept" },
  { value: "instructions", label: "A customer's message tries to instruct the agents" },
];

export function SampleDispute({ merchant }: { merchant: string }) {
  const [result, act, pending] = useActionState<SampleResult, FormData>(
    openSample.bind(null, merchant),
    {},
  );
  return (
    <form action={act} className="mb-6 rounded-lg border bg-white p-4 text-sm" aria-label="Open a sample dispute">
      <h2 className="mb-2 font-semibold">Open a sample dispute</h2>
      <div className="mb-3 flex flex-wrap gap-x-4 gap-y-1">
        {KINDS.map((k, i) => (
          <label key={k.value} className="flex items-center gap-1">
            <input type="radio" name="kind" value={k.value} defaultChecked={i === 0} />
            {k.label}
          </label>
        ))}
      </div>
      <Button type="submit" disabled={pending}>
        {pending ? "Opening…" : "Open"}
      </Button>
      {result.opened && (
        <p role="status" className="mt-2">
          Opened {result.opened}. Intake finds it within two minutes, and its round takes about
          three more; it then appears under Awaiting a decision.
        </p>
      )}
      {result.error && (
        <p role="alert" className="mt-2 text-destructive">
          {result.error}
        </p>
      )}
    </form>
  );
}
