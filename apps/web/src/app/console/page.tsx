import Link from "next/link";
import { redirect } from "next/navigation";

import { type Me, consoleApi } from "@/lib/console/api";

export default async function ConsoleHome() {
  const me = await consoleApi<Me>("/me");
  if (me === "forbidden") {
    return null; // the layout explains
  }
  if (me.merchants.length === 1) {
    redirect(`/console/${me.merchants[0].id}`);
  }

  return (
    <>
      <h1 className="mb-6 text-2xl font-semibold">Your merchants</h1>
      {me.merchants.length === 0 ? (
        <p className="text-muted-foreground">You don&apos;t work on any merchant&apos;s disputes yet.</p>
      ) : (
        <ul className="grid gap-3 sm:grid-cols-2">
          {me.merchants.map((merchant) => (
            <li key={merchant.id}>
              <Link
                href={`/console/${merchant.id}`}
                className="block rounded-lg border bg-white p-4 hover:bg-accent"
              >
                <span className="font-medium">{merchant.name}</span>
                <span className="block text-sm text-muted-foreground">Disputes</span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
