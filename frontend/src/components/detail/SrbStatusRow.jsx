import { useEffect, useState } from "react";
import Button from "../common/Button";
import { getSrbStatus, setSrbStatus } from "../../services/fbrService";

const SRB_SEARCH_URL = "https://e.srb.gos.pk/registration/onlinesearchtaxpayer.aspx";
const CHOICES = [["active", "Active"], ["inactive", "Inactive"], ["not_registered", "Not found"]];
const TONE = {
  active: "text-success-dark bg-success-bg border-success-base",
  inactive: "text-danger-dark bg-danger-bg border-danger-base",
  not_registered: "text-danger-dark bg-danger-bg border-danger-base",
};

/** The browser's clipboard API only works on https / localhost; the LAN address is neither. */
function copyText(text) {
  const box = document.createElement("textarea");
  box.value = text;
  box.style.position = "fixed";
  box.style.opacity = "0";
  document.body.appendChild(box);
  box.select();
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    box.remove();
  }
}

/**
 * SRB (Sindh) status of the vendor: the user searches on SRB's own page and
 * records the answer once; it then shows on all invoices of that vendor.
 * Props: invoiceId, taxId (reload when it is corrected), canEdit.
 */
export default function SrbStatusRow({ invoiceId, taxId, canEdit }) {
  const [srb, setSrb] = useState(null);
  const [asking, setAsking] = useState(false);
  const [copied, setCopied] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    let live = true;
    getSrbStatus(invoiceId)
      .then((d) => { if (live) { setSrb(d); setAsking(false); setError(null); } })
      .catch(() => { if (live) setSrb(null); });
    return () => { live = false; };
  }, [invoiceId, taxId]);

  if (!srb?.tax_id) return null;

  const openSrb = () => {
    setCopied(copyText(srb.tax_id));
    setAsking(true);
    setError(null);
    window.open(SRB_SEARCH_URL, "_blank", "noopener,noreferrer");
  };
  const save = async (status) => {
    setSaving(true);
    setError(null);
    try {
      setSrb(await setSrbStatus(invoiceId, status));
      setAsking(false);
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "The status could not be saved.");
    } finally {
      setSaving(false);
    }
  };

  const label = CHOICES.find(([k]) => k === srb.status)?.[1] || "Not checked";
  return (
    <div className="flex flex-col gap-1.5 text-2xs mt-1">
      <div className="flex items-center gap-1.5 flex-wrap">
        <span className="text-neutral-500 w-[68px]" title="Sindh Revenue Board: sales tax on services in Sindh">SRB (Sindh):</span>
        <span className={`inline-flex items-center text-[11px] font-semibold px-1.5 py-0.5 rounded border ${TONE[srb.status] || "text-neutral-600 bg-neutral-50 border-neutral-200"}`}>{label}</span>
        {srb.checked_at && (
          <span className={srb.stale ? "text-warning-dark" : "text-neutral-400"}>
            {new Date(srb.checked_at).toLocaleDateString("en-GB")} · {srb.checked_by}{srb.stale ? " · over 30 days old, check again" : ""}
          </span>
        )}
        {canEdit && !asking && (
          <Button variant="ghost" size="xs" onClick={openSrb}>{srb.status ? "Check again" : "Check on SRB"} ↗</Button>
        )}
      </div>
      {asking && (
        <div className="border border-info-base bg-info-bg text-info-dark rounded-md px-3 py-2 max-w-[520px] flex flex-col gap-1.5">
          <div>
            1. On the SRB page choose <b>{srb.id_type === "CNIC" ? "CNIC" : "SNTN"}</b>, {copied ? "paste" : "type"}{" "}
            <b className="font-mono">{srb.tax_id}</b>{copied ? " (copied)" : ""}
            {srb.id_type === "CNIC" ? "" : ", type the last digit"} and press Search.
          </div>
          <div>2. What does <b>ATL Status</b> say there?</div>
          <div className="flex items-center gap-1.5 flex-wrap">
            {CHOICES.map(([k, text]) => (
              <Button key={k} variant="secondary" size="xs" disabled={saving} onClick={() => save(k)}>{text}</Button>
            ))}
            <Button variant="ghost" size="xs" disabled={saving} onClick={() => setAsking(false)}>Cancel</Button>
          </div>
        </div>
      )}
      {error && <div className="text-danger-dark">{error}</div>}
    </div>
  );
}
