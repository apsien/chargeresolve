import Link from "next/link";

import { Button } from "@/components/ui/button";
import { type Me, consoleApi } from "@/lib/console/api";

export const metadata = { title: "ChargeResolve console" };

export default async function ConsoleLayout({ children }: { children: React.ReactNode }) {
  const me = await consoleApi<Me>("/me");

  return (
    <div className="min-h-dvh bg-stone-50">
      <header className="border-b bg-white">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-4 py-3 sm:px-6">
          <Link href="/console" className="font-semibold">
            ChargeResolve console
          </Link>
          <div className="flex items-center gap-3 text-sm">
            {me !== "forbidden" && (
              <span data-slot="user">
                {me.name} <span className="text-muted-foreground">({me.role})</span>
              </span>
            )}
            <form action="/auth/logout" method="post">
              <Button variant="outline" size="sm" type="submit">
                Sign out
              </Button>
            </form>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-4 py-8 sm:px-6">
        {me === "forbidden" ? (
          <p role="alert">
            Your account has no console role. Ask an administrator to add you to the analyst or
            supervisor group.
          </p>
        ) : (
          children
        )}
      </main>
    </div>
  );
}
