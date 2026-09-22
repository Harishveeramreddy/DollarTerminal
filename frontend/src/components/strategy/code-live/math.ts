/** EMA aligned to `values`. First `period - 1` entries are null. */
export function ema(values: number[], period: number): Array<number | null> {
  const n = Math.floor(period);
  if (n < 1 || values.length < n) return [];
  const k = 2 / (n + 1);
  const seed = values.slice(0, n).reduce((a, b) => a + b, 0) / n;
  const out: Array<number | null> = Array(n - 1).fill(null);
  out.push(seed);
  let prev = seed;
  for (const v of values.slice(n)) {
    prev = v * k + prev * (1 - k);
    out.push(prev);
  }
  return out;
}

/** Floor a unix-second timestamp to the IST-aligned bar open. */
export function floorBarUnix(tsSec: number, intervalMin: number): number {
  const mins = Math.max(1, intervalMin);
  const istOffset = (5 * 60 + 30) * 60;
  const ist = tsSec + istOffset;
  const d = new Date(ist * 1000);
  const dayMins = d.getUTCHours() * 60 + d.getUTCMinutes();
  const floored = Math.floor(dayMins / mins) * mins;
  const dayStart = Date.UTC(
    d.getUTCFullYear(),
    d.getUTCMonth(),
    d.getUTCDate(),
  );
  return Math.floor(dayStart / 1000) + floored * 60 - istOffset;
}

export function formatOi(num: number): string {
  if (!num) return "0";
  if (num >= 10_000_000) return `${(num / 10_000_000).toFixed(1)}Cr`;
  if (num >= 100_000) return `${(num / 100_000).toFixed(1)}L`;
  if (num >= 1_000) return `${(num / 1_000).toFixed(1)}K`;
  return Math.round(num).toString();
}
