import { useState } from "react";
import Card from "../common/Card";
import Button from "../common/Button";
import { checkInvoiceInSAP, previewInvoiceEntry } from "../../services/sapService";
import { SkeletonTable } from "../common/Skeleton";

/**
 * Client 2026-11-27, point 4: look at the invoice's accounting entry before it is
 * parked. Shown to users as "Simulate" (client's wish, 2026-12-31). VIM builds it from exactly what the park would send (every park check
 * runs first); it is not SAP's simulation, which needs an SAP-side confirmation.
 *
 * Props: invoice, lineItemIds (selected lines, or null).
 */
export default function EntryPreviewCard({ invoice, lineItemIds = null, onChecked }) {
  const [entry, setEntry] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [check, setCheck] = useState(null);      // SAP's own answer
  const [checking, setChecking] = useState(false);
  const fmt = (n) => (n == null ? "" : Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));

  const show = async () => {
    setBusy(true);
    setError(null);
    setCheck(null);
    let built = null;
    try {
      built = await previewInvoiceEntry(invoice.id, lineItemIds);
      setEntry(built);
    } catch (err) {
      const d = err.response?.data?.detail;
      setEntry(null);
      setError(typeof d === "string" ? d : d?.message || "The entry could not be built.");
    } finally {
      setBusy(false);
    }
    // One click, as in SAP: the entry first, then SAP's own answer under it.
    if (built?.sap_check_available) await checkInSAP();
  };

  // SAP's own posting checks (CREATE1 with BKTXT = VALIDATE, rolled back).
  const checkInSAP = async () => {
    setChecking(true);
    setCheck(null);
    try {
      setCheck(await checkInvoiceInSAP(invoice.id, lineItemIds));
    } catch (err) {
      const d = err.response?.data?.detail;
      setCheck({ ok: false, message: typeof d === "string" ? d : d?.message || "SAP could not be asked.", sap_return: [] });
    } finally {
      setChecking(false);
      onChecked?.();          // SAP's messages are stored on the invoice
    }
  };

  return (
    <Card
      title="Simulate"
      subtitle="Vendor line, PO lines, tax and withholding tax that would go to SAP — before parking"
      action={<Button size="xs" variant="secondary" onClick={show} disabled={busy || checking}>{busy || checking ? "Simulating…" : entry ? "Simulate again" : "Simulate"}</Button>}
    >
      {error && <div className="bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-2xs text-danger-dark">{error}</div>}
      {busy && !entry && <SkeletonTable rows={4} cols={7} />}
      {!entry && !error && !busy && <div className="text-2xs text-neutral-500">Press Simulate to see the entry before you park. Nothing is saved in SAP.</div>}
      {entry && (
        <>
          <div className="text-2xs text-neutral-500 mb-2">
            Vendor {entry.vendor.number?.replace(/^0+/, "")} {entry.vendor.name} · company code {entry.company_code} ·
            reference {entry.reference} · posting date {entry.posting_date} · {entry.currency}
          </div>
          <table className="w-full border-collapse text-xs">
            <thead>
              <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
                <th className="text-left py-1.5 px-2">Account</th>
                <th className="text-left py-1.5 px-2">GL account</th>
                <th className="text-left py-1.5 px-2">Cost center</th>
                <th className="text-left py-1.5 px-2">Text</th>
                <th className="text-left py-1.5 px-2">Tax</th>
                <th className="text-right py-1.5 px-2">Debit</th>
                <th className="text-right py-1.5 px-2">Credit</th>
              </tr>
            </thead>
            <tbody>
              {entry.lines.map((l, i) => (
                <tr key={i} className="border-t border-neutral-100">
                  <td className="py-1.5 px-2">{l.account}</td>
                  <td className="py-1.5 px-2">
                    <span className="font-mono">{l.gl_account || "—"}</span>
                    {l.gl_name && <div className="text-2xs text-neutral-500">{l.gl_name}</div>}
                  </td>
                  <td className="py-1.5 px-2 font-mono">{l.cost_center || ""}</td>
                  <td className="py-1.5 px-2">
                    {l.text}
                    {l.quantity != null && <span className="text-neutral-500"> · {l.quantity} {l.unit}</span>}
                  </td>
                  <td className="py-1.5 px-2 font-mono">{l.tax_code || ""}</td>
                  <td className="py-1.5 px-2 text-right font-mono">{l.side === "debit" ? fmt(l.amount) : ""}</td>
                  <td className="py-1.5 px-2 text-right font-mono">{l.side === "credit" ? fmt(l.amount) : ""}</td>
                </tr>
              ))}
            </tbody>
            <tfoot>
              <tr className="border-t-2 border-neutral-200 font-semibold">
                <td className="py-2 px-2" colSpan={5}>
                  Total {entry.balanced ? <span className="text-success-dark font-normal">· balanced</span>
                    : <span className="text-danger-dark font-normal">· not balanced</span>}
                </td>
                <td className="py-2 px-2 text-right font-mono">{fmt(entry.debit)}</td>
                <td className="py-2 px-2 text-right font-mono">{fmt(entry.credit)}</td>
              </tr>
            </tfoot>
          </table>
          {entry.withholding_tax?.length > 0 && (
            <div className="mt-3 text-xs">
              <div className="text-2xs font-semibold text-neutral-500 uppercase mb-1">Withholding tax (estimate)</div>
              {entry.withholding_tax.map((w) => (
                <div key={`${w.wht_type}/${w.wht_code}`} className="flex justify-between py-0.5">
                  <span><span className="font-mono">{w.wht_type}</span> {w.name} {w.rate != null && `· ${w.rate}%`}</span>
                  <span className="font-mono">{fmt(w.estimate)}</span>
                </div>
              ))}
              <div className="flex justify-between pt-1 border-t border-neutral-100 font-semibold">
                <span>Vendor after withholding tax</span>
                <span className="font-mono">{fmt(entry.vendor_net_of_wht)}</span>
              </div>
            </div>
          )}
          {entry.withholding_tax_note && (
            <div className="mt-3 text-xs"><b>Withholding tax:</b> {entry.withholding_tax_note}</div>
          )}
          {entry.sap_check_available && (
            <div className="mt-3 border-t border-neutral-100 pt-2">
              <span className="text-2xs text-neutral-500">SAP's own posting checks (nothing is saved in SAP)</span>
              {checking && <div className="mt-2 text-2xs text-neutral-500 animate-pulse">Asking SAP…</div>}
              {check && (
                <div className={`mt-2 text-2xs rounded-md px-3 py-2 border ${check.ok
                  ? "bg-success-bg border-success-base text-success-dark" : "bg-danger-bg border-danger-base text-danger-dark"}`}>
                  {check.message}
                  {(check.sap_return || []).filter((m) => (m.TYPE || m.type) !== "S").map((m, i) => (
                    <div key={i} className="mt-0.5">{m.TYPE || m.type} {m.ID || ""} {m.NUMBER || ""}: {m.MESSAGE || m.text}</div>
                  ))}
                </div>
              )}
            </div>
          )}
          {(entry.gl_problems || []).map((p) => <div key={p} className="mt-2 text-2xs text-warning-dark">{p}</div>)}
          {entry.assignment_note && <div className="mt-2 text-2xs text-neutral-500">{entry.assignment_note}</div>}
          <div className="mt-2 text-2xs text-neutral-400">{entry.note}</div>
        </>
      )}
    </Card>
  );
}
