import Link from "next/link";

import { Analytics } from "@/components/analytics";

// The home page: what ChargeResolve is, that this is a live demo, and the way in (the tour at
// /try, and the console). Public: no sign-in.
export default function Home() {
  return (
    <main className="mx-auto max-w-xl px-4 py-16">
      <h1 className="mb-2 text-2xl font-semibold">ChargeResolve</h1>
      <p className="mb-4 text-muted-foreground">
        AI agents that answer card disputes (chargebacks) for online stores. For each dispute,
        they gather the evidence from the store&apos;s orders, support conversations, the
        carrier&apos;s tracking, and the payment&apos;s records; decide whether to fight or
        accept; and draft the response to the bank, every claim citing its source. The
        store&apos;s analysts review and approve each one in a console.
      </p>
      <p className="mb-6 text-muted-foreground">
        This is a live demo with a made-up store, Larkfield Outdoor. Its orders, customers,
        and systems are simulated; the agents are real.
      </p>
      <p className="mb-8">
        <Link
          className="inline-block rounded-md bg-primary px-4 py-2 font-medium text-primary-foreground"
          href="/try"
        >
          Take the tour
        </Link>
      </p>
      <h2 className="mb-2 font-semibold">For the store&apos;s analysts</h2>
      <p>
        <Link className="underline" href="/console">
          The console
        </Link>
      </p>
      <Analytics />
    </main>
  );
}
