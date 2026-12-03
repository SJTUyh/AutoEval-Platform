/** Presentation only: preserve original values for sorting, scoring and evidence. */
export function formatScore(value: number): string {
  return Number.isFinite(value) ? value.toFixed(2) : "—";
}

export function formatAccuracy(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? `${formatScore(value)}%` : "—";
}

export function formatDuration(seconds: number | null | undefined, withMilliseconds = false): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return "—";
  const milliseconds = withMilliseconds ? Math.round(seconds * 1000) : Math.round(seconds) * 1000;
  const wholeSeconds = Math.floor(milliseconds / 1000);
  const pad = (value: number) => String(value).padStart(2, "0");
  const hours = Math.floor(wholeSeconds / 3600);
  const minutes = Math.floor(wholeSeconds / 60) % 60;
  const fraction = String(milliseconds % 1000).padStart(3, "0").replace(/0+$/, "");
  const parts: string[] = [];
  if (hours > 0) parts.push(`${hours}h`);
  if (hours > 0 || minutes > 0) parts.push(`${hours > 0 ? pad(minutes) : minutes}m`);
  const rest = wholeSeconds % 60;
  parts.push(`${parts.length ? pad(rest) : rest}${fraction ? "." + fraction : ""}s`);
  return parts.join(" ");
}
