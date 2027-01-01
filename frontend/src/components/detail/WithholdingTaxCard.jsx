import { useCallback, useEffect, useState } from "react";
import Card from "../common/Card";
import Button from "../common/Button";
import { getInvoiceWHT } from "../../services/sapService";
import { setInvoiceWHT } from "../../services/invoiceService";
import { SkeletonTable } from "../common/Skeleton";

/**
 * Lucky Cement (observation G) — withholding tax.
 *
 * Shows the vendor's WHT types/codes from its BP in SAP (LFBW, rate from
 * T059Z) with an estimate per type. Only the types the vendor is subject to are
 * listed. The user ticks what applies to this invoice (or nothing: "none
 * applies"); the ticked ones are sent as WITHTAXDATA. SAP withholds nothing that
 * is not sent (seen on AUP), so parking waits for this choice.
 *
 * Each type also says whether it fits this invoice (goods / service, filer /
 * non-filer); "Use suggestion" opens the ticks filled in that way. Nothing is
 * changed until the user saves.
 *
 * Props: invoice, editable, onChanged(), incomeTax / salesTax (the vendor's ATL
 * statuses the page already read from FBR), category (FBR's taxpayer category: company or individual).
 */
const FITS = {
  yes: { label: "Applies", cls: "bg-success-bg text-success-dark" },
  no: { label: "Does not apply", cls: "bg-neutral-100 text-neutral-500" },
  unsure: { label: "You decide", cls: "bg-warning-bg text-warning-dark" },
};

function Fits({ row }) {
  const f = FITS[row?.fits];
  if (!f) return null;
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      <span className={`px-1.5 py-0.5 rounded text-2xs font-semibold whitespace-nowrap ${f.cls}`}>{f.label}</span>
      <span className="text-2xs text-neutral-500">{row.why}</span>
    </span>
  );
}

export default function WithholdingTaxCard({ invoice, editable = false, onChanged, incomeTax, salesTax, category }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [draft, setDraft] = useState(null);     // Set of ticked WHT types while editing
  const [guided, setGuided] = useState(false);  // the draft started from the suggestion
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(await getInvoiceWHT(invoice.id, { incomeTax, salesTax, category }));
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not read the vendor's withholding tax.");
    } finally {
      setLoading(false);
    }
  }, [invoice?.id, incomeTax, salesTax, category]);

  useEffect(() => { if (invoice?.id) load(); }, [load, invoice?.id, invoice?.matched_po_id, invoice?.sap_layout, invoice?.supplier_ntn,
    invoice?.sap_calc_tax, invoice?.sap_tax_code]);      // the sales tax the estimates use

  const bpRows = data?.vendor_wht || [];        // only these may be chosen
  const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));
  const cur = invoice?.currency || "PKR";
  const override = data?.override;
  const chosen = override != null;              // [] = the user said none applies
  const rows = override?.length ? override : bpRows;

  // Starts from this invoice's own choice, else nothing ticked.
  const startEdit = () => {
    setGuided(false);
    setDraft(new Set(
      (override || []).filter((r) => bpRows.some((b) => b.wht_type === r.wht_type)).map((r) => r.wht_type)));
  };
  // Only what surely applies is ticked; "You decide" and "pick one" are the user's.
  const startSuggested = () => {
    setGuided(true);
    setDraft(new Set(bpRows.filter((r) => r.fits === "yes" && !r.pick_one?.length).map((r) => r.wht_type)));
  };
  const fitOf = (type) => bpRows.find((b) => b.wht_type === type);
  const hasSuggestion = bpRows.some((r) => ["yes", "no"].includes(r.fits) || r.pick_one?.length);
  const pickGroups = [...new Map(bpRows.filter((r) => r.pick_one?.length).map((r) => [r.pick_one.join(), r.pick_one])).values()];
  const unpicked = guided && draft ? pickGroups.filter((g) => !g.some((t) => draft.has(t))) : [];
  const kindText = data?.supply_kind === "service" ? "a service" : data?.supply_kind === "goods" ? "goods" : "goods or service: not known";
  const filerText = data?.filer === "filer" ? "active for income tax" : data?.filer === "nonfiler" ? "not active for income tax (higher rate)" : "not checked for income tax: FBR did not answer";
  const partyText = data?.party === "company" ? "a company, " : data?.party === "individual" ? "an individual / AOP, " : "";
  const draftItems = () => bpRows.filter((r) => draft.has(r.wht_type))
    .map((r) => ({ wht_type: r.wht_type, wht_code: r.wht_code || r.wht_type }));
  const save = async (items) => {
    setSaving(true);
    setError(null);
    try {
      await setInvoiceWHT(invoice.id, items);
      setDraft(null);
      await load();
      onChanged?.();
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not save the withholding tax.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card
      title="Withholding Tax"
      subtitle={data?.vendor_number
        ? `Vendor ${data.vendor_number} · company code ${data.company_code} · from the vendor's BP in SAP`
        : "From the vendor's BP in SAP"}
      action={
        <div className="flex items-center gap-2">
          {editable && !draft && hasSuggestion && (
            <Button variant={chosen ? "secondary" : "primary"} size="xs" onClick={startSuggested}>Use suggestion</Button>
          )}
          {editable && !draft && bpRows.length > 0 && <Button variant="secondary" size="xs" onClick={startEdit}>{chosen ? "Change" : "Choose"}</Button>}
          <Button variant="ghost" size="xs" onClick={load} disabled={loading}>{loading ? "Loading…" : "Refresh"}</Button>
        </div>
      }
    >
      {error && <div className="mb-3 bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-2xs text-danger-dark">{error}</div>}
      {data?.message && <div className="text-2xs text-neutral-500">{data.message}</div>}
      {loading && !data && <SkeletonTable rows={3} cols={4} />}
      {!loading && data && !data.message && rows.length === 0 && (
        <div className="text-2xs text-neutral-500">The vendor is not subject to any withholding tax type in SAP.</div>
      )}

      {bpRows.length > 0 && data?.supply_kind !== undefined && (
        <div className="mb-2 text-xs text-neutral-700">
          This invoice is <b>{kindText}</b>; the vendor is <b>{partyText}{filerText}</b>.
          <span className="text-2xs text-neutral-500"> Suggested from the names of the codes; please confirm.</span>
        </div>
      )}
      {data?.missing_code && (
        <div className="mb-2 bg-danger-bg border border-danger-base rounded-md px-3 py-2 text-xs text-danger-dark">{data.missing_code}</div>
      )}
      {editable && !draft && !chosen && bpRows.length > 0 && (
        <div className="mb-2 bg-warning-bg border border-warning-base rounded-md px-3 py-2 text-xs text-warning-dark">
          <b>Choose what applies to this invoice.</b> SAP deducts only what you tick, and the invoice can't be parked until you choose.
        </div>
      )}
      {!draft && chosen && override.length === 0 && bpRows.length > 0 && (
        <div className="mb-2 text-xs text-neutral-700"><b>None applies</b> to this invoice: no withholding tax will be deducted.</div>
      )}
      {rows.length > 0 && !draft && (
        <table className="w-full border-collapse text-xs">
          <thead>
            <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
              <th className="text-left py-1.5 px-2">Deduct</th>
              <th className="text-left py-1.5 px-2">WHT type</th>
              <th className="text-left py-1.5 px-2">WHT code</th>
              <th className="text-left py-1.5 px-2">Description</th>
              <th className="text-right py-1.5 px-2">Rate</th>
              <th className="text-right py-1.5 px-2">Est. WHT ({cur})</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={`${r.wht_type}/${r.wht_code}`} className="border-t border-neutral-100">
                <td className="py-1.5 px-2">
                  <input type="checkbox" checked={!!override?.length && r.in_bp !== false} disabled readOnly aria-label={`${r.wht_type} deducted`} />
                </td>
                <td className="py-1.5 px-2 font-mono">{r.wht_type}</td>
                <td className="py-1.5 px-2 font-mono">{r.wht_code || "—"}</td>
                <td className="py-1.5 px-2">
                  {r.name || "—"}
                  <div><Fits row={fitOf(r.wht_type)} /></div>
                  {r.in_bp === false && <span className="ml-1 text-danger-dark">(vendor not subject to it — SAP parking is blocked)</span>}
                </td>
                <td className="py-1.5 px-2 text-right">{r.rate == null ? "—" : `${fmt(r.rate)}%`}</td>
                <td className="py-1.5 px-2 text-right font-mono">
                  {fmt(r.estimate)}
                  {r.estimate != null && <div className="text-2xs text-neutral-400 font-sans">on {{ sales_tax: "sales tax", gross: "total with tax" }[r.base_kind] || "net"}</div>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {draft && (
        <div className="flex flex-col gap-2 text-xs">
          <div className="text-2xs text-neutral-500">Tick what applies to this invoice. Leave everything unticked if none applies.</div>
          {unpicked.map((g) => (
            <div key={g.join()} className="bg-warning-bg border border-warning-base rounded-md px-3 py-2 text-2xs text-warning-dark">
              Tick one of {g.join(" or ")}: only one of them applies. Ask FI if you are not sure.
            </div>
          ))}
          {bpRows.map((r) => (
            <label key={r.wht_type} className="flex items-center gap-2 cursor-pointer">
              <input
                type="checkbox"
                checked={draft.has(r.wht_type)}
                onChange={() => {
                  const next = new Set(draft);
                  if (next.has(r.wht_type)) next.delete(r.wht_type);
                  else {
                    if (guided) (r.pick_one || []).forEach((t) => next.delete(t));
                    next.add(r.wht_type);
                  }
                  setDraft(next);
                }}
              />
              <span className="font-mono w-8">{r.wht_type}</span>
              <span>{r.name || "—"}{r.rate == null ? "" : ` · ${fmt(r.rate)}%`}</span>
              <Fits row={r} />
            </label>
          ))}
          <div className="flex justify-end gap-2">
            <Button variant="secondary" size="xs" type="button" onClick={() => setDraft(null)} disabled={saving}>Cancel</Button>
            <Button variant="primary" size="xs" type="button" onClick={() => save(draftItems())} disabled={saving || unpicked.length > 0}>
              {saving ? "Saving…" : draft.size === 0 ? "Save: none applies" : "Save"}
            </Button>
          </div>
        </div>
      )}

      {data && !data.message && (
        <div className="mt-2 text-2xs text-neutral-500">
          Only types the vendor is subject to{data.not_subject?.length ? ` (${data.not_subject.length} others hidden)` : ""}.
          {" "}Estimates are on the total with tax {fmt(data.gross)} or the sales tax {fmt(data.sales_tax)}; SAP calculates the actual amount.
          {!editable && <span className="ml-1">(Locked — the invoice is in SAP.)</span>}
        </div>
      )}
    </Card>
  );
}
