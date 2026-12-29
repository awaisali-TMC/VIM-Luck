import { useState } from "react";
import Card from "../common/Card";
import Button from "../common/Button";
import { getSAPEntry } from "../../services/sapService";
import { SkeletonLines } from "../common/Skeleton";

/**
 * Client 2026-11-27, point 6: once the invoice is parked or posted, read back from
 * SAP what it recorded: the document, its items, and once posted the accounting
 * lines (vendor, GL accounts, cost centers, tax) and the withholding tax.
 */
export default function SAPEntryCard({ invoice }) {
  const [entry, setEntry] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const fmt = (n) => (n ? Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "");

  const read = async () => {
    setBusy(true);
    setError(null);
    try {
      setEntry(await getSAPEntry(invoice.id));
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not read the entry from SAP.");
    } finally {
      setBusy(false);
    }
  };

  const h = entry?.header;
  return (
    <Card
      title="Entry in SAP"
      subtitle={`Document ${invoice.sap_document_number}/${invoice.sap_fiscal_year} as SAP recorded it — vendor account, amounts, tax`}
      action={<Button size="xs" variant="secondary" onClick={read} disabled={busy}>{busy ? "Reading…" : entry ? "Refresh" : "Read from SAP"}</Button>}
    >
      {error && <div className="bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-2xs text-danger-dark">{error}</div>}
      {busy && !entry && <SkeletonLines lines={4} />}
      {!entry && !error && !busy && <div className="text-2xs text-neutral-500">Click "Read from SAP" to see what SAP recorded.</div>}
      {entry && (
        <div className="flex flex-col gap-3 text-xs">
          {h && (
            <div className="text-neutral-700">
              <strong>{h.status === "posted" ? "Posted" : "Parked"}</strong> · vendor <span className="font-mono">{h.vendor}</span> ·
              reference {h.reference} · gross <span className="font-mono">{fmt(h.gross)}</span> · company code {h.company_code}
              {h.reversed_by && <span className="text-danger-dark"> · reversed by {h.reversed_by}</span>}
            </div>
          )}
          {entry.items?.length > 0 && (
            <table className="w-full border-collapse">
              <thead>
                <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
                  <th className="text-left py-1 px-2">PO</th><th className="text-left py-1 px-2">Item</th>
                  <th className="text-left py-1 px-2">GR / SES</th><th className="text-right py-1 px-2">Quantity</th>
                  <th className="text-right py-1 px-2">Amount</th>
                </tr>
              </thead>
              <tbody>
                {entry.items.map((it, i) => (
                  <tr key={i} className="border-t border-neutral-100">
                    <td className="py-1 px-2 font-mono">{it.po_number}</td><td className="py-1 px-2">{it.po_item}</td>
                    <td className="py-1 px-2 font-mono">{it.gr || "—"}</td>
                    <td className="py-1 px-2 text-right">{it.quantity || ""}</td>
                    <td className="py-1 px-2 text-right font-mono">{fmt(it.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {entry.fi && (
            <div>
              <div className="text-2xs font-semibold text-neutral-500 uppercase mb-1">
                Accounting document {entry.fi.document}/{entry.fi.year} · {entry.fi.type} · {entry.fi.posting_date}
              </div>
              <table className="w-full border-collapse">
                <thead>
                  <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
                    <th className="text-left py-1 px-2">Line</th><th className="text-left py-1 px-2">Account</th>
                    <th className="text-left py-1 px-2">Cost center</th><th className="text-left py-1 px-2">Tax</th>
                    <th className="text-right py-1 px-2">Debit</th><th className="text-right py-1 px-2">Credit</th>
                  </tr>
                </thead>
                <tbody>
                  {entry.fi.lines.map((l) => (
                    <tr key={l.line} className="border-t border-neutral-100">
                      <td className="py-1 px-2">{l.line}</td>
                      <td className="py-1 px-2 font-mono">{l.kind} {l.account}</td>
                      <td className="py-1 px-2 font-mono">{l.cost_center}</td><td className="py-1 px-2 font-mono">{l.tax_code}</td>
                      <td className="py-1 px-2 text-right font-mono">{fmt(l.debit)}</td>
                      <td className="py-1 px-2 text-right font-mono">{fmt(l.credit)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {entry.fi.withholding_tax?.length > 0 && (
                <div className="mt-2">
                  {entry.fi.withholding_tax.map((w, i) => (
                    <div key={i} className="flex justify-between">
                      <span>WHT <span className="font-mono">{w.wht_type}/{w.wht_code}</span> on {fmt(w.base)}</span>
                      <span className="font-mono">{fmt(w.amount)}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
          {h?.status !== "posted" && h && (
            <div className="text-2xs text-neutral-500">Parked: SAP has no accounting entry yet. It appears here once SAP posts the invoice.</div>
          )}
          {(entry.problems || []).map((p) => <div key={p} className="text-2xs text-warning-dark">{p}</div>)}
        </div>
      )}
    </Card>
  );
}
