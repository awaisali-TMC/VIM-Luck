import { useState, useEffect, useCallback, useRef } from "react";
import {
  triggerPOMatch,
  getInvoiceMatches,
  autoSuggestPO,
  deleteMatchResult,
  addExtraPO,
  removeExtraPO,
} from "../../services/purchaseOrderService";
import { syncSAPGRN, lookupSAPReference, getOpenGRs } from "../../services/sapService";
import { setParkingGRs } from "../../services/invoiceService";

// MIR7 "Reference document category". 1, 2 and 4 work in VIM; the rest are shown
// as in SAP but not available yet.
const REFERENCE_CATEGORIES = [
  { value: "po", label: "1 Purchase Order/Scheduling Agreement" },
  { value: "delivery_note", label: "2 Delivery Note", placeholder: "Delivery note number (e.g. DN-2026-00417)" },
  { value: "bill_of_lading", label: "3 Bill of Lading", disabled: true },
  { value: "service_entry_sheet", label: "4 Service Entry Sheet", placeholder: "Entry sheet number (e.g. 1000009001)" },
  { value: "supplier", label: "5 Supplier", disabled: true },
  { value: "ses_lean", label: "6 Service Entry Sheet - Lean Services", disabled: true },
  { value: "tsa", label: "7 Transportation Service Agent", disabled: true },
  { value: "exchange", label: "9 Exchange Agreement (IS-Oil Only)", disabled: true },
];
import POSearchBox from "./POSearchBox";
import SAPGRNFetch from "./SAPGRNFetch";
import Card from "../common/Card";
import Badge from "../common/Badge";
import Button from "../common/Button";

const num = (n) => (n == null ? "" : Number(n).toLocaleString(undefined, { maximumFractionDigits: 2 }));

/**
 * A match line in plain sentences: quantity, price and goods receipt, each with a
 * tone (ok / info / bad). Billing LESS than the PO line is normal (part of the PO)
 * and is said so, not shown as a red difference.
 */
function lineFindings(lm, matchType) {
  const out = [];
  if (lm.po_line_item_id == null) return [{ tone: "bad", text: "No PO line found for this invoice line." }];
  if (lm.invoice_line_item_id == null) return [{ tone: "info", text: "This PO line is not billed on this invoice." }];
  const iq = lm.invoice_line_qty, pq = lm.po_line_qty;
  if (iq != null && pq != null) {
    if (lm.quantity_match) out.push({ tone: "ok", text: `Quantity ${num(iq)} — same as the PO.` });
    else if (iq < pq) out.push({ tone: "info", text: `Bills ${num(iq)} of the ${num(pq)} on the PO — part of the PO, the rest can come on later invoices.` });
    else out.push({ tone: "bad", text: `Bills ${num(iq)}, but the PO has only ${num(pq)} — more than ordered.` });
  }
  const ip = lm.invoice_line_price, pp = lm.po_line_price;
  if (ip != null && pp != null) {
    const pct = lm.price_diff_pct != null ? ` (${Math.abs(lm.price_diff_pct).toFixed(1)}%)` : "";
    if (lm.price_match) out.push({ tone: "ok", text: `Price ${num(ip)} — same as the PO.` });
    else out.push({ tone: "bad", text: `Price ${num(ip)} is ${ip > pp ? "above" : "below"} the PO price ${num(pp)}${pct}.` });
  }
  if (matchType === "3-way") {
    const rec = (lm.grn_received_qty || 0) + (lm.ses_completed_qty || 0);
    const what = lm.ses_completed_qty != null ? "confirmed by entry sheet" : "received (GRN)";
    if (lm.grn_received_qty == null && lm.ses_completed_qty == null) out.push({ tone: "bad", text: "Nothing received in SAP yet for this PO line." });
    else if (iq != null && iq > rec * 1.0001) out.push({ tone: "bad", text: `Only ${num(rec)} ${what} — the invoice bills more than that.` });
    else out.push({ tone: "ok", text: `${num(rec)} ${what} — covers what is billed.` });
  }
  return out;
}

/** One word for a line: Matches / Part of PO / Check / No PO line / Not billed. */
function lineVerdict(lm, matchType) {
  if (lm.po_line_item_id == null) return { label: "No PO line", cls: "bg-danger-bg text-danger-dark" };
  if (lm.invoice_line_item_id == null) return { label: "Not billed", cls: "bg-neutral-100 text-neutral-600" };
  if (lineFindings(lm, matchType).some((f) => f.tone === "bad")) return { label: "Check", cls: "bg-danger-bg text-danger-dark" };
  if (lm.match_status === "full_match") return { label: "Matches", cls: "bg-success-bg text-success-dark" };
  return { label: "Part of PO", cls: "bg-success-bg text-success-dark" };
}

/** The whole result in one word; null = keep the engine's badge and score. */
function resultVerdict(result) {
  const lines = (result.line_matches || []).filter((lm) => lm.invoice_line_item_id != null);
  if (!lines.length || !["full_match", "partial_match"].includes(result.match_status)) return null;
  const v = lines.map((lm) => lineVerdict(lm, result.match_type).label);
  if (v.every((x) => x === "Matches")) return { label: "Matches", cls: "bg-success-bg text-success-dark" };
  if (v.every((x) => x === "Matches" || x === "Part of PO")) return { label: "Part of PO", cls: "bg-success-bg text-success-dark" };
  return null;
}

/** The engine's numbers, labelled, instead of its "Desc: … OVER" text. */
function technicalRows(lm, matchType) {
  const rows = [];
  const m = /name~([\d.]+), match score ([\d.]+)/.exec(lm.reasoning || "");
  if (m) rows.push(["Name similarity", `${Math.round(m[1] * 100)}% (whole line ${Math.round(m[2] * 100)}%)`]);
  const pct = (p) => (p == null ? "" : ` · difference ${p > 0 ? "+" : ""}${Number(p).toFixed(1)}%`);
  if (lm.invoice_line_qty != null && lm.po_line_qty != null)
    rows.push(["Quantity", `invoice ${num(lm.invoice_line_qty)} · PO ${num(lm.po_line_qty)}${pct(lm.quantity_diff_pct)}`]);
  if (lm.invoice_line_price != null && lm.po_line_price != null)
    rows.push(["Unit price", `invoice ${num(lm.invoice_line_price)} · PO ${num(lm.po_line_price)}${pct(lm.price_diff_pct)}`]);
  if (matchType === "3-way") {
    if (lm.grn_received_qty != null) rows.push(["Received (GRN)", num(lm.grn_received_qty)]);
    if (lm.ses_completed_qty != null) rows.push(["Entry sheet (SES)", num(lm.ses_completed_qty)]);
    if (lm.grn_received_qty == null && lm.ses_completed_qty == null) rows.push(["Received in SAP", "nothing yet"]);
  }
  if (!rows.length && lm.reasoning) rows.push(["Note", lm.reasoning]);
  return rows;
}

const TONE = { ok: "text-success-dark", info: "text-neutral-600", bad: "text-danger-dark" };
const MARK = { ok: "\u2713", info: "\u2022", bad: "\u2717" };

export default function POMatchSection({ invoiceId, poReference, matchedPoId = null, extraPoIds = [], onMatched, readOnly = false }) {
  const [selectedPO, setSelectedPO] = useState(null);
  const [matchType, setMatchType] = useState("2-way");
  const [matching, setMatching] = useState(false);
  const [matchResults, setMatchResults] = useState([]);
  const [loadingResults, setLoadingResults] = useState(false);
  const [suggestions, setSuggestions] = useState([]);
  const [, setLoadingSuggestions] = useState(false);
  const [error, setError] = useState(null);
  const [warning, setWarning] = useState(null);
  const [expandedResult, setExpandedResult] = useState(null);
  const [techOpen, setTechOpen] = useState({});   // result id -> technical details shown
  const [grnQuery, setGrnQuery] = useState("");   // text in the GRN field (for enabling Run)
  const grnRef = useRef(null);                      // imperative handle on SAPGRNFetch
  const [refCategory, setRefCategory] = useState("po");
  const [refNumber, setRefNumber] = useState("");
  const [refBusy, setRefBusy] = useState(false);
  const [refInfo, setRefInfo] = useState(null);
  // One invoice, several POs (client 2026-11-27): the goods receipts ticked across
  // them decide how much of each line goes on which PO.
  const [addingPO, setAddingPO] = useState(false);
  const [extraPO, setExtraPO] = useState(null);
  const [extraBusy, setExtraBusy] = useState(false);

  // Load existing match results
  const loadMatches = useCallback(async () => {
    if (!invoiceId) return;
    setLoadingResults(true);
    try {
      const results = await getInvoiceMatches(invoiceId);
      setMatchResults(results || []);
      if (results?.length > 0) {
        setExpandedResult(results[0].id);
      }
    } catch {
      // ignore
    } finally {
      setLoadingResults(false);
    }
  }, [invoiceId]);

  useEffect(() => {
    loadMatches();
  }, [loadMatches]);

  // Auto-suggest on load if poReference exists
  useEffect(() => {
    if (!poReference || !invoiceId) return;
    setLoadingSuggestions(true);
    autoSuggestPO(invoiceId)
      .then((data) => setSuggestions(data || []))
      .catch(() => {})
      .finally(() => setLoadingSuggestions(false));
  }, [invoiceId, poReference]);

  const handleRunMatch = useCallback(async (poOverride) => {
    const po = poOverride || selectedPO;
    if (!po) {
      setError("Please select a Purchase Order first.");
      return;
    }
    setMatching(true);
    setError(null);
    setWarning(null);
    try {
      // For 3-way, make sure the PO's goods receipts are imported from SAP first.
      // Otherwise the engine sees received=0 and every line fails the 3-way check
      // (the GRN/SES column stays empty). Best-effort: if there are no GRNs in SAP
      // or the sync fails, proceed and let the match reflect received=0.
      if (matchType === "3-way" && po.po_number) {
        try {
          const grnRes = await syncSAPGRN(po.po_number);
          if ((grnRes?.total_in_sap ?? 0) === 0) {
            setWarning(
              `No goods receipts found in SAP for PO ${po.po_number}. ` +
              `A 3-way match needs a goods receipt, so it can't pass — switch to 2-Way, ` +
              `or run again once the GR is posted in SAP.`
            );
          }
        } catch {
          /* no GRNs in SAP / sync failed — continue with whatever is local */
        }
      }
      await triggerPOMatch(invoiceId, po.id, matchType);
      await loadMatches();
      onMatched?.();  // tell the page to refetch the invoice (matched_po_id is now set)
      return true;
    } catch (err) {
      setError(err.response?.data?.detail || err.message || "Matching failed");
      return false;
    } finally {
      setMatching(false);
    }
  }, [invoiceId, selectedPO, matchType, loadMatches, onMatched]);

  // Single-button flow: for 3-way, resolve/select the PO typed in the GRN field
  // and load its GRNs, then run the match — fetch and match in one click.
  const handleFetchAndMatch = useCallback(async () => {
    let po = selectedPO;
    if (matchType === "3-way" && grnRef.current) {
      try {
        const resolved = await grnRef.current.resolveAndFetch();
        if (resolved) po = resolved;
      } catch { /* fall back to selectedPO */ }
    }
    if (!po) {
      setError("Enter or select a Purchase Order first.");
      return;
    }
    await handleRunMatch(po);
  }, [selectedPO, matchType, handleRunMatch]);

  // MIR7 reference category 2 / 4: find the PO and GRs behind a delivery note or
  // entry sheet, match the invoice to that PO and tick those GRs for parking.
  const handleFindByReference = useCallback(async () => {
    const num = refNumber.trim();
    if (!num) { setError("Enter the reference number."); return; }
    setRefBusy(true);
    setError(null);
    setWarning(null);
    setRefInfo(null);
    try {
      const found = await lookupSAPReference(refCategory, num);
      const po = { id: found.po_id, po_number: found.po_number, vendor_name: found.vendor_name,
                   total_amount: found.total_amount, currency: found.currency || "PKR" };
      setSelectedPO(po);
      const matched = await handleRunMatch(po);
      if (!matched) return;
      // Tick only the GR lines of PO items this invoice bills: one delivery note
      // can cover PO items that another invoice bills.
      let keys = found.gr_keys || [];
      let skipped = 0;
      try {
        const og = await getOpenGRs(invoiceId);
        const billed = new Set(Object.keys(og?.billed || {}).map(Number));
        if (billed.size) {
          const kept = (found.grs || []).filter((g) => billed.has(g.po_item)).map((g) => g.gr_key);
          skipped = keys.length - kept.length;
          keys = kept;
        }
      } catch { /* keep every GR of the reference */ }
      if (keys.length) {
        try {
          await setParkingGRs(invoiceId, keys);
        } catch (err) {
          const d = err.response?.data?.detail;
          setWarning(`Matched to PO ${found.po_number}, but its GRs could not be ticked: ${typeof d === "string" ? d : "see the Goods Receipts card."}`);
        }
      }
      setRefInfo(`PO ${found.po_number} · ${keys.length} goods receipt(s) of ${num} ticked for parking` +
        (skipped ? ` (${skipped} for PO items this invoice does not bill left unticked).` : "."));
      onMatched?.();
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Reference lookup failed.");
    } finally {
      setRefBusy(false);
    }
  }, [refCategory, refNumber, invoiceId, handleRunMatch, onMatched]);

  const refOption = REFERENCE_CATEGORIES.find((c) => c.value === refCategory);

  const invoicePOs = [matchedPoId, ...extraPoIds].filter(Boolean);
  const poNumberOf = (id) => matchResults.find((r) => r.po_id === id)?.po_number || `#${id}`;

  const handleAddPO = useCallback(async () => {
    if (!extraPO) return;
    setExtraBusy(true);
    setError(null);
    try {
      await addExtraPO(invoiceId, extraPO.id, matchType);
      setExtraPO(null);
      setAddingPO(false);
      await loadMatches();
      onMatched?.();
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not add the PO.");
    } finally {
      setExtraBusy(false);
    }
  }, [extraPO, invoiceId, matchType, loadMatches, onMatched]);

  const handleRemovePO = useCallback(async (poId) => {
    setExtraBusy(true);
    setError(null);
    try {
      await removeExtraPO(invoiceId, poId);
      await loadMatches();
      onMatched?.();
    } catch (err) {
      const d = err.response?.data?.detail;
      setError(typeof d === "string" ? d : "Could not remove the PO.");
    } finally {
      setExtraBusy(false);
    }
  }, [invoiceId, loadMatches, onMatched]);

  const handleDeleteResult = useCallback(async (matchId) => {
    try {
      await deleteMatchResult(matchId);
      setMatchResults((prev) => prev.filter((r) => r.id !== matchId));
    } catch {
      // ignore
    }
  }, []);

  const handleSuggestionSelect = (suggestion) => {
    setSelectedPO({
      id: suggestion.po_id,
      po_number: suggestion.po_number,
      vendor_name: suggestion.vendor_name,
      total_amount: suggestion.total_amount,
      currency: "PKR",
    });
  };

  return (
    <div className="flex flex-col gap-5">
      {/* Match Trigger Section — hidden for read-only (reviewer) users */}
      {!readOnly && (
      <Card title="PO Matching" overflowVisible>
        <div className="flex flex-col gap-4">
          {/* Auto-suggestions */}
          {suggestions.length > 0 && (
            <div>
              <div className="text-2xs font-semibold text-neutral-500 uppercase mb-2">Suggested Purchase Orders</div>
              <div className="flex flex-col gap-1.5">
                {suggestions.map((s) => (
                  <button
                    key={s.po_id}
                    onClick={() => handleSuggestionSelect(s)}
                    className={`flex items-center justify-between px-3 py-2 rounded-base border text-xs cursor-pointer transition-colors ${
                      selectedPO?.id === s.po_id
                        ? "border-brand-400 bg-brand-50 text-brand-700"
                        : "border-neutral-200 bg-neutral-0 hover:bg-neutral-25 text-neutral-700"
                    }`}
                  >
                    <div className="flex items-center gap-3">
                      <span className="font-semibold">{s.po_number}</span>
                      <span className="text-neutral-500">{s.vendor_name}</span>
                      <span className={`text-2xs font-semibold px-1.5 py-0.5 rounded-full ${
                        s.confidence >= 0.9 ? "bg-success-bg text-success-dark" :
                        s.confidence >= 0.6 ? "bg-warning-bg text-warning-dark" :
                        "bg-neutral-50 text-neutral-500"
                      }`}>
                        {Math.round(s.confidence * 100)}% match
                      </span>
                    </div>
                    <span className="font-mono text-neutral-600">
                      PKR {s.total_amount != null ? Number(s.total_amount).toLocaleString() : ""}
                    </span>
                  </button>
                ))}
              </div>
            </div>
          )}

          {/* MIR7 reference document category (client: "a pillar of MIR7") */}
          <div>
            <div className="text-2xs font-semibold text-neutral-500 uppercase mb-1">Reference document</div>
            <select
              value={refCategory}
              onChange={(e) => { setRefCategory(e.target.value); setRefInfo(null); }}
              className="w-full max-w-md bg-neutral-0 border border-neutral-200 rounded-base px-2.5 py-1.5 text-xs outline-none focus:border-brand-400"
            >
              {REFERENCE_CATEGORIES.map((c) => (
                <option key={c.value} value={c.value} disabled={c.disabled}>
                  {c.label}{c.disabled ? " — not available yet" : ""}
                </option>
              ))}
            </select>
            {refCategory !== "po" && (
              <div className="mt-2 flex items-center gap-2 max-w-xl">
                <input
                  type="text"
                  value={refNumber}
                  onChange={(e) => setRefNumber(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter") handleFindByReference(); }}
                  placeholder={refOption?.placeholder || "Reference number"}
                  className="flex-1 bg-neutral-0 border border-neutral-200 rounded-base px-2.5 py-1.5 text-xs outline-none focus:border-brand-400"
                />
                <Button size="sm" onClick={handleFindByReference} disabled={refBusy || matching || !refNumber.trim()}>
                  {refBusy ? "Finding…" : "Find & Match"}
                </Button>
              </div>
            )}
            {refInfo && (
              <div className="mt-2 text-2xs text-success-dark bg-success-bg border border-success-base rounded-base px-3 py-1.5">{refInfo}</div>
            )}
          </div>

          {/* Manual PO Search */}
          {refCategory === "po" && (
          <div>
            <div className="text-2xs font-semibold text-neutral-500 uppercase mb-1">
              {suggestions.length > 0 ? "Or search manually" : "Select Purchase Order"}
            </div>
            <POSearchBox onSelect={(po) => setSelectedPO(po)} />
            {selectedPO && (
              <div className="mt-2 flex items-center gap-2 text-xs text-brand-700 bg-brand-50 border border-brand-200 rounded-base px-3 py-2">
                <span className="font-semibold">Selected:</span>
                <span>{selectedPO.po_number}</span>
                <span className="text-neutral-500">{selectedPO.vendor_name}</span>
                <button
                  onClick={() => setSelectedPO(null)}
                  className="ml-auto text-neutral-400 hover:text-danger-dark bg-transparent border-none cursor-pointer"
                >
                  &#x2715;
                </button>
              </div>
            )}
          </div>
          )}

          {/* Match Type Toggle */}
          <div className="flex items-center gap-4">
            <div className="text-2xs font-semibold text-neutral-500 uppercase">Match Type:</div>
            <div className="flex gap-2">
              <button
                onClick={() => setMatchType("2-way")}
                className={`px-3 py-1.5 rounded-base text-2xs font-semibold border cursor-pointer transition-colors ${
                  matchType === "2-way"
                    ? "bg-brand-600 text-white border-brand-600"
                    : "bg-neutral-0 text-neutral-600 border-neutral-200 hover:bg-neutral-50"
                }`}
              >
                2-Way (PO vs Invoice)
              </button>
              <button
                onClick={() => setMatchType("3-way")}
                className={`px-3 py-1.5 rounded-base text-2xs font-semibold border cursor-pointer transition-colors ${
                  matchType === "3-way"
                    ? "bg-brand-600 text-white border-brand-600"
                    : "bg-neutral-0 text-neutral-600 border-neutral-200 hover:bg-neutral-50"
                }`}
              >
                3-Way (PO + GRN/SES vs Invoice)
              </button>
            </div>
          </div>

          {/* 3-way needs goods receipts — fetch them live from SAP. The field
              has the same PO type-ahead as the search above and keeps whatever
              PO the user types. "Run 3-Way Match" imports GRNs for the selected
              PO automatically. */}
          {matchType === "3-way" && (
            <div className="pt-1">
              <div className="text-2xs font-semibold text-neutral-500 uppercase mb-2">
                Goods Receipts (GRN) — fetch from SAP
              </div>
              <SAPGRNFetch
                ref={grnRef}
                defaultPoNumber={selectedPO?.po_number || poReference || ""}
                onPoSelected={(po) => setSelectedPO(po)}
                onQueryChange={setGrnQuery}
              />
            </div>
          )}

          {/* POs on this invoice: the first one, and any further ones */}
          {matchedPoId && (
            <div className="border-t border-neutral-100 pt-3">
              <div className="text-2xs font-semibold text-neutral-500 uppercase mb-1.5">POs on this invoice</div>
              <div className="flex flex-wrap items-center gap-2">
                {invoicePOs.map((id, i) => (
                  <span key={id} className="inline-flex items-center gap-1.5 text-xs bg-brand-50 border border-brand-200 text-brand-700 rounded-full px-2.5 py-1">
                    <span className="font-semibold">{poNumberOf(id)}</span>
                    {i === 0 && <span className="text-2xs text-neutral-500">first</span>}
                    {i > 0 && (
                      <button type="button" onClick={() => handleRemovePO(id)} disabled={extraBusy}
                        className="text-neutral-400 hover:text-danger-dark bg-transparent border-none cursor-pointer" title="Take this PO off the invoice">
                        &#x2715;
                      </button>
                    )}
                  </span>
                ))}
                {!addingPO && (
                  <Button size="xs" variant="secondary" onClick={() => setAddingPO(true)}>+ Add another PO</Button>
                )}
              </div>
              {invoicePOs.length > 1 && (
                <div className="mt-1.5 text-2xs text-neutral-500">
                  Tick the goods receipts of each PO in the Goods Receipts card: they decide how much of each line goes on which PO.
                  One SAP document, goods only.
                </div>
              )}
              {addingPO && (
                <div className="mt-2 max-w-xl">
                  <POSearchBox onSelect={(po) => setExtraPO(po)} />
                  <div className="mt-2 flex items-center gap-2">
                    {extraPO && <span className="text-xs text-brand-700">{extraPO.po_number} <span className="text-neutral-500">{extraPO.vendor_name}</span></span>}
                    <Button size="xs" onClick={handleAddPO} disabled={!extraPO || extraBusy}>{extraBusy ? "Adding…" : "Add and match"}</Button>
                    <Button size="xs" variant="ghost" onClick={() => { setAddingPO(false); setExtraPO(null); }}>Cancel</Button>
                  </div>
                  <div className="mt-1 text-2xs text-neutral-500">Same vendor and company code as the first PO.</div>
                </div>
              )}
            </div>
          )}

          {error && (
            <div className="bg-danger-bg border border-danger-base rounded-base px-3 py-2">
              <span className="text-2xs text-danger-dark font-medium">{error}</span>
            </div>
          )}

          {warning && (
            <div className="bg-warning-bg border border-warning-base rounded-base px-3 py-2">
              <span className="text-2xs text-warning-dark font-medium">&#9888; {warning}</span>
            </div>
          )}

          <div className="flex justify-end">
            <Button
              variant="primary"
              size="sm"
              onClick={handleFetchAndMatch}
              disabled={matching || (matchType === "3-way" ? (!selectedPO && !grnQuery.trim()) : !selectedPO)}
            >
              {matching ? "Matching..." : matchType === "3-way" ? "Fetch GRNs & Run 3-Way Match" : "Run 2-Way Match"}
            </Button>
          </div>
        </div>
      </Card>
      )}

      {/* Match Results */}
      {loadingResults ? (
        <Card>
          <div className="text-center py-4 text-xs text-neutral-500">Loading match results...</div>
        </Card>
      ) : matchResults.length > 0 ? (
        matchResults.map((result) => (
          <Card
            key={result.id}
            noPad
          >
            {/* Result Header */}
            <div
              className="flex items-center justify-between px-5 py-3 cursor-pointer hover:bg-neutral-25 transition-colors"
              onClick={() => setExpandedResult(expandedResult === result.id ? null : result.id)}
            >
              <div className="flex items-center gap-3">
                {resultVerdict(result) ? (
                  <span className={`text-xs font-semibold px-2.5 py-0.5 rounded-full ${resultVerdict(result).cls}`}>{resultVerdict(result).label}</span>
                ) : (
                  <Badge status={result.match_status} />
                )}
                <span className="text-xs font-semibold text-neutral-800">
                  PO: {result.po_number || `#${result.po_id}`}
                </span>
                {invoicePOs.length > 1 && !invoicePOs.includes(result.po_id) && (
                  <span className="text-2xs text-neutral-400">not on this invoice</span>
                )}
                <span className="text-2xs text-neutral-500">
                  {result.match_type} match
                </span>
                {result.overall_score != null && !resultVerdict(result) && (
                  <span className={`text-2xs font-bold px-2 py-0.5 rounded-full ${
                    result.overall_score >= 0.9 ? "bg-success-bg text-success-dark" :
                    result.overall_score >= 0.5 ? "bg-warning-bg text-warning-dark" :
                    "bg-danger-bg text-danger-dark"
                  }`}>
                    Score: {Math.round(result.overall_score * 100)}%
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                {result.total_amount_diff != null && (
                  <span className={`text-2xs ${
                    Math.abs(result.total_amount_diff) < 1 ? "text-success-dark"
                      : result.total_amount_diff < 0 ? "text-neutral-600" : "text-danger-dark"
                  }`}>
                    {Math.abs(result.total_amount_diff) < 1 ? "Same total as the PO"
                      : result.total_amount_diff < 0
                        ? `${num(-result.total_amount_diff)} less than the PO total (part of the PO)`
                        : `${num(result.total_amount_diff)} more than the PO total`}
                  </span>
                )}
                {!readOnly && (
                  <button
                    onClick={(e) => { e.stopPropagation(); handleDeleteResult(result.id); }}
                    className="text-neutral-400 hover:text-danger-dark bg-transparent border-none cursor-pointer text-xs ml-2"
                    title="Delete match result"
                  >
                    &#x1F5D1;
                  </button>
                )}
                <span className="text-neutral-400 text-xs ml-1">{expandedResult === result.id ? "\u25B2" : "\u25BC"}</span>
              </div>
            </div>

            {/* Expanded Line Matches */}
            {expandedResult === result.id && (
              <div className="border-t border-neutral-100">
                <table className="w-full border-collapse text-xs">
                  <thead>
                    <tr className="bg-neutral-25">
                      <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">Status</th>
                      <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">Invoice Line</th>
                      <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">PO Line</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(result.line_matches || []).map((lm, idx) => (
                      <tr key={lm.id || idx} className={idx % 2 === 0 ? "bg-neutral-0" : "bg-neutral-25"}>
                        <td className="px-3 py-2 border-b border-neutral-50">
                          <span className={`text-2xs font-semibold px-2 py-0.5 rounded-full whitespace-nowrap ${lineVerdict(lm, result.match_type).cls}`}>
                            {lineVerdict(lm, result.match_type).label}
                          </span>
                        </td>
                        <td className="px-3 py-2 border-b border-neutral-50">
                          <div className="text-neutral-800 truncate max-w-[180px]" title={lm.invoice_line_description}>
                            {lm.invoice_line_description || "\u2014"}
                          </div>
                          {lm.invoice_line_qty != null && (
                            <div className="text-2xs text-neutral-500">
                              Qty: {lm.invoice_line_qty} | Price: {lm.invoice_line_price?.toLocaleString()} | Amt: {lm.invoice_line_amount?.toLocaleString()}
                            </div>
                          )}
                        </td>
                        <td className="px-3 py-2 border-b border-neutral-50">
                          <div className="text-neutral-800 truncate max-w-[180px]" title={lm.po_line_description}>
                            {lm.po_line_description || "\u2014"}
                          </div>
                          {lm.po_line_qty != null && (
                            <div className="text-2xs text-neutral-500">
                              Qty: {lm.po_line_qty} | Price: {lm.po_line_price?.toLocaleString()} | Amt: {lm.po_line_amount?.toLocaleString()}
                            </div>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {/* Why this result: each line in plain sentences; the numbers behind it on request */}
                {(result.line_matches || []).length > 0 && (
                  <div className="px-5 py-3 border-t border-neutral-100 bg-neutral-25">
                    <div className="flex items-center justify-between mb-2">
                      <span className="text-2xs font-semibold text-neutral-500 uppercase tracking-wider">Why this result</span>
                      <button
                        onClick={() => setTechOpen((o) => ({ ...o, [result.id]: !o[result.id] }))}
                        className="text-2xs text-neutral-500 hover:text-brand-600 bg-transparent border-none cursor-pointer"
                      >
                        {techOpen[result.id] ? "Hide technical details" : "Technical details"}
                      </button>
                    </div>
                    {(result.line_matches || []).map((lm, idx) => {
                      const v = lineVerdict(lm, result.match_type);
                      return (
                        <div key={lm.id || idx} className="bg-neutral-0 border border-neutral-100 rounded-md px-4 py-3 mb-2 last:mb-0">
                          <div className="flex flex-wrap items-center gap-2 mb-1.5">
                            <span className={`text-2xs font-semibold px-2 py-0.5 rounded-full ${v.cls}`}>{v.label}</span>
                            <span className="text-xs font-semibold text-neutral-800">
                              {lm.invoice_line_description || (lm.invoice_line_item_id == null ? "PO line only" : `Line ${idx + 1}`)}
                            </span>
                            {lm.po_line_description && lm.invoice_line_item_id != null && (
                              <span className="text-2xs text-neutral-500">{"\u2192"} PO line {"\u201C"}{lm.po_line_description}{"\u201D"}</span>
                            )}
                          </div>
                          {lineFindings(lm, result.match_type).map((f, k) => (
                            <div key={k} className={`text-xs ${TONE[f.tone]}`}>
                              <span className="font-semibold mr-1.5">{MARK[f.tone]}</span>{f.text}
                            </div>
                          ))}
                          {techOpen[result.id] && (
                            <div className="mt-2 pt-2 border-t border-neutral-100 grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5 text-2xs">
                              {technicalRows(lm, result.match_type).map(([k, val]) => (
                                <div key={k} className="contents">
                                  <span className="text-neutral-500">{k}</span>
                                  <span className="text-neutral-700 font-mono">{val}</span>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </Card>
        ))
      ) : null}
    </div>
  );
}
