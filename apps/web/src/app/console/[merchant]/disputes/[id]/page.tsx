import Link from "next/link";
import { notFound } from "next/navigation";

import { Decision } from "@/components/console/decision";
import { type DisputeDetail, type Review, consoleApi, signedInFor } from "@/lib/console/api";
import { DAY_S, DECIDED, duration, formatTime, label, secondsUntil, timeLeft } from "@/lib/console/labels";
import { cn } from "@/lib/utils";

// One dispute for review (DESIGN.md section 6.5): the deadline, the recommendation and the
// rules' findings, the draft field by field beside the sources each cites, the reviewer's
// verdict, the evidence, the runs and their decisions, and the decision on offer.
export default async function DisputePage({
  params,
}: {
  params: Promise<{ merchant: string; id: string }>;
}) {
  const { merchant: merchantId, id } = await params;
  const { merchant } = await signedInFor(merchantId);
  const result = await consoleApi<DisputeDetail>(
    `/merchants/${encodeURIComponent(merchant.id)}/disputes/${encodeURIComponent(id)}`,
  );
  if (result === "forbidden") {
    notFound();
  }
  const { dispute, review, choices } = result;
  const open = dispute.status === "needs_response";
  const secondsLeft = secondsUntil(dispute.evidence_due_by);

  return (
    <>
      <p className="mb-2 text-sm">
        <Link className="underline" href={`/console/${merchant.id}`}>
          {merchant.name}
        </Link>
      </p>
      <h1 className="mb-1 text-2xl font-semibold">
        {dispute.dispute_id}: {dispute.reason_code}, {dispute.amount}
      </h1>
      <p className="mb-6 text-sm text-muted-foreground">{dispute.reason}</p>

      <dl className="mb-6 grid gap-3 sm:grid-cols-3">
        <Stat label="Deadline" slot="deadline" value={formatTime(dispute.evidence_due_by)} />
        <Stat
          label="Time left"
          slot="time-left"
          value={open ? timeLeft(secondsLeft) : label(dispute.status)}
          urgent={open && secondsLeft < DAY_S}
        />
        <Stat
          label="Run"
          slot="status"
          value={review ? label(review.status) : "No run yet"}
          note={review ? review.thread_id : undefined}
        />
      </dl>

      {review === null ? (
        <p className="text-muted-foreground">No run has started on this dispute yet.</p>
      ) : (
        <div className="grid gap-6 lg:grid-cols-3">
          <div className="space-y-6 lg:col-span-2">
            <Recommendation review={review} />
            <Draft review={review} />
            <Evidence review={review} />
          </div>
          <div className="space-y-6">
            <Section title="Decision" slot="decide">
              {choices.length === 0 && (
                <p className="mb-2 text-sm text-muted-foreground">
                  Nothing to decide: the run is {label(review.status).toLowerCase()}.
                </p>
              )}
              <Decision
                merchant={merchant.id}
                disputeId={dispute.dispute_id}
                choices={choices}
                draft={review.draft}
              />
            </Section>
            <Runs runs={result.runs} />
            {review.submission && (
              <Section title="Submission" slot="submission">
                <Json value={review.submission} />
              </Section>
            )}
          </div>
        </div>
      )}
    </>
  );
}

function Recommendation({ review }: { review: Review }) {
  const a = review.assessment ?? {};
  const requirements = a.rules?.requirements ?? [];
  const against = a.rules?.against ?? [];
  return (
    <Section title="Recommendation" slot="recommendation">
      {review.incomplete && (
        <p role="note" className="mb-2 text-sm text-destructive">
          The evidence is incomplete: {a.reason}
        </p>
      )}
      {review.failed_agents.length > 0 && (
        <p role="note" className="mb-2 text-sm text-destructive">
          These agents failed: {review.failed_agents.join(", ")}.
        </p>
      )}
      <p className="text-lg font-medium" data-slot="recommends">
        {a.recommendation ? label(a.recommendation) : "None"}
        {a.by && <span className="ml-2 text-sm font-normal text-muted-foreground">by the {a.by}</span>}
      </p>
      {a.reason && !review.incomplete && <p className="mt-1 text-sm">{a.reason}</p>}
      {(a.sources?.length ?? 0) > 0 && <Sources sources={a.sources!} records={review.records} />}
      {(a.flagged?.length ?? 0) > 0 && (
        <p className="mt-2 text-sm text-destructive">
          Cited but returned by no tool: {a.flagged!.join(", ")}
        </p>
      )}
      {requirements.length > 0 && (
        <>
          <h3 className="mt-4 mb-1 text-sm font-semibold">The rules&apos; findings</h3>
          <ul className="space-y-1 text-sm" data-slot="requirements">
            {requirements.map((r) => (
              <li key={r.name}>
                <span className={r.met ? "text-foreground" : "text-muted-foreground"}>
                  {r.met ? "Met" : "Not met"}: {label(r.name)}
                </span>
                {r.sources.length > 0 && <Sources sources={r.sources} records={review.records} />}
              </li>
            ))}
          </ul>
        </>
      )}
      {against.length > 0 && (
        <>
          <h3 className="mt-4 mb-1 text-sm font-semibold">Against the merchant</h3>
          <ul className="space-y-1 text-sm">
            {against.map((f) => (
              <li key={f.fact}>
                {label(f.fact)}
                <Sources sources={f.sources} records={review.records} />
              </li>
            ))}
          </ul>
        </>
      )}
    </Section>
  );
}

function Draft({ review }: { review: Review }) {
  const verdict = review.review;
  return (
    <Section title="Draft" slot="draft">
      {!review.draft || Object.keys(review.draft).length === 0 ? (
        <p className="text-sm text-muted-foreground">No draft: the recommendation isn&apos;t to fight.</p>
      ) : (
        <dl className="space-y-4">
          {Object.entries(review.draft).map(([name, field]) => (
            <div key={name} data-field={name} className="grid gap-2 sm:grid-cols-3">
              <dt className="text-sm font-medium">{label(name)}</dt>
              <dd className="space-y-1 sm:col-span-2">
                <p className="text-sm whitespace-pre-wrap">{field.text}</p>
                <Sources sources={field.sources} records={review.records} />
              </dd>
            </div>
          ))}
        </dl>
      )}
      {verdict && (
        <div className="mt-4 border-t pt-3 text-sm" data-slot="review">
          <p className="font-medium">
            Reviewer: {verdict.ok ? "no problems found" : "asked for fixes"}
            {verdict.by && <span className="font-normal text-muted-foreground"> ({verdict.by})</span>}
          </p>
          {verdict.fixes.length > 0 && (
            <ul className="mt-1 list-disc pl-5">
              {verdict.fixes.map((fix) => (
                <li key={fix}>{fix}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </Section>
  );
}

function Evidence({ review }: { review: Review }) {
  return (
    <Section title="Evidence" slot="evidence">
      {review.evidence.length === 0 ? (
        <p className="text-sm text-muted-foreground">None found.</p>
      ) : (
        <ul className="space-y-2 text-sm">
          {review.evidence.map((e) => (
            <li key={`${e.agent}:${e.source}:${e.finding}`}>
              <span className="text-muted-foreground">{e.agent}:</span> {e.finding}
              <Sources sources={[e.source]} records={review.records} />
            </li>
          ))}
        </ul>
      )}
      {review.dropped.length > 0 && (
        <>
          <h3 className="mt-4 mb-1 text-sm font-semibold">Dropped: cited, but no tool returned the source</h3>
          <ul className="space-y-1 text-sm text-muted-foreground" data-slot="dropped">
            {review.dropped.map((e) => (
              <li key={`${e.agent}:${e.source}:${e.finding}`}>
                {e.agent}: {e.finding} ({e.source})
              </li>
            ))}
          </ul>
        </>
      )}
    </Section>
  );
}

function Runs({ runs }: { runs: DisputeDetail["runs"] }) {
  return (
    <Section title="Runs" slot="runs">
      <ol className="space-y-3 text-sm">
        {runs.map((run) => (
          <li key={run.thread_id}>
            <p className="font-medium">
              Round {run.round}, run {run.run}: {label(run.status).toLowerCase()}
              {run.outcome && `, ${run.outcome}`}
            </p>
            <p className="text-xs text-muted-foreground">started {formatTime(run.started_at)}</p>
            {run.decisions.map((d) => (
              <p key={d.decided_at} className="mt-1" data-slot="decision-made">
                {DECIDED[d.decision] ?? label(d.decision)} by {d.decided_by}, {formatTime(d.decided_at)}
                {d.waited_s !== null && ` after ${duration(d.waited_s)}`}
                {d.reason && `: “${d.reason}”`}
              </p>
            ))}
          </li>
        ))}
      </ol>
    </Section>
  );
}

// Each source a field or finding cites; opening one shows its record, as the tool returned it.
function Sources({ sources, records }: { sources: string[]; records: Record<string, unknown> }) {
  if (sources.length === 0) {
    return null;
  }
  return (
    <div className="mt-1 flex flex-wrap gap-1" data-slot="sources">
      {sources.map((source) => (
        <details key={source} className="text-xs" data-source={source}>
          <summary className="cursor-pointer rounded border bg-muted px-1.5 py-0.5 font-mono">{source}</summary>
          {source in records ? (
            <Json value={records[source]} />
          ) : (
            <p className="mt-1 text-destructive">No tool returned this record.</p>
          )}
        </details>
      ))}
    </div>
  );
}

function Json({ value }: { value: unknown }) {
  return (
    <pre className="mt-1 max-h-80 overflow-auto rounded border bg-stone-50 p-2 text-xs">
      {JSON.stringify(value, null, 2)}
    </pre>
  );
}

function Section({ title, slot, children }: { title: string; slot: string; children: React.ReactNode }) {
  return (
    <section className="rounded-lg border bg-white p-4" data-slot={slot}>
      <h2 className="mb-3 font-semibold">{title}</h2>
      {children}
    </section>
  );
}

function Stat({
  label: name,
  slot,
  value,
  note,
  urgent = false,
}: {
  label: string;
  slot: string;
  value: string;
  note?: string;
  urgent?: boolean;
}) {
  return (
    <div className="rounded-lg border bg-white p-4" data-slot={slot}>
      <dt className="text-sm text-muted-foreground">{name}</dt>
      <dd className={cn("text-xl font-semibold", urgent && "text-destructive")}>{value}</dd>
      {note && <dd className="font-mono text-xs text-muted-foreground">{note}</dd>}
    </div>
  );
}
