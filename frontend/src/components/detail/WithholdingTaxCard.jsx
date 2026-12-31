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
 * listed, all ticked; the user can untick the ones that don't apply to this
 * invoice (Lucky has one code per type), and the rest are then sent as
 * WITHTAXDATA. With every type ticked (= the vendor BP) nothing is sent.
 *
 * Each type also says whether it fits this invoice (goods / service, filer /
 * non-filer); "Use suggestion" opens the ticks filled in that way. Nothing is
 * changed until the user saves.
 *
 * Props: invoice, editable, onChanged(), incomeTax / salesTax (the vendor's ATL
 * statuses the page already read from FBR).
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

export default function WithholdingTaxCard({ invoice, editable = false, onChanged, incomeTax, salesTax }) {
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
      setData(await getInvoiceWHT(invoice.id, { incomeTax, salesTax }));
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not read the vendor's withholding tax.");
    } finally {
      setLoading(false);
    }
  }, [invoice?.id, incomeTax, salesTax]);

  useEffect(() => { if (invoice?.id) load(); }, [load, invoice?.id, invoice?.matched_po_id, invoice?.sap_layout, invoice?.supplier_ntn,
    invoice?.sap_calc_tax, invoice?.sap_tax_code]);      // the sales tax the estimates use

  const bpRows = data?.vendor_wht || [];        // only these may be chosen
  const fmt = (n) => (n == null ? "—" : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));
  const cur = invoice?.currency || "PKR";
  const override = data?.override;
  const rows = override || bpRows;

  // Starts from this invoice's own choice, else every subject type ticked.
  const startEdit = () => {
    setGuided(false);
    setDraft(new Set(
      (override || bpRows).filter((r) => bpRows.some((b) => b.wht_type === r.wht_type)).map((r) => r.wht_type)));
  };
  // Types that don't fit are unticked; of a "pick one" group nothing is ticked, the user chooses.
  const startSuggested = () => {
    setGuided(true);
    setDraft(new Set(bpRows.filter((r) => r.fits !== "no" && !r.pick_one?.length).map((r) => r.wht_type)));
  };
  const fitOf = (type) => bpRows.find((b) => b.wht_type === type);
  const hasSuggestion = bpRows.some((r) => r.fits === "no" || r.pick_one?.length);
  const pickGroups = [...new Map(bpRows.filter((r) => r.pick_one?.length).map((r) => [r.pick_one.join(), r.pick_one])).values()];
  const unpicked = guided && draft ? pickGroups.filter((g) => !g.some((t) => draft.has(t))) : [];
  const kindText = data?.supply_kind === "service" ? "a service" : data?.supply_kind === "goods" ? "goods" : "goods or service: not known";
  const filerText = data?.filer === "filer" ? "a filer" : data?.filer === "nonfiler" ? "a non-filer" : "filer status not clear";
  const allTicked = draft != null && draft.size === bpRows.length;
  // Everything ticked is exactly the vendor BP, so it is saved as "no override".
  const draftItems = () => allTicked ? [] : bpRows.filter((r) => draft.has(r.wht_type))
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
            <Button variant="primary" size="xs" onClick={startSuggested}>Use suggestion</Button>
          )}
          {editable && !draft && bpRows.length > 0 && <Button variant="secondary" size="xs" onClick={startEdit}>Change</Button>}
          {editable && override && !draft && (
            <Button variant="ghost" size="xs" onClick={() => save([])} disabled={saving}>Use vendor BP</Button>
          )}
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
          This invoice is <b>{kindText}</b>; the vendor is <b>{filerText}</b>.
          <span className="text-2xs text-neutral-500"> Suggested from the names of the codes; please confirm.</span>
        </div>
      )}
      {rows.length > 0 && !draft && (
        <table className="w-full border-collapse text-xs">
          <thead>
            <tr className="text-2xs text-neutral-500 uppercase tracking-wider">
              <th className="text-left py-1.5 px-2">Subject</th>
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
                  <input type="checkbox" checked={r.in_bp !== false} disabled readOnly aria-label={`${r.wht_type} subject`} />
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
                  {r.estimate != null && <div className="text-2xs text-neutral-400 font-sans">on {r.base_kind === "sales_tax" ? "sales tax" : "net"}</div>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {draft && (
        <div className="flex flex-col gap-2 text-xs">
          <div className="text-2xs text-neutral-500">The vendor's subject types are ticked. Untick the ones that don't apply to this invoice.</div>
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
          {allTicked && <div className="text-2xs text-neutral-500">All ticked = the vendor BP; nothing is sent to SAP.</div>}
          {draft.size === 0 && <div className="text-2xs text-danger-dark">Tick at least one, or use the vendor BP.</div>}
          <div className="flex justify-end gap-2">
            <Button variant="secondary" size="xs" type="button" onClick={() => setDraft(null)} disabled={saving}>Cancel</Button>
            <Button variant="primary" size="xs" type="button" onClick={() => save(draftItems())} disabled={saving || draft.size === 0 || unpicked.length > 0}>
              {saving ? "Saving…" : "Save"}
            </Button>
          </div>
        </div>
      )}

      {data && !data.message && (
        <div className="mt-2 text-2xs text-neutral-500">
          {override
            ? "Changed for this invoice — sent to SAP (WITHTAXDATA) when parking."
            : "Vendor BP — nothing is sent; SAP decides from the vendor's BP when parking."}
          {" "}Only types the vendor is subject to{data.not_subject?.length ? ` (${data.not_subject.length} others hidden)` : ""}.
          {" "}Estimates per type on net {fmt(data.base)} or sales tax {fmt(data.sales_tax)}: not all may apply, SAP calculates the actual amount.
          {!editable && <span className="ml-1">(Locked — the invoice is in SAP.)</span>}
        </div>
      )}
    </Card>
  );
}
