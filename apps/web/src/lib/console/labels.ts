// Names and formats shared by the console's server pages and its forms (which can't import
// api.ts: it reads the session cookie).

export const CHOICES: Record<string, string> = {
  approve: "Approve and submit",
  edit: "Edit",
  accept: "Accept the dispute",
  fight: "Fight",
  drop: "Drop",
};

// A decision made, as the run's history names it: "Approved by sam".
export const DECIDED: Record<string, string> = {
  approve: "Approved",
  edit: "Edited",
  accept: "Accepted",
  fight: "Fought",
  drop: "Dropped",
};

export function label(words: string): string {
  const text = words.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const TIME = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" });

export function formatTime(iso: string): string {
  return TIME.format(new Date(iso));
}

/** Seconds from now until an ISO date-time (negative once past). The page is rendered on the
 *  server for each request, so "now" is the request's time. */
export function secondsUntil(iso: string): number {
  return (new Date(iso).getTime() - Date.now()) / 1000;
}

/** Time left as "2d 4h", "5h 12m", or "12m"; "past" once it's gone. */
export function timeLeft(seconds: number): string {
  if (seconds <= 0) {
    return "past";
  }
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days > 0) {
    return `${days}d ${hours}h`;
  }
  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`;
}

export const DAY_S = 86400;

/** A duration in seconds as "3h 5m", "4m", or "40s". */
export function duration(seconds: number): string {
  if (seconds < 60) {
    return `${Math.round(seconds)}s`;
  }
  return timeLeft(seconds);
}
