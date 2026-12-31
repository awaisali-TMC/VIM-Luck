// The server stores times in UTC, but SQLite drops the time zone, so they arrive
// as "2026-12-31T13:02:17" and the browser would read them as local time (5 hours
// early in Pakistan). Marks such values as UTC. Dates without a time, and times
// that already carry a zone, are left alone.
const NAIVE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/;

export function markUtc(value) {
  if (typeof value === "string") return NAIVE_TIME.test(value) ? `${value}Z` : value;
  if (Array.isArray(value)) return value.map(markUtc);
  // Plain JSON objects only: a Blob (file download) must pass through untouched.
  if (value && Object.getPrototypeOf(value) === Object.prototype) {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, markUtc(v)]));
  }
  return value;
}
