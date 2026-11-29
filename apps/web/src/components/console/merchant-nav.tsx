import Link from "next/link";

import type { Merchant, Role } from "@/lib/console/api";
import { cn } from "@/lib/utils";

type View = "" | "/dashboard";

const VIEWS: { label: string; path: View; roles: Role[] }[] = [
  { label: "Disputes", path: "", roles: ["analyst", "supervisor"] },
  { label: "Dashboard", path: "/dashboard", roles: ["supervisor"] },
];

export function MerchantNav({
  merchant,
  current,
  role,
}: {
  merchant: string;
  current: View;
  role: Role;
}) {
  return (
    <nav className="mb-4 flex gap-4 border-b text-sm" aria-label="Merchant views">
      {VIEWS.filter((view) => view.roles.includes(role)).map((view) => (
        <Link
          key={view.label}
          href={`/console/${merchant}${view.path}`}
          aria-current={view.path === current ? "page" : undefined}
          className={cn(
            "-mb-px border-b-2 px-1 pb-2",
            view.path === current
              ? "border-primary font-medium"
              : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {view.label}
        </Link>
      ))}
    </nav>
  );
}

// A view of a merchant the user works on but their role doesn't include: said plainly, with
// the views they have. A merchant they don't work on stays a 404.
export function RoleNeeded({
  merchant,
  current,
  role,
}: {
  merchant: Merchant;
  current: View;
  role: Role;
}) {
  const view = VIEWS.find((v) => v.path === current)!;
  return (
    <>
      <h1 className="mb-4 text-2xl font-semibold">{merchant.name}</h1>
      <MerchantNav merchant={merchant.id} current={current} role={role} />
      <p role="alert" data-slot="role-needed" className="text-muted-foreground">
        The {view.label.toLowerCase()} needs the {view.roles[0]} role. You&apos;re signed in as{" "}
        {/^[aeiou]/.test(role) ? "an" : "a"} {role}.
      </p>
    </>
  );
}
