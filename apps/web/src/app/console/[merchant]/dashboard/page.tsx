import Link from "next/link";

import { MerchantNav, RoleNeeded } from "@/components/console/merchant-nav";
import { type Dashboard, consoleApi, signedInFor } from "@/lib/console/api";
import { duration, label } from "@/lib/console/labels";
import { cn } from "@/lib/utils";

// The merchant's dashboard, for supervisors (DESIGN.md section 6.5): disputes by their latest
// run's status, decisions by action and by who made them, the issuer's outcomes, the money
// recovered, the model cost per dispute, and how long analysts take to decide.
const PERIODS = [7, 30, 90];
const USD = new Intl.NumberFormat("en", { style: "currency", currency: "USD" });

export default async function DashboardPage({
  params,
  searchParams,
}: {
  params: Promise<{ merchant: string }>;
  searchParams: Promise<{ days?: string }>;
}) {
  const { merchant: merchantId } = await params;
  const asked = Number((await searchParams).days);
  const days = PERIODS.includes(asked) ? asked : 30;
  const { me, merchant } = await signedInFor(merchantId);
  const result = await consoleApi<Dashboard>(
    `/merchants/${encodeURIComponent(merchant.id)}/dashboard?days=${days}`,
  );
  if (result === "forbidden") {
    return <RoleNeeded merchant={merchant} current="/dashboard" role={me.role} />;
  }
  const wait = result.decision_wait_s;

  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{merchant.name}</h1>
      <MerchantNav merchant={merchant.id} current="/dashboard" role={me.role} />
      <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-muted-foreground">
          Decisions, outcomes, and cost over the last {days} days; disputes by their latest run.
        </p>
        <nav className="flex gap-2 text-sm" aria-label="Period">
          {PERIODS.map((period) => (
            <Link
              key={period}
              href={`/console/${merchant.id}/dashboard?days=${period}`}
              aria-current={period === days ? "page" : undefined}
              className={cn(
                "rounded border px-2 py-1",
                period === days ? "bg-primary text-primary-foreground" : "bg-white hover:bg-accent",
              )}
            >
              {period} days
            </Link>
          ))}
        </nav>
      </div>

      <dl className="mb-6 grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="Recovered" slot="recovered" value={USD.format(Number(result.recovered))} note="disputes won" />
        <Stat
          label="Model cost per dispute"
          slot="cost"
          value={USD.format(Number(result.cost_per_dispute))}
          note={`over ${result.disputes_costed} disputes`}
        />
        <Stat
          label="Time to decide (median)"
          slot="wait-median"
          value={wait.median === null ? "–" : duration(wait.median)}
          note={`${wait.decisions} analysts' decisions`}
        />
        <Stat
          label="Time to decide (mean)"
          slot="wait-mean"
          value={wait.mean === null ? "–" : duration(wait.mean)}
        />
      </dl>

      <div className="grid gap-4 lg:grid-cols-2">
        <Breakdown title="Disputes by status" slot="by-status" counts={result.disputes_by_status} />
        <Breakdown title="Outcomes" slot="outcomes" counts={result.outcomes} />
        <Breakdown title="Decisions by action" slot="by-action" counts={result.decisions_by_action} />
        <Breakdown title="Decisions by who made them" slot="by-decider" counts={result.decisions_by_decider} />
      </div>
    </>
  );
}

function Stat({ label: name, slot, value, note }: { label: string; slot: string; value: string; note?: string }) {
  return (
    <div className="rounded-lg border bg-white p-4" data-slot={slot}>
      <dt className="text-sm text-muted-foreground">{name}</dt>
      <dd className="text-2xl font-semibold">{value}</dd>
      {note && <dd className="text-xs text-muted-foreground">{note}</dd>}
    </div>
  );
}

function Breakdown({ title, slot, counts }: { title: string; slot: string; counts: Record<string, number> }) {
  const rows = Object.entries(counts);
  const max = Math.max(1, ...rows.map(([, n]) => n));
  return (
    <section className="rounded-lg border bg-white p-4" data-slot={slot}>
      <h2 className="mb-3 font-semibold">{title}</h2>
      {rows.length === 0 ? (
        <p className="text-sm text-muted-foreground">None yet.</p>
      ) : (
        <table className="w-full text-sm">
          <tbody>
            {rows.map(([name, n]) => (
              <tr key={name}>
                <td className="py-1 pr-2">{label(name)}</td>
                <td className="w-1/2 py-1">
                  <div className="h-2 rounded bg-primary" style={{ width: `${(n / max) * 100}%` }} />
                </td>
                <td className="py-1 pl-2 text-right tabular-nums">{n}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
