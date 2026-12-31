import { useEffect, useState } from "react";
import { fetchSapDuplicates } from "../../services/sapService";

/**
 * Client 2026-11-27, point 2: SAP already holds this invoice (parked or posted, by any
 * route). Shown before the user validates or parks; the server blocks both as well.
 */
export default function SAPDuplicateCard({ invoiceId, refreshKey, onResult }) {
  const key = `${invoiceId}|${refreshKey}`;
  const [result, setResult] = useState({ key: null, data: null });
  const [showAll, setShowAll] = useState(false);

  useEffect(() => {
    let cancelled = false;
    onResult?.(null);
    fetchSapDuplicates(invoiceId)
      .then((data) => {
        if (cancelled) return;
        setResult({ key, data });
        onResult?.(data);
      })
      .catch(() => {
        if (!cancelled) setResult({ key, data: { docs: [], problem: "SAP could not be checked for duplicates. It is checked again at parking." } });
      });
    return () => { cancelled = true; };
  }, [invoiceId, key]); // eslint-disable-line react-hooks/exhaustive-deps

  const data = result.key === key ? result.data : null;
  if (!data) {
    return <div className="text-2xs text-neutral-500 animate-pulse px-1">Checking SAP for duplicates…</div>;
  }
  if (data.docs.length) {
    // Posted documents first: they are the ones that would be paid twice.
    const docs = [...data.docs].sort((a, b) => (b.status === "posted") - (a.status === "posted"));
    const shown = showAll ? docs : docs.slice(0, 3);
    return (
      <div role="alert" className="bg-danger-bg border border-danger-base rounded-lg px-4 py-3 text-xs text-danger-dark">
        <div className="font-semibold">⛔ Already in SAP. This invoice is blocked.</div>
        {shown.map((d) => (
          <div key={`${d.document}/${d.year}`} className="mt-1">
            SAP document <strong>{d.document}/{d.year}</strong> ({d.status}) has the {d.why}.
          </div>
        ))}
        {docs.length > 3 && (
          <button type="button" onClick={() => setShowAll(!showAll)}
            className="mt-1 text-2xs font-semibold underline bg-transparent border-none cursor-pointer text-danger-dark p-0">
            {showAll ? "Show less" : `Show all ${docs.length}`}
          </button>
        )}
        <div className="mt-1 text-2xs">Open it in MIR4 to compare. If that document is wrong, reverse or delete it in SAP first.</div>
      </div>
    );
  }
  if (data.problem) {
    return <div className="bg-warning-bg border border-warning-base rounded-md px-4 py-2 text-2xs text-warning-dark">{data.problem}</div>;
  }
  return null;
}
