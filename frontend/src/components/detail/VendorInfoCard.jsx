import { useCallback, useEffect, useState } from "react";
import Card from "../common/Card";
import Button from "../common/Button";
import FBRVerificationBadge from "../common/FBRVerificationBadge";
import { SkeletonLines } from "../common/Skeleton";
import VendorOpenItems from "./VendorOpenItems";
import SrbStatusRow from "./SrbStatusRow";
import { fetchVendorInfo } from "../../services/sapService";

const SRB_EDITORS = ["admin", "ap_manager", "ap_operator", "tax_manager"];
const STATE = {
  active: ["Active in SAP", "bg-success-bg border-success-base text-success-dark", "bg-success-base"],
  blocked: ["Blocked in SAP", "bg-danger-bg border-danger-base text-danger-dark", "bg-danger-base"],
  deleted: ["Marked for deletion in SAP", "bg-danger-bg border-danger-base text-danger-dark", "bg-danger-base"],
};
const ATL = {
  active: ["Active", "text-success-dark bg-success-bg border-success-base"],
  inactive: ["Inactive", "text-danger-dark bg-danger-bg border-danger-base"],
  not_found: ["Not on ATL", "text-danger-dark bg-danger-bg border-danger-base"],
};

// The vendor's tax ID is an NTN, or a CNIC (13 digits) for an individual.
const isCnic = (v) => String(v || "").replace(/\D/g, "").length === 13;
const day = (iso) => (iso ? iso.split("-").reverse().join(".") : "");

function Row({ label, value, mono = false }) {
  return (
    <div className="text-xs leading-5 break-words">
      <span className="text-neutral-400">{label}:</span>{" "}
      {value ? <span className={`text-neutral-800 font-medium ${mono ? "font-mono" : ""}`}>{value}</span>
        : <span className="text-neutral-300">—</span>}
    </div>
  );
}

function Column({ title, children }) {
  return (
    <div className="min-w-0 flex flex-col gap-1">
      <div className="text-2xs font-semibold text-neutral-500 uppercase tracking-wider mb-1">{title}</div>
      {children}
    </div>
  );
}

/**
 * Everything about the invoice's vendor in one look: its SAP record, contact,
 * tax numbers with FBR / SRB status, and bank and payment terms.
 * Props: invoice, fbrInfo, fbrLoading, onRecheckFbr, currentUser, onDue (the due date from
 * the payment terms, {value, note}, or null while it is not known).
 */
export default function VendorInfoCard({ invoice, fbrInfo, fbrLoading, onRecheckFbr, currentUser, onDue }) {
  const isSupplier = !currentUser || currentUser.role === "supplier";
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(!isSupplier);
  const [showFbr, setShowFbr] = useState(false);
  const [showOpen, setShowOpen] = useState(false);

  const load = useCallback(async () => {
    if (isSupplier) return;
    setLoading(true);
    setError(null);
    try {
      setData(await fetchVendorInfo(invoice.id));
    } catch (err) {
      const d = err.response?.data?.detail;
      setData(null);
      setError(typeof d === "string" ? d : "The vendor could not be read from SAP.");
    } finally {
      setLoading(false);
    }
  // Another PO, NTN, name or date can mean another vendor or due date.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isSupplier, invoice.id, invoice.matched_po_id, invoice.supplier_ntn, invoice.supplier_name,
    invoice.sap_layout, invoice.invoice_date, invoice.sap_baseline_date]);
  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    const due = data?.due;
    onDue?.(due ? {
      value: day(due.date),
      note: `From payment terms ${data.vendor.terms.code}: ${due.from} + ${due.days} days`,
    } : null);
  }, [data, onDue]);

  const v = data?.vendor;
  const taxId = (invoice.supplier_ntn || "").trim();
  const idKind = fbrInfo?.identifier_type === "CNIC" || isCnic(taxId) ? "CNIC" : "NTN";
  const ntn = v?.ntn && !isCnic(v.ntn) ? v.ntn : idKind === "NTN" ? taxId : "";
  const cnic = v?.cnic || (isCnic(v?.ntn) ? v.ntn : idKind === "CNIC" ? taxId : "");
  const atlName = fbrInfo?.income_tax?.business_name || fbrInfo?.business_name || fbrInfo?.income_tax?.name || fbrInfo?.taxpayer_name;
  const details = [
    ...(fbrInfo?.profile?.fields || []).map((f) => [f.label, f.value]),
    ...[["Income Tax (ATL)", fbrInfo?.income_tax], ["Sales Tax (ATL)", fbrInfo?.sales_tax]]
      .filter(([, s]) => s && (s.name || s.status_date || s.registration_no))
      .map(([label, s]) => [label, [s.registration_no, s.name, s.business_name !== s.name && s.business_name,
        s.filing_status, s.status_date && `as of ${s.status_date}`].filter(Boolean).join(" · ")]),
  ];
  const [stateText, stateTone, stateDot] = STATE[v?.state] || STATE.active;
  const terms = v?.terms;
  const wait = loading && !data;
  const none = <div className="text-xs text-neutral-400">{error ? "Not available" : "Not in SAP"}</div>;

  return (
    <Card
      title="Vendor Information"
      subtitle={invoice.supplier_name || v?.name || "Vendor of this invoice"}
      action={(
        <Button size="xs" variant="ghost" disabled={loading || fbrLoading}
          onClick={() => { load(); if (taxId) onRecheckFbr(); }}>
          {loading || fbrLoading ? "Checking…" : "Re-check"}
        </Button>
      )}
    >
      {error && <div className="mb-3 bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-2xs text-danger-dark">{error}</div>}
      <div className={`grid grid-cols-1 gap-6 ${isSupplier ? "" : "md:grid-cols-2 xl:grid-cols-4"}`}>
        {!isSupplier && (
          <Column title="SAP vendor">
            {wait ? <SkeletonLines lines={4} /> : v ? (
              <>
                <div className="text-sm font-semibold text-neutral-800 break-words">
                  <span className="font-mono text-brand-600">#{v.number}</span> {v.name}
                </div>
                <span className={`self-start inline-flex items-center gap-1.5 px-2.5 py-1 my-0.5 rounded-full text-2xs font-semibold border ${stateTone}`}>
                  <span className={`w-1.5 h-1.5 rounded-full ${stateDot}`} />{stateText}
                </span>
                <Row label="Found as" value={data.found_as} />
                <Row label="Account group" value={v.account_group} />
                <Row label="Created in SAP" value={day(v.created)} />
              </>
            ) : <div className="text-xs text-warning-dark">{data?.message || "Not available"}</div>}
          </Column>
        )}
        {!isSupplier && (
          <Column title="Contact">
            {wait ? <SkeletonLines lines={4} /> : v ? (
              <>
                <Row label="Phone" value={v.phone} mono />
                <Row label="Mobile" value={v.mobile} mono />
                <Row label="E-mail" value={v.email} />
                <Row label="Address" value={v.address} />
              </>
            ) : none}
          </Column>
        )}
        <Column title="Tax numbers & FBR">
          <Row label="NTN" value={ntn} mono />
          <Row label="CNIC" value={cnic} mono />
          {!isSupplier && <Row label="STRN" value={v?.strn} mono />}
          {taxId ? (
            <>
              <div className="my-0.5">
                {fbrLoading ? <span className="text-2xs text-neutral-400 animate-pulse">Asking FBR…</span>
                  : <FBRVerificationBadge status={fbrInfo?.status || invoice.fbr_verification_status || "not_verified"} source={fbrInfo?.source} />}
              </div>
              <div className="text-2xs text-neutral-500">Checked by {idKind} <span className="font-mono">{taxId}</span> (invoice)</div>
              {atlName && <div className="text-2xs text-neutral-500">ATL name: <span className="text-neutral-700">{atlName}</span></div>}
              {(fbrInfo?.income_tax || fbrInfo?.sales_tax) && [["Income Tax", fbrInfo.income_tax], ["Sales Tax", fbrInfo.sales_tax]].map(([label, s]) => {
                const [text, tone] = ATL[s?.status] || ["Unknown", "text-neutral-600 bg-neutral-50 border-neutral-200"];
                return (
                  <div key={label} className="flex items-center gap-1.5 text-2xs">
                    <span className="text-neutral-500 w-[68px]">{label}:</span>
                    <span className={`text-[11px] font-semibold px-1.5 py-0.5 rounded border ${tone}`}>{text}</span>
                    {s?.note && <span className="text-neutral-400">{s.note}</span>}
                  </div>
                );
              })}
              {!isSupplier && <SrbStatusRow invoiceId={invoice.id} taxId={taxId} canEdit={SRB_EDITORS.includes(currentUser.role)} />}
              {details.length > 0 && (
                <button type="button" onClick={() => setShowFbr((x) => !x)}
                  className="self-start bg-transparent border-none p-0 mt-1 text-2xs font-medium text-brand-600 cursor-pointer hover:underline">
                  {showFbr ? "Hide FBR details ▲" : "FBR details ▼"}
                </button>
              )}
            </>
          ) : <div className="text-2xs text-neutral-400 italic">No NTN / CNIC on the invoice to check.</div>}
        </Column>
        {!isSupplier && (
          <Column title="Bank & payment">
            {wait ? <SkeletonLines lines={5} /> : v ? (
              <>
                {v.banks.length === 0 && <Row label="Bank" />}
                {v.banks.map((b) => (
                  <div key={`${b.name}${b.account}`} className="mb-1">
                    <div className="text-xs font-semibold text-neutral-800">{b.name}</div>
                    <Row label="Account no." value={b.account} mono />
                    <Row label="IBAN" value={b.iban} mono />
                    <Row label="Holder" value={b.holder} />
                  </div>
                ))}
                <div className="border-t border-neutral-100 pt-1.5 flex flex-col gap-1">
                  <Row label="Payment terms" value={terms && `${terms.code}${terms.net_days == null ? "" : terms.net_days ? ` — due after ${terms.net_days} days` : " — due at once"}${terms.from_po ? " (PO)" : ""}`} />
                  <Row label="Due date" value={data.due && `${day(data.due.date)} (${data.due.from} + ${data.due.days} days)`} />
                  <Row label="Reconciliation a/c" value={v.reconciliation_account} mono />
                  <Row label="WHT types" value={v.wht_types.join(", ")} mono />
                  <Button size="xs" variant="secondary" className="self-start mt-1" onClick={() => setShowOpen((x) => !x)}>
                    {showOpen ? "Hide open items ▲" : "Open items ▼"}
                  </Button>
                </div>
              </>
            ) : none}
          </Column>
        )}
      </div>
      {showFbr && details.length > 0 && (
        <div className="mt-4 border border-neutral-100 rounded-md bg-neutral-25 px-4 py-3">
          <div className="text-xs text-neutral-700 font-semibold mb-2">FBR details · {taxId}</div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-x-8 gap-y-1">
            {details.map(([label, value]) => <Row key={label} label={label} value={value} />)}
          </div>
        </div>
      )}
      {showOpen && v && <VendorOpenItems key={`${invoice.id}-${v.number}`} invoice={invoice} />}
      {(v?.problems || []).map((p) => <div key={p} className="mt-3 text-2xs text-warning-dark">{p}</div>)}
    </Card>
  );
}
