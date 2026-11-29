import Link from "next/link";

export const metadata = { title: "Sign-in failed" };

export default function SignInFailed() {
  return (
    <main className="mx-auto max-w-xl px-4 py-16">
      <h1 className="mb-2 text-2xl font-semibold">Sign-in didn&apos;t work</h1>
      <p className="mb-6 text-muted-foreground">
        The sign-in was cancelled, took too long, or couldn&apos;t be completed.
      </p>
      <Link className="underline" href="/console">
        Try again
      </Link>
    </main>
  );
}
