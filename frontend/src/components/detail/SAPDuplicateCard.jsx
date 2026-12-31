import { useEffect, useState } from "react";
import { fetchSapDuplicates } from "../../services/sapService";

/**
 * Client 2026-11-27, point 2: SAP already holds this invoice (parked or posted, by any
 * route). Shown before the user validates or parks; the server blocks both as well.
 */
export default function SAPDuplicateCard({ invoiceId, refreshKey, onResult }) {
  const key = `${invoiceId}|${refreshKey}`;
  const [result, setResult] = useState({ key: null, data: null });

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
    return (
      <div role="alert" className="bg-danger-bg border border-danger-base rounded-lg px-4 py-3 text-xs text-danger-dark">
        <div className="font-semibold">⛔ Already in SAP. This invoice is blocked.</div>
        {data.docs.map((d) => (
          <div key={`${d.document}/${d.year}`} className="mt-1">
            SAP document <strong>{d.document}/{d.year}</strong> ({d.status}) has the {d.why}.
          </div>
        ))}
        <div className="mt-1 text-2xs">Open it in MIR4 to compare. If that document is wrong, reverse or delete it in SAP first.</div>
      </div>
    );
  }
  if (data.warnings?.length) {
    return (
      <div className="bg-warning-bg border border-warning-base rounded-md px-4 py-3 text-xs text-warning-dark">
        <strong>⚠️ SAP has this invoice number on another goods receipt:</strong>{" "}
        {data.warnings.map((d) => `${d.document}/${d.year} (${d.status})`).join(", ")}.
        You can go on; check it is not the same bill.
      </div>
    );
  }
  if (data.problem) {
    return <div className="bg-warning-bg border border-warning-base rounded-md px-4 py-2 text-2xs text-warning-dark">{data.problem}</div>;
  }
  return null;
}
