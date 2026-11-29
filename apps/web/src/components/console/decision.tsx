"use client";

// The decision on a run awaiting approval: only the choices the API offers. Edit opens the
// draft's fields as a form; accept asks to confirm, as it can't be undone. The reason is
// optional and recorded with the decision (for a drop, or a choice against the
// recommendation).

import { useActionState, useState } from "react";

import { type DecisionResult, decide } from "@/app/console/actions";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { CHOICES, label } from "@/lib/console/labels";

type Field = { text: string; sources: string[] };

export function Decision({
  merchant,
  disputeId,
  choices,
  draft,
}: {
  merchant: string;
  disputeId: string;
  choices: string[];
  draft: Record<string, Field> | null;
}) {
  const [result, act, pending] = useActionState<DecisionResult, FormData>(
    decide.bind(null, merchant, disputeId),
    {},
  );
  const [chosen, setMode] = useState<"choose" | "edit" | "accept">("choose");
  // Once decided, the page refreshes with no choices left: back to the outcome only.
  const mode = choices.length ? chosen : "choose";

  return (
    <form action={act} className="space-y-3" data-slot="decision">
      {mode === "edit" && draft && (
        <fieldset className="space-y-4" data-slot="edit-form">
          <legend className="mb-2 font-medium">Edit the draft</legend>
          {Object.entries(draft).map(([name, field]) => (
            <div key={name} className="space-y-1">
              <label className="block text-sm font-medium" htmlFor={`field-${name}`}>
                {label(name)}
              </label>
              <Textarea id={`field-${name}`} name={`field:${name}`} defaultValue={field.text} />
              <label className="block text-xs text-muted-foreground" htmlFor={`sources-${name}`}>
                Sources for {label(name).toLowerCase()} (one per line)
              </label>
              <Textarea
                id={`sources-${name}`}
                name={`sources:${name}`}
                defaultValue={field.sources.join("\n")}
                className="font-mono text-xs"
              />
            </div>
          ))}
        </fieldset>
      )}
      {choices.length > 0 && (
      <div className="space-y-1">
        <label className="block text-sm font-medium" htmlFor="reason">
          Reason (optional; recorded with the decision)
        </label>
        <Textarea id="reason" name="reason" maxLength={2000} />
      </div>
      )}
      {mode === "accept" && (
        <p role="alert" className="text-sm">
          Accepting gives the dispute up to the cardholder; the processor won&apos;t take it back.
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        {mode === "choose" &&
          choices.map((choice) =>
            choice === "edit" || choice === "accept" ? (
              <Button key={choice} type="button" variant="outline" onClick={() => setMode(choice)}>
                {CHOICES[choice]}
              </Button>
            ) : (
              <Button
                key={choice}
                name="action"
                value={choice}
                variant={choice === "approve" ? "default" : "outline"}
                disabled={pending}
              >
                {CHOICES[choice] ?? label(choice)}
              </Button>
            ),
          )}
        {mode === "edit" && (
          <Button name="action" value="edit" disabled={pending}>
            Save the edit and submit
          </Button>
        )}
        {mode === "accept" && (
          <Button name="action" value="accept" disabled={pending}>
            Yes, accept the dispute
          </Button>
        )}
        {mode !== "choose" && (
          <Button type="button" variant="ghost" onClick={() => setMode("choose")}>
            Cancel
          </Button>
        )}
      </div>
      {result.error && (
        <p role="alert" data-slot="refused" className="text-sm text-destructive">
          {result.error}
        </p>
      )}
      {result.decided && (
        <div role="status" data-slot="decided" className="text-sm">
          <p>Decided: the run is now {label(result.decided.status).toLowerCase()}.</p>
          {result.decided.warnings.length > 0 && (
            <ul className="mt-1 list-disc pl-5" data-slot="warnings">
              {result.decided.warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </form>
  );
}
