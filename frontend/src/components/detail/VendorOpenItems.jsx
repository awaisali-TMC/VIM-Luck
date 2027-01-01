import { useEffect, useState } from "react";
import Button from "../common/Button";
import { SkeletonTable } from "../common/Skeleton";
import { fetchVendorOpenItems } from "../../services/sapService";

const FIRST = 10;
const TYPES = { RE: "Invoice", KR: "Invoice", KG: "Credit note", KZ: "Payment", KA: "Vendor document", ZP: "Payment", AB: "Clearing", SA: "Journal" };
const day = (iso) => (iso ? iso.split("-").reverse().join(".") : "—");
const money = (n) => Number(n || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const same = (a, b) => Boolean(a && b) && a.replace(/\s/g, "").toUpperCase() === b.replace(/\s/g, "").toUpperCase();

/** What is posted and not yet paid to this vendor (MIR4's OI button). Mounted when opened. */
export default function VendorOpenItems({ invoice }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [all, setAll] = useState(false);

  useEffect(() => {
    let live = true;
    fetchVendorOpenItems(invoice.id)
      .then((d) => { if (live) setData(d); })
      .catch((err) => {
        const d = err.response?.data?.detail;
        if (live) setError(typeof d === "string" ? d : "The open items could not be read from SAP.");
      });
    return () => { live = false; };
  }, [invoice.id]);

  const items = data?.items || [];
  return (
    <div className="mt-4 border border-neutral-100 rounded-md bg-neutral-25 px-4 py-3">
      <div className="text-xs text-neutral-700 font-semibold">Open items in SAP</div>
      <div className="text-2xs text-neutral-500 mb-2">Posted and not yet paid. Parked invoices are not counted.</div>
      {error && <div className="bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-2xs text-danger-dark">{error}</div>}
      {!data && !error && <SkeletonTable rows={3} cols={6} />}
      {data && items.length === 0 && <div className="text-xs text-neutral-600">Nothing is open for this vendor in company code {data.company_code}.</div>}
      {items.length > 0 && (
        <>
          <div className="flex flex-wrap gap-x-8 gap-y-1 mb-3 text-xs">
            <span><span className="text-neutral-500">To pay:</span> <b className="font-mono">{money(data.total)}</b></span>
            <span><span className="text-neutral-500">Overdue:</span>{" "}
              <b className={`font-mono ${data.overdue ? "text-danger-dark" : "text-success-dark"}`}>{money(data.overdue)}</b></span>
            {data.special_total !== 0 && (
              <span title="Special G/L items such as down payments; not part of To pay">
                <span className="text-neutral-500">Advances / special:</span> <b className="font-mono">{money(data.special_total)}</b></span>
            )}
            <span className="text-neutral-400">company code {data.company_code} · its own currency</span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
                  <th className="text-left py-1.5 px-2">Document</th>
                  <th className="text-left py-1.5 px-2">Type</th>
                  <th className="text-left py-1.5 px-2">Reference</th>
                  <th className="text-left py-1.5 px-2">Posted</th>
                  <th className="text-left py-1.5 px-2">Due</th>
                  <th className="text-right py-1.5 px-2">Amount</th>
                </tr>
              </thead>
              <tbody>
                {(all ? items : items.slice(0, FIRST)).map((x) => (
                  <tr key={`${x.document}${x.year}${x.line}`} className="border-t border-neutral-100">
                    <td className="py-1.5 px-2 font-mono">{x.document}/{x.year}</td>
                    <td className="py-1.5 px-2">{x.special ? `Advance / special (${x.special})` : `${TYPES[x.type] || "Document"} (${x.type})`}</td>
                    <td className="py-1.5 px-2">
                      {x.reference || "—"}
                      {same(x.reference, invoice.invoice_number) && (
                        <span className="ml-1.5 text-[11px] font-semibold px-1.5 py-0.5 rounded border text-info-dark bg-info-bg border-info-base">same number as this invoice</span>
                      )}
                    </td>
                    <td className="py-1.5 px-2">{day(x.posting_date)}</td>
                    <td className="py-1.5 px-2">
                      {day(x.due_date)}
                      {x.overdue_days > 0 && <span className="text-danger-dark"> · {x.overdue_days} days late</span>}
                    </td>
                    <td className="py-1.5 px-2 text-right font-mono">
                      {money(x.amount)}
                      {x.amount_doc !== x.amount && <div className="text-2xs text-neutral-500">{x.currency} {money(x.amount_doc)}</div>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {items.length > FIRST && (
            <Button size="xs" variant="ghost" className="mt-2" onClick={() => setAll((v) => !v)}>
              {all ? "Show fewer" : `Show all ${items.length}`}
            </Button>
          )}
          {data.truncated && <div className="mt-2 text-2xs text-warning-dark">Only the first {items.length} items were read, so the totals are not complete. Use FBL1N in SAP for the full list.</div>}
        </>
      )}
    </div>
  );
}
