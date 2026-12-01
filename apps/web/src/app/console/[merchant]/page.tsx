import Link from "next/link";
import { notFound } from "next/navigation";

import { AutoRefresh } from "@/components/console/auto-refresh";
import { MerchantNav } from "@/components/console/merchant-nav";
import { SampleDispute } from "@/components/console/sample-dispute";
import { type QueueItem, consoleApi, signedInFor } from "@/lib/console/api";
import { DAY_S, formatTime, label, timeLeft } from "@/lib/console/labels";
import { cn } from "@/lib/utils";

// The merchant's disputes, soonest deadline first (the API's order): by default those whose
// run awaits a decision, or all of them. Once a dispute isn't open, its status shows in place
// of the time left. A merchant on the simulated processor also offers sample disputes, for a
// demo's visitors.
export default async function Queue({
  params,
  searchParams,
}: {
  params: Promise<{ merchant: string }>;
  searchParams: Promise<{ show?: string }>;
}) {
  const { merchant: merchantId } = await params;
  const all = (await searchParams).show === "all";
  const { me, merchant } = await signedInFor(merchantId);
  const result = await consoleApi<{ disputes: QueueItem[] }>(
    `/merchants/${encodeURIComponent(merchant.id)}/disputes`,
  );
  if (result === "forbidden") {
    notFound();
  }
  const shown = all ? result.disputes : result.disputes.filter((d) => d.awaiting_decision);
  const filters = [
    { label: "Awaiting a decision", href: `/console/${merchant.id}`, current: !all },
    { label: "All", href: `/console/${merchant.id}?show=all`, current: all },
  ];

  return (
    <>
      <AutoRefresh seconds={30} />
      <h1 className="mb-4 text-2xl font-semibold">{merchant.name}</h1>
      <MerchantNav merchant={merchant.id} current="" role={me.role} />
      {merchant.samples && <SampleDispute merchant={merchant.id} />}
      <nav className="mb-4 flex flex-wrap gap-2 text-sm" aria-label="Show">
        {filters.map((f) => (
          <Link
            key={f.label}
            href={f.href}
            aria-current={f.current ? "page" : undefined}
            className={cn(
              "rounded-md border px-3 py-1",
              f.current ? "bg-primary text-primary-foreground" : "bg-white hover:bg-accent",
            )}
          >
            {f.label}
          </Link>
        ))}
      </nav>
      {shown.length === 0 ? (
        <p className="text-muted-foreground">
          {all ? "No disputes." : "No disputes awaiting a decision."}
        </p>
      ) : (
        <div className="overflow-x-auto rounded-lg border bg-white">
          <table className="w-full text-left text-sm">
            <thead className="border-b bg-muted text-xs text-muted-foreground uppercase">
              <tr>
                <th className="px-3 py-2">Dispute</th>
                <th className="px-3 py-2">Reason</th>
                <th className="px-3 py-2 text-right">Amount</th>
                <th className="px-3 py-2">Deadline</th>
                <th className="px-3 py-2">Time left</th>
                <th className="px-3 py-2">Run</th>
                <th className="px-3 py-2">Recommendation</th>
                <th className="px-3 py-2">Decided by</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((d) => {
                const urgent = d.seconds_left !== null && d.seconds_left < DAY_S;
                return (
                  <tr key={d.dispute_id} data-dispute={d.dispute_id} className="border-b last:border-0 hover:bg-accent">
                    <td className="px-3 py-2 whitespace-nowrap">
                      <Link className="underline" href={`/console/${merchant.id}/disputes/${d.dispute_id}`}>
                        {d.dispute_id}
                      </Link>
                    </td>
                    <td className="px-3 py-2">{d.reason_code}</td>
                    <td className="px-3 py-2 text-right whitespace-nowrap tabular-nums">{d.amount}</td>
                    <td className="px-3 py-2 whitespace-nowrap">{formatTime(d.deadline)}</td>
                    <td
                      data-slot="time-left"
                      data-urgent={urgent || undefined}
                      className={cn("px-3 py-2 whitespace-nowrap", urgent && "font-medium text-destructive")}
                    >
                      {d.seconds_left === null ? label(d.status) : timeLeft(d.seconds_left)}
                    </td>
                    <td className="px-3 py-2">{d.latest_run ? label(d.latest_run.status) : "–"}</td>
                    <td className="px-3 py-2">{d.latest_run?.recommendation ?? "–"}</td>
                    <td className="px-3 py-2">{d.latest_run?.decided_by ?? "–"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
