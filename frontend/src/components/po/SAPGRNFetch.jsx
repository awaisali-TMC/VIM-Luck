import { useState, useEffect, useRef, useCallback, forwardRef, useImperativeHandle } from "react";
import { fetchSAPGRN } from "../../services/sapService";
import { searchPurchaseOrders } from "../../services/purchaseOrderService";

/**
 * Fetch a PO's Goods Received Notes (GRNs) live from SAP (EKBE history).
 *
 * The PO field has the same type-ahead suggestions as the main PO search. It is
 * seeded from the selected PO ONCE and then left alone — a different PO the user
 * types sticks and is never overwritten on re-render. Picking a suggestion
 * selects that PO and shows its GRNs.
 *
 * There is no separate Fetch button: the parent's single "Run Match" button
 * calls resolveAndFetch() through a ref to resolve/select the typed PO and load
 * its GRNs, then runs the match — fetch and match in one click.
 */
const SAPGRNFetch = forwardRef(function SAPGRNFetch({ defaultPoNumber = "", onPoSelected, onQueryChange }, ref) {
  const [query, setQuery] = useState(defaultPoNumber || "");
  const [results, setResults] = useState([]);
  const [open, setOpen] = useState(false);
  const [searching, setSearching] = useState(false);
  const [loading, setLoading] = useState(false);
  const [grns, setGrns] = useState(null);
  const [error, setError] = useState(null);
  const wrapperRef = useRef(null);
  const debounceRef = useRef(null);
  const seededRef = useRef(false);
  const queryRef = useRef(query);

  useEffect(() => { queryRef.current = query; }, [query]);

  const setQ = useCallback((v) => { setQuery(v); onQueryChange?.(v); }, [onQueryChange]);

  // Seed from the selected PO ONCE; after that the user's input is authoritative.
  useEffect(() => {
    if (!seededRef.current && defaultPoNumber) {
      setQ(defaultPoNumber);
      seededRef.current = true;
    }
  }, [defaultPoNumber, setQ]);

  useEffect(() => {
    const handleClick = (e) => {
      if (wrapperRef.current && !wrapperRef.current.contains(e.target)) setOpen(false);
    };
    document.addEventListener("mousedown", handleClick);
    return () => document.removeEventListener("mousedown", handleClick);
  }, []);

  const runSearch = useCallback((value) => {
    setQ(value);
    if (debounceRef.current) clearTimeout(debounceRef.current);
    if (!value.trim() || value.trim().length < 2) {
      setResults([]);
      setOpen(false);
      return;
    }
    debounceRef.current = setTimeout(async () => {
      setSearching(true);
      try {
        const data = await searchPurchaseOrders(value);
        setResults(data || []);
      } catch {
        setResults([]);
      } finally {
        setSearching(false);
        setOpen(true);
      }
    }, 300);
  }, [setQ]);

  const doFetch = useCallback(async (num) => {
    const n = (num || "").trim();
    if (!n) return;
    setOpen(false);
    setLoading(true);
    setError(null);
    setGrns(null);
    try {
      const data = await fetchSAPGRN(n);
      setGrns(data.grns || []);
    } catch (err) {
      setError(err.response?.data?.detail || err.message || "SAP GRN fetch failed — check the backend logs.");
    } finally {
      setLoading(false);
    }
  }, []);

  // Resolve a PO number to a local PO (exact po_number preferred) so it can also
  // become the match PO.
  const resolveLocal = useCallback(async (num) => {
    const n = (num || "").trim();
    if (!n) return null;
    try {
      const data = await searchPurchaseOrders(n);
      return (data || []).find((p) => String(p.po_number) === n) || (data || [])[0] || null;
    } catch {
      return null;
    }
  }, []);

  const selectPO = (po) => {
    setQ(po.po_number);
    setResults([]);
    setOpen(false);
    onPoSelected?.(po);
    doFetch(po.po_number);
  };

  // Called by the parent's single Run button: resolve + select the typed PO and
  // fetch its GRNs. Returns the resolved PO (or null).
  useImperativeHandle(ref, () => ({
    async resolveAndFetch() {
      const num = (queryRef.current || "").trim();
      if (!num) return null;
      const po = await resolveLocal(num);
      if (po) onPoSelected?.(po);
      await doFetch(num);
      return po;
    },
  }), [resolveLocal, doFetch, onPoSelected]);

  const fmt = (n) => (n != null && n !== "" ? Number(n).toLocaleString() : "—");

  return (
    <div ref={wrapperRef} className="flex flex-col gap-3">
      <div className="relative">
        <input
          type="text"
          value={query}
          onChange={(e) => runSearch(e.target.value)}
          onFocus={() => results.length > 0 && setOpen(true)}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); resolveLocal(query).then((po) => { if (po) onPoSelected?.(po); }); doFetch(query); } }}
          className="w-full text-xs border border-neutral-200 rounded-base px-3 py-2 outline-none focus:border-brand-400 transition-colors"
          placeholder="Search by PO number — pick a suggestion (its GRNs load when you Run the match)"
        />
        {(searching || loading) && (
          <div className="absolute right-3 top-1/2 -translate-y-1/2">
            <div className="w-3 h-3 border-2 border-brand-400 border-t-transparent rounded-full animate-spin" />
          </div>
        )}
        {open && results.length > 0 && (
          <div className="absolute z-50 top-full left-0 right-0 mt-1 bg-neutral-0 border border-neutral-200 rounded-base shadow-lg max-h-60 overflow-y-auto">
            {results.map((po) => (
              <button
                key={po.id}
                onClick={() => selectPO(po)}
                className="w-full flex items-center justify-between px-3 py-2 text-xs hover:bg-brand-50 cursor-pointer border-none bg-transparent text-left transition-colors border-b border-neutral-50"
              >
                <div>
                  <span className="font-semibold text-brand-600">{po.po_number}</span>
                  <span className="text-neutral-500 ml-2">{po.vendor_name}</span>
                  <span className="text-2xs text-neutral-400 ml-2">local</span>
                </div>
                <span className="text-neutral-600 font-mono text-2xs">
                  {po.currency} {fmt(po.total_amount)}
                </span>
              </button>
            ))}
          </div>
        )}
      </div>

      {error && (
        <div className="bg-danger-bg border border-danger-base rounded-base px-3 py-2">
          <span className="text-2xs text-danger-dark font-medium">{error}</span>
        </div>
      )}

      {grns !== null && grns.length === 0 && !loading && (
        <div className="text-2xs text-neutral-500 px-1">No goods receipts found in SAP for this PO.</div>
      )}

      {grns && grns.length > 0 && (() => {
        // One row per GRN line, in plain words. A two-step receipt is a 103 (goods
        // into quality check, kept by SAP with quantity 0) and a 105 that releases
        // them with the quantity; the 103 row says how much its 105s released.
        const rows = grns.flatMap((g) => g.line_items.map((li) => ({ g, li })));
        const kind = (li) => {
          const m = li.movement_types || [];
          if (m.includes("105")) return { label: "Released (105)", note: li.release_of ? `from ${li.release_of}` : "" };
          if (m.includes("103")) {
            const rel = li.released || [];
            const total = rel.reduce((s, r) => s + (r.quantity || 0), 0);
            return {
              label: "Quality check (103)",
              note: rel.length ? `released ${fmt(total)} by ${rel.map((r) => r.grn_number).join(", ")}` : "not released yet",
              qty: rel.length ? total : null,
            };
          }
          if (m.some((x) => x === "102" || x === "104" || x === "106" || x === "122")) return { label: `Reversal / return (${m.join(", ")})`, note: "" };
          if (m.includes("101")) return { label: "Goods receipt (101)", note: "" };
          return { label: m.join(", ") || "—", note: "" };
        };
        const has103 = rows.some(({ li }) => (li.movement_types || []).includes("103"));
        return (
          <div className="border border-neutral-200 rounded-base overflow-x-auto">
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="bg-neutral-25">
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">GRN</th>
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">Date</th>
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">PO item</th>
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">Material</th>
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-left">What happened</th>
                  <th className="px-3 py-2 text-2xs font-semibold text-neutral-500 uppercase text-right">Quantity</th>
                </tr>
              </thead>
              <tbody>
                {rows.map(({ g, li }, idx) => {
                  const k = kind(li);
                  const q = k.qty ?? li.received_quantity;
                  return (
                    <tr key={`${g.grn_number}-${g.grn_year}-${li.po_item}`} className={idx % 2 === 0 ? "bg-neutral-0" : "bg-neutral-25"}>
                      <td className="px-3 py-2 border-b border-neutral-50 font-semibold text-neutral-900">{g.grn_number}</td>
                      <td className="px-3 py-2 border-b border-neutral-50 text-neutral-600 whitespace-nowrap">{g.grn_date || "—"}</td>
                      <td className="px-3 py-2 border-b border-neutral-50 text-neutral-600">{li.po_item}</td>
                      <td className="px-3 py-2 border-b border-neutral-50 text-neutral-600">{li.material_number || "—"}</td>
                      <td className="px-3 py-2 border-b border-neutral-50 text-neutral-700">
                        {k.label}
                        {k.note && <span className="text-2xs text-neutral-500"> · {k.note}</span>}
                      </td>
                      <td className={`px-3 py-2 border-b border-neutral-50 text-right font-mono ${q < 0 ? "text-danger-dark" : k.qty != null ? "text-neutral-400" : ""}`}
                        title={k.qty != null ? "Counted on its 105 row, not twice" : undefined}>
                        {k.qty == null && (li.movement_types || []).includes("103") ? "—" : fmt(q)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            <div className="px-3 py-2 text-2xs text-neutral-500 bg-neutral-25">
              {grns.length} GRN(s) · live from SAP
              {has103 && " · a 103 holds the goods in quality check; its quantity is what its 105 released, and the invoice is checked against the 105"}
            </div>
          </div>
        );
      })()}
    </div>
  );
});

export default SAPGRNFetch;
