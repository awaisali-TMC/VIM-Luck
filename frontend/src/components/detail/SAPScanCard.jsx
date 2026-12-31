import { useState } from "react";
import Card from "../common/Card";
import Button from "../common/Button";
import { attachScanToSAP } from "../../services/sapService";

const WHERE = { BUS2081: "see it in MIR4", BUS2012: "see it in ME23N" };

/**
 * Client 2026-11-27, point 5: the invoice's scan in SAP's attachment list, on the
 * invoice and its POs. VIM attaches it right after parking; this card shows where it
 * is and lets the user send what is missing. Hidden while the feature is off.
 */
export default function SAPScanCard({ invoice, onChanged }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const scan = invoice.sap_scan;
  const links = scan?.links || [];
  const problems = scan?.problems || [];
  if (!scan?.enabled && !links.length) return null;

  // After an unpark and a new park the old document's link is no longer this invoice's.
  const here = `${String(invoice.sap_document_number).padStart(10, "0")}${invoice.sap_fiscal_year || ""}`;
  const current = links.filter((l) => l.type !== "BUS2081" || l.key === here);
  // scan.pos = the POs on SAP's own document; a PO link outside it was made by mistake.
  const pos = Array.isArray(scan?.pos) ? scan.pos : null;
  const isWrong = (l) => l.type === "BUS2012" && pos && !pos.includes(l.key);
  const shown = current.filter((l) => !isWrong(l));
  const wrong = current.filter(isWrong);
  const onInvoice = shown.some((l) => l.type === "BUS2081");
  const complete = onInvoice && !problems.length && !!pos;

  const send = async () => {
    setBusy(true);
    setError(null);
    try {
      await attachScanToSAP(invoice.id);
      await onChanged?.();
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not send the scan to SAP.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      title="Scan in SAP"
      subtitle="The invoice scan, attached to the SAP document and the PO"
      action={scan?.enabled && !complete && (
        <Button size="xs" variant="primary" onClick={send} disabled={busy}>
          {busy ? "Sending…" : problems.length ? "Try again" : onInvoice ? "Check PO" : "Attach scan"}
        </Button>
      )}
    >
      <div className="flex flex-col gap-1.5 text-xs">
        {shown.map((l) => (
          <div key={`${l.type}/${l.key}`} className="text-neutral-700">
            <span className="text-success-dark font-semibold">✓ Attached</span> to {l.label}
            <span className="text-2xs text-neutral-500"> · {WHERE[l.type]}, attachment list</span>
          </div>
        ))}
        {wrong.map((l) => (
          <div key={l.key} className="bg-warning-bg border border-warning-base rounded-md px-3 py-2 text-2xs text-warning-dark">
            Also attached to {l.label}, but this invoice is not on that PO in SAP. Remove it there: ME23N, attachment list.
          </div>
        ))}
        {!shown.length && !problems.length && <div className="text-2xs text-neutral-500">The scan is not in SAP yet.</div>}
        {[...problems, ...(error ? [error] : [])].map((p) => (
          <div key={p} className="bg-warning-bg border border-warning-base rounded-md px-3 py-2 text-2xs text-warning-dark">
            Not attached: {p} The invoice itself is safe in SAP.
          </div>
        ))}
      </div>
    </Card>
  );
}
