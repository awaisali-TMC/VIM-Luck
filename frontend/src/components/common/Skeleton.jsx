/**
 * Loading skeletons: grey placeholder blocks in the shape of what is coming,
 * instead of a "Loading..." line. The pulse stops for users who prefer reduced
 * motion (motion-safe).
 */
export function Skeleton({ className = "" }) {
  return <div aria-hidden="true" className={`motion-safe:animate-pulse bg-neutral-100 rounded ${className}`} />;
}

const WIDTHS = ["w-full", "w-11/12", "w-4/5", "w-2/3", "w-3/4"];

/** A few text lines (card bodies). */
export function SkeletonLines({ lines = 3, className = "" }) {
  return (
    <div role="status" aria-label="Loading" className={`flex flex-col gap-2 py-2 ${className}`}>
      {Array.from({ length: lines }, (_, i) => (
        <Skeleton key={i} className={`h-3 ${WIDTHS[i % WIDTHS.length]}`} />
      ))}
    </div>
  );
}

/** A table: a header bar and `rows` rows of `cols` cells (lists). */
export function SkeletonTable({ rows = 5, cols = 4, className = "" }) {
  return (
    <div role="status" aria-label="Loading" className={`flex flex-col gap-3 py-3 ${className}`}>
      <div className="flex gap-4">
        {Array.from({ length: cols }, (_, c) => <Skeleton key={c} className="h-2.5 flex-1 bg-neutral-200/70" />)}
      </div>
      {Array.from({ length: rows }, (_, r) => (
        <div key={r} className="flex gap-4">
          {Array.from({ length: cols }, (_, c) => (
            <Skeleton key={c} className={`h-3.5 flex-1 ${c === 0 ? "" : (r + c) % 3 === 0 ? "opacity-70" : ""}`} />
          ))}
        </div>
      ))}
    </div>
  );
}

/** A dashboard: a row of KPI tiles and two chart blocks. */
export function SkeletonDashboard() {
  return (
    <div role="status" aria-label="Loading" className="flex flex-col gap-4 p-1">
      <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
        {Array.from({ length: 4 }, (_, i) => (
          <div key={i} className="border border-neutral-100 rounded-base p-4 bg-neutral-0 flex flex-col gap-2">
            <Skeleton className="h-2.5 w-1/2" />
            <Skeleton className="h-6 w-2/3" />
          </div>
        ))}
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {Array.from({ length: 2 }, (_, i) => (
          <div key={i} className="border border-neutral-100 rounded-base p-4 bg-neutral-0">
            <Skeleton className="h-3 w-1/3 mb-4" />
            <Skeleton className="h-40 w-full" />
          </div>
        ))}
      </div>
    </div>
  );
}

/** A detail page: a title row and a few cards. */
export function SkeletonDetail() {
  return (
    <div role="status" aria-label="Loading" className="flex flex-col gap-4 p-1">
      <div className="flex items-center gap-3">
        <Skeleton className="h-6 w-40" />
        <Skeleton className="h-5 w-20 rounded-full" />
        <Skeleton className="h-5 w-16 rounded-full" />
      </div>
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <div className="lg:col-span-2 flex flex-col gap-4">
          {[5, 4].map((n, i) => (
            <div key={i} className="border border-neutral-100 rounded-base p-4 bg-neutral-0">
              <Skeleton className="h-3.5 w-1/4 mb-3" />
              <SkeletonLines lines={n} />
            </div>
          ))}
        </div>
        <div className="border border-neutral-100 rounded-base p-4 bg-neutral-0">
          <Skeleton className="h-64 w-full" />
        </div>
      </div>
    </div>
  );
}
