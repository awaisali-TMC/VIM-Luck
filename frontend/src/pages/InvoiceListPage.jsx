import { useState, useEffect, useMemo, useCallback } from "react";
import SapTransactionBadge from "../components/common/SapTransactionBadge";
import { useLocation } from "react-router-dom";
import { getInvoices, bulkDeleteInvoices } from "../services/invoiceService";
import { getInvoiceApproval } from "../services/workflowService";
import Card from "../components/common/Card";
import Badge from "../components/common/Badge";
import Button from "../components/common/Button";
import KpiCard from "../components/common/KpiCard";
import TabBar from "../components/common/TabBar";
import FilterBar from "../components/common/FilterBar";
import DataTable from "../components/common/DataTable";
import ConfidenceMeter from "../components/common/ConfidenceMeter";
import Modal from "../components/common/Modal";
import { tokens } from "../styles/tokens";
import { openInvoiceDocument } from "../utils/invoiceDocument";
import { SkeletonTable } from "../components/common/Skeleton";

const DOC_LINK =
  "text-brand-600 hover:text-brand-800 hover:underline bg-transparent border-none p-0 cursor-pointer disabled:opacity-50 disabled:cursor-wait";

// Status display names + the order they appear in the Status filter.
const STATUS_LABELS = {
  draft: "Draft",
  pending_processing: "Processing",
  validated: "Validated",
  pending_approval: "Pending Approval",
  approved: "Approved",
  parked: "Parked",
  posted: "Posted",
  rejected: "Rejected",
  exception: "Exception",
};
const STATUS_ORDER = Object.keys(STATUS_LABELS);

// What each status means, shown on hover in the Status column.
const STATUS_HELP = {
  draft: "Saved, not sent for processing yet",
  pending_processing: "Uploaded — match it with a PO and validate it",
  validated: "Checked — ready to send for approval or park in SAP",
  pending_approval: "Waiting for approvers in VIM",
  approved: "Approved in VIM — ready to park in SAP",
  parked: "Parked in SAP — SAP approval and posting still to come",
  posted: "Posted in SAP — finished",
  rejected: "Rejected — correct it and send it again",
  exception: "Needs attention — open it to see why",
};

// Possible duplicates (Lucky's rule: same vendor + same invoice number): for
// each invoice, the earliest other live invoice with the same reference and
// vendor. The server blocks the real duplicate when it is validated or parked;
// this only makes it visible in the list.
const normRef = (v) => (v || "").toString().replace(/\s+/g, "").toUpperCase();
const vendorKey = (inv) => {
  const ntn = (inv.supplier_ntn || "").replace(/\D/g, "");
  if (ntn.length >= 7) return `ntn:${ntn.length === 13 ? ntn : ntn.slice(0, 7)}`;
  return `name:${(inv.supplier_name || "").replace(/[^a-z0-9]/gi, "").toUpperCase()}`;
};
function findDuplicates(invoices) {
  const first = new Map();   // key -> earliest invoice
  const out = {};
  [...invoices]
    .filter((inv) => inv.status !== "exception" && normRef(inv.invoice_number) && vendorKey(inv).length > 5)
    .sort((a, b) => new Date(a.created_at) - new Date(b.created_at) || a.id - b.id)
    .forEach((inv) => {
      const key = `${normRef(inv.invoice_number)}|${vendorKey(inv)}`;
      if (first.has(key)) out[inv.id] = first.get(key);
      else first.set(key, inv);
    });
  return out;
}

// In SAP (parked / posted): only an admin may remove these, and from VIM only.
// The rows the Inbox is showing (all pages), as a CSV that Excel opens.
function exportCsv(rows) {
  const cell = (v) => {
    let s = String(v ?? "");
    if (typeof v !== "number" && /^[=+\-@\t\r]/.test(s)) s = `'${s}`; // never a formula in Excel
    return `"${s.replace(/"/g, '""')}"`;
  };
  const lines = [
    ["ID", "Invoice", "Vendor", "Vendor NTN / CNIC", "Invoice date", "Currency", "Amount", "Status", "SAP document", "Created"],
    ...rows.map((inv) => [
      inv.id, inv.invoice_number, inv.supplier_name, inv.supplier_ntn, inv.invoice_date, inv.currency,
      inv.total_amount, STATUS_LABELS[inv.status] || inv.status, inv.sap_document_number,
      inv.created_at ? new Date(inv.created_at).toLocaleString() : "",
    ]),
  ].map((r) => r.map(cell).join(","));
  const url = URL.createObjectURL(new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = "invoices.csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const inSap = (inv) => !!inv.sap_doc_status || ["parked", "posted"].includes(inv.status);

export default function InvoiceListPage({ onViewInvoice, onUpload, isAdmin = false }) {
  // ── Bulk delete ──
  const [selected, setSelected] = useState(() => new Set());
  const [showDelete, setShowDelete] = useState(false);
  const [vimOnly, setVimOnly] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteResult, setDeleteResult] = useState(null); // { deleted, skipped } | { error }
  const toggleSelected = (id) => setSelected((prev) => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  // Freshly uploaded drafts (batch upload) arrive via router state — highlight them.
  const location = useLocation();
  const [newIds, setNewIds] = useState(() => new Set(location.state?.newInvoiceIds || []));

  // Per-row View / Download of the uploaded file.
  const [docBusy, setDocBusy] = useState(null); // { id, mode } while a fetch runs
  const [docError, setDocError] = useState(null);
  const handleDocument = async (row, mode) => {
    setDocBusy({ id: row.id, mode });
    setDocError(null);
    try {
      await openInvoiceDocument(row, mode);
    } catch (err) {
      setDocError(`${row.invoice_number || `Invoice #${row.id}`}: ${err.message || "could not open the document."}`);
    } finally {
      setDocBusy(null);
    }
  };
  const uploadErrors = location.state?.uploadErrors || [];
  const [invoices, setInvoices] = useState([]);
  const [, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [tab, setTab] = useState("all");
  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");  // specific status, on top of the tabs
  const [dateFrom, setDateFrom] = useState("");              // created-date range (yyyy-mm-dd)
  const [dateTo, setDateTo] = useState("");
  const [sortDir, setSortDir] = useState("desc");            // by created date: desc = newest first
  const [page, setPage] = useState(1);
  const [approvalInfo, setApprovalInfo] = useState({}); // { invoiceId: { stepName, role } }
  const perPage = 10;

  // Fetch approval info for pending_approval invoices
  const fetchApprovalInfo = useCallback(async (invoiceList) => {
    const pending = invoiceList.filter((inv) => inv.status === "pending_approval");
    if (!pending.length) return;
    const info = {};
    await Promise.all(
      pending.map(async (inv) => {
        try {
          const data = await getInvoiceApproval(inv.id);
          if (data?.has_approval && data.approval) {
            const currentStep = data.steps?.find(
              (s) => s.step_order === data.approval.current_step_order
            );
            info[inv.id] = {
              stepName: currentStep?.step_name || data.approval.current_step_name,
              role: currentStep?.approver_role || data.approval.current_step_role,
              stepOrder: data.approval.current_step_order,
              totalSteps: data.approval.total_steps,
            };
          }
        } catch { /* ignore */ }
      })
    );
    setApprovalInfo((prev) => ({ ...prev, ...info }));
  }, []);

  useEffect(() => {
    async function load() {
      try {
        const data = await getInvoices(0, 100);
        setInvoices(data.invoices);
        setTotal(data.total);
        fetchApprovalInfo(data.invoices);
      } catch {
        // API not available yet
      } finally {
        setLoading(false);
      }
    }
    load();
  }, [fetchApprovalInfo]);

  // Status counts for KPIs and tabs
  const statusCounts = useMemo(() => {
    const counts = { all: invoices.length, review: 0, approval: 0, posted: 0, exception: 0 };
    for (const inv of invoices) {
      if (["pending_processing", "draft"].includes(inv.status)) counts.review++;
      if (inv.status === "pending_approval") counts.approval++;
      if (["posted", "parked"].includes(inv.status)) counts.posted++;
      if (inv.status === "exception") counts.exception++;
    }
    return counts;
  }, [invoices]);

  // Status filter options — only the statuses actually present in the rows.
  const statusOptions = useMemo(() => {
    const present = new Set(invoices.map((inv) => inv.status).filter(Boolean));
    const ordered = STATUS_ORDER.filter((s) => present.has(s));
    for (const s of present) if (!STATUS_ORDER.includes(s)) ordered.push(s); // unknowns last
    return [
      { value: "all", label: "All statuses" },
      ...ordered.map((s) => ({ value: s, label: STATUS_LABELS[s] || s })),
    ];
  }, [invoices]);

  // Filtered by tab
  const tabFiltered = useMemo(() => {
    if (tab === "all") return invoices;
    if (tab === "review") return invoices.filter((inv) => ["pending_processing", "draft"].includes(inv.status));
    if (tab === "approval") return invoices.filter((inv) => inv.status === "pending_approval");
    if (tab === "posted") return invoices.filter((inv) => ["posted", "parked"].includes(inv.status));
    if (tab === "exception") return invoices.filter((inv) => inv.status === "exception");
    return invoices;
  }, [invoices, tab]);

  // Filtered by search + status + created-date range, then sorted by created date
  const filtered = useMemo(() => {
    let list = tabFiltered;

    if (statusFilter !== "all") {
      list = list.filter((inv) => inv.status === statusFilter);
    }

    if (search.trim()) {
      const q = search.toLowerCase();
      list = list.filter(
        (inv) =>
          (inv.invoice_number || "").toLowerCase().includes(q) ||
          (inv.supplier_name || "").toLowerCase().includes(q) ||
          (inv.original_filename || "").toLowerCase().includes(q) ||
          String(inv.id).includes(q)
      );
    }

    if (dateFrom) {
      const from = new Date(dateFrom);
      list = list.filter((inv) => inv.created_at && new Date(inv.created_at) >= from);
    }
    if (dateTo) {
      const to = new Date(dateTo);
      to.setHours(23, 59, 59, 999);  // include the whole "to" day
      list = list.filter((inv) => inv.created_at && new Date(inv.created_at) <= to);
    }

    return [...list].sort((a, b) => {
      const da = a.created_at ? new Date(a.created_at).getTime() : 0;
      const db = b.created_at ? new Date(b.created_at).getTime() : 0;
      return sortDir === "asc" ? da - db : db - da;
    });
  }, [tabFiltered, statusFilter, search, dateFrom, dateTo, sortDir]);

  // Pagination
  const totalPages = Math.max(1, Math.ceil(filtered.length / perPage));
  const paginated = filtered.slice((page - 1) * perPage, page * perPage);

  // Reset page on any filter/sort change
  useEffect(() => { setPage(1); }, [tab, search, statusFilter, dateFrom, dateTo, sortDir]);

  if (loading) {
    return (
      <Card>
        <SkeletonTable />
      </Card>
    );
  }

  if (invoices.length === 0) {
    return (
      <Card>
        <div className="text-center py-12">
          <div className="text-[40px] mb-3">&#128203;</div>
          <div className="text-sm font-semibold text-neutral-800 mb-1">No invoices yet</div>
          <div className="text-xs text-neutral-500 mb-4">Upload your first invoice to get started</div>
          <Button variant="primary" size="sm" onClick={onUpload}>
            &#128228; Upload Invoice
          </Button>
        </div>
      </Card>
    );
  }

  const duplicates = findDuplicates(invoices);
  const pageIds = paginated.map((r) => r.id);
  const allOnPage = pageIds.length > 0 && pageIds.every((id) => selected.has(id));
  const selectedRows = invoices.filter((inv) => selected.has(inv.id));
  const selectedInSap = selectedRows.filter(inSap).length;

  const handleBulkDelete = async () => {
    setDeleting(true);
    try {
      const res = await bulkDeleteInvoices([...selected], isAdmin && vimOnly);
      const gone = new Set(res.deleted);
      setInvoices((prev) => prev.filter((inv) => !gone.has(inv.id)));
      setSelected(new Set());
      setDeleteResult(res);
    } catch (err) {
      const d = err.response?.data?.detail;
      setDeleteResult({ error: typeof d === "string" ? d : "Delete failed." });
    } finally {
      setDeleting(false);
      setShowDelete(false);
      setVimOnly(false);
    }
  };

  const columns = [
    {
      key: "_select",
      label: (
        <input
          type="checkbox"
          aria-label="Select all on this page"
          checked={allOnPage}
          onChange={() => setSelected((prev) => {
            const next = new Set(prev);
            pageIds.forEach((id) => (allOnPage ? next.delete(id) : next.add(id)));
            return next;
          })}
        />
      ),
      render: (_, row) => (
        <input
          type="checkbox"
          aria-label={`Select invoice ${row.id}`}
          checked={selected.has(row.id)}
          onClick={(e) => e.stopPropagation()}
          onChange={() => toggleSelected(row.id)}
        />
      ),
    },
    {
      key: "id", label: "#",
      render: (v, row) => (
        <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
          {/* New rows are marked by the green row tint + this dot — a text pill
              wraps and breaks the narrow column, so keep the marker tiny. */}
          {newIds.has(row.id) && (
            <span
              className="w-2 h-2 rounded-full bg-success-base flex-shrink-0"
              title="Just uploaded"
            />
          )}
          {/* A real button, so the invoice can still be opened from the
              keyboard now that the row click replaced the eye icon. */}
          <button
            type="button"
            className="text-brand-600 font-semibold cursor-pointer hover:underline bg-transparent border-none p-0"
            onClick={(e) => { e.stopPropagation(); onViewInvoice?.(row.id); }}
            title="Open invoice"
          >
            #{v}
          </button>
        </span>
      ),
    },
    {
      key: "invoice_number", label: "Invoice Reference",
      // Plain, selectable text (not a link) so the reference can be copied;
      // open the invoice via the # link or the eye button instead.
      render: (v, row) => (
        <span className="inline-flex items-center gap-2">
          <span
            className="font-medium text-neutral-800 whitespace-nowrap"
            title={row.original_filename || undefined}
          >
            {v || <span className="text-neutral-400 italic font-normal">—</span>}
          </span>
          <SapTransactionBadge value={row.sap_transaction} />
          {duplicates[row.id] && (
            <button
              type="button"
              className="text-2xs font-semibold px-2 py-0.5 rounded-full bg-danger-bg text-danger-dark border border-danger-base whitespace-nowrap cursor-pointer hover:underline"
              title={`Same vendor and invoice number as #${duplicates[row.id].id} (${STATUS_LABELS[duplicates[row.id].status] || duplicates[row.id].status}). Click to open #${duplicates[row.id].id}.`}
              onClick={(e) => { e.stopPropagation(); onViewInvoice?.(duplicates[row.id].id); }}
            >
              Duplicate of #{duplicates[row.id].id}
            </button>
          )}
        </span>
      ),
    },
    { key: "supplier_name", label: "Vendor", render: (v) => v || "—" },
    {
      key: "total_amount", label: "Amount", align: "right",
      render: (v, row) => (
        <span className={`font-semibold font-mono text-xs whitespace-nowrap ${Number(v) < 0 ? "text-danger-dark" : "text-neutral-900"}`}>
          {v != null ? `${row.currency || "PKR"} ${Math.abs(Number(v)).toLocaleString()}` : "—"}
        </span>
      ),
    },
    {
      key: "source_type", label: "Source",
      render: (v) => {
        const sourceMap = {
          web_upload: { label: "Web", icon: "🌐", bg: "bg-blue-50", border: "border-blue-200", text: "text-blue-700" },
          mobile_upload: { label: "Mobile", icon: "📱", bg: "bg-purple-50", border: "border-purple-200", text: "text-purple-700" },
          email: { label: "Email", icon: "📬", bg: "bg-indigo-50", border: "border-indigo-200", text: "text-indigo-700" },
          supplier: { label: "Supplier", icon: "🏢", bg: "bg-emerald-50", border: "border-emerald-200", text: "text-emerald-700" },
          po_flip: { label: "From PO", icon: "📋", bg: "bg-cyan-50", border: "border-cyan-200", text: "text-cyan-700" },
          upload: { label: "Upload", icon: "📤", bg: "bg-neutral-50", border: "border-neutral-200", text: "text-neutral-600" },
        };
        const s = sourceMap[v] || sourceMap.upload;
        return (
          <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-2xs font-semibold whitespace-nowrap ${s.bg} ${s.border} ${s.text} border`}>
            <span aria-hidden="true">{s.icon}</span>{s.label}
          </span>
        );
      },
    },
    {
      key: "overall_confidence", label: "AI Conf.",
      render: (v) => v != null ? <ConfidenceMeter value={Math.round(v)} /> : <span className="text-neutral-400">—</span>,
    },
    {
      key: "status", label: "Status",
      render: (v, row) => (
        <div title={STATUS_HELP[v] || undefined} className="cursor-help">
          <Badge status={v} />
          {v === "pending_approval" && approvalInfo[row.id] && (
            <div className="text-2xs text-neutral-500 mt-0.5 leading-tight">
              Step {approvalInfo[row.id].stepOrder}/{approvalInfo[row.id].totalSteps}: {approvalInfo[row.id].stepName}
            </div>
          )}
        </div>
      ),
    },
    {
      key: "created_at", label: "Created",
      render: (v) => <span className="text-neutral-500 whitespace-nowrap">{v ? new Date(v).toLocaleDateString() : "—"}</span>,
    },
    {
      key: "document_available", label: "Document",
      render: (available, row) => {
        if (!available) {
          return <span className="text-neutral-400" title="No uploaded file for this invoice">—</span>;
        }
        const busy = docBusy?.id === row.id ? docBusy.mode : null;
        // stopPropagation: these act on the file, not the row (which opens the invoice).
        return (
          <span className="whitespace-nowrap text-2xs" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              className={DOC_LINK}
              disabled={!!busy}
              onClick={() => handleDocument(row, "view")}
              title="Open the uploaded invoice in a new tab"
            >
              {busy === "view" ? "Opening…" : "View"}
            </button>
            <span className="text-neutral-300 mx-1.5">&middot;</span>
            <button
              type="button"
              className={DOC_LINK}
              disabled={!!busy}
              onClick={() => handleDocument(row, "download")}
              title="Download the uploaded invoice file"
            >
              {busy === "download" ? "Downloading…" : "Download"}
            </button>
          </span>
        );
      },
    },
  ];

  return (
    <div>
      {/* Just-uploaded banner (batch upload landed here) */}
      {newIds.size > 0 && (
        <div className="bg-success-bg border border-success-base rounded-base px-4 py-2.5 mb-4 flex items-center justify-between">
          <span className="text-2xs text-success-dark font-medium">
            {newIds.size} invoice{newIds.size !== 1 ? "s" : ""} just uploaded as draft{newIds.size !== 1 ? "s" : ""} — highlighted below. Open each to review, then Validate.
            {uploadErrors.length > 0 && (
              <span className="text-danger-dark ml-2">
                {uploadErrors.length} file{uploadErrors.length !== 1 ? "s" : ""} failed: {uploadErrors.map((e) => e.file).join(", ")}
              </span>
            )}
          </span>
          <button onClick={() => setNewIds(new Set())} className="text-success-dark bg-transparent border-none cursor-pointer text-sm">&#10005;</button>
        </div>
      )}

      {/* KPIs */}
      <div className="grid grid-cols-5 gap-4 mb-6">
        <KpiCard size="lg" label="Total Invoices" value={String(statusCounts.all)} sub="All time" accentColor={tokens.color.brand[500]} icon="📄" />
        <KpiCard size="lg" label="Needs Review" value={String(statusCounts.review)} sub="Draft & pending" accentColor={tokens.color.status.warning.base} icon="👁" />
        <KpiCard size="lg" label="In Approval" value={String(statusCounts.approval)} sub="Pending approval" accentColor={tokens.color.status.pending.base} icon="⏳" />
        <KpiCard size="lg" label="Sent to SAP" value={String(statusCounts.posted)} sub={statusCounts.all > 0 ? `${((statusCounts.posted / statusCounts.all) * 100).toFixed(1)}% of total` : "0%"} accentColor={tokens.color.status.success.base} icon="✓" />
        <KpiCard size="lg" label="Exceptions" value={String(statusCounts.exception)} sub="Needs attention" accentColor={tokens.color.status.danger.base} icon="⚠" />
      </div>

      {/* Main Table Card */}
      <Card
        title="Invoice Inbox"
        action={
          <div className="flex items-center gap-2">
            {selected.size > 0 && (
              <Button variant="danger" size="xs" onClick={() => setShowDelete(true)}>
                Delete selected ({selected.size})
              </Button>
            )}
            <Button variant="secondary" size="xs" disabled={filtered.length === 0} onClick={() => exportCsv(filtered)}>&#8595; Export</Button>
            <Button variant="primary" size="xs" onClick={onUpload}>
              &#128228; Upload Invoice
            </Button>
          </div>
        }
        noPad
      >
        <div className="px-5 pt-3">
          <TabBar
            active={tab}
            onChange={setTab}
            tabs={[
              { key: "all", label: "All Invoices", count: statusCounts.all },
              { key: "review", label: "Needs Review", count: statusCounts.review },
              { key: "approval", label: "In Approval", count: statusCounts.approval },
              { key: "exception", label: "Exceptions", count: statusCounts.exception },
              { key: "posted", label: "Sent to SAP", count: statusCounts.posted },
            ]}
          />
          <FilterBar
            filters={[
              { type: "search", placeholder: "Search invoice #, vendor, filename...", value: search, onChange: (e) => setSearch(e.target.value) },
              {
                type: "select", value: statusFilter, title: "Filter by status",
                onChange: (e) => setStatusFilter(e.target.value),
                options: statusOptions,
              },
              { type: "date", label: "From", value: dateFrom, title: "Created from", onChange: (e) => setDateFrom(e.target.value) },
              { type: "date", label: "To", value: dateTo, title: "Created to", onChange: (e) => setDateTo(e.target.value) },
              {
                type: "select", value: sortDir, title: "Sort by created date",
                onChange: (e) => setSortDir(e.target.value),
                options: [
                  { value: "desc", label: "Newest first" },
                  { value: "asc", label: "Oldest first" },
                ],
              },
            ]}
          />
        </div>
        {deleteResult && (
          <div className={`mx-5 mb-3 rounded-base px-4 py-2.5 flex items-start justify-between border ${
            deleteResult.error ? "bg-danger-bg border-danger-base" : "bg-success-bg border-success-base"}`}>
            <span className={`text-2xs font-medium ${deleteResult.error ? "text-danger-dark" : "text-success-dark"}`}>
              {deleteResult.error || `${deleteResult.deleted.length} invoice${deleteResult.deleted.length !== 1 ? "s" : ""} deleted.`}
              {!deleteResult.error && deleteResult.skipped.length > 0 && (
                <span className="block text-warning-dark mt-0.5">
                  {deleteResult.skipped.length} skipped: {deleteResult.skipped.map((s) => `#${s.id} (${s.reason})`).join(", ")}
                </span>
              )}
            </span>
            <button className="text-neutral-400 hover:text-neutral-600 bg-transparent border-none cursor-pointer text-sm" onClick={() => setDeleteResult(null)}>&times;</button>
          </div>
        )}
        {docError && (
          <div className="mx-5 mb-3 bg-danger-bg border border-danger-base rounded-base px-4 py-2.5 flex items-center justify-between">
            <span className="text-2xs text-danger-dark font-medium">{docError}</span>
            <button className="text-neutral-400 hover:text-neutral-600 bg-transparent border-none cursor-pointer text-sm" onClick={() => setDocError(null)}>&times;</button>
          </div>
        )}
        <DataTable
          columns={columns}
          data={paginated}
          // Clicking anywhere on a row opens the invoice, unless the user is
          // selecting text (e.g. copying an invoice number).
          onRowClick={(row) => {
            if (window.getSelection()?.toString()) return;
            onViewInvoice?.(row.id);
          }}
          rowClassName={(row) => (newIds.has(row.id) ? "bg-success-bg/60" : null)}
        />
        <div className="flex items-center justify-between px-5 py-3 text-2xs text-neutral-500">
          <span>Showing {paginated.length} of {filtered.length} invoices</span>
          <div className="flex items-center gap-1">
            {Array.from({ length: totalPages }, (_, i) => i + 1).slice(0, 8).map((p) => (
              <button
                key={p}
                onClick={() => setPage(p)}
                className={`w-7 h-7 rounded-base border text-[12px] font-semibold cursor-pointer transition-colors ${
                  p === page
                    ? "border-brand-600 bg-brand-600 text-white"
                    : "border-neutral-200 bg-neutral-0 text-neutral-600 hover:bg-neutral-50"
                }`}
              >
                {p}
              </button>
            ))}
          </div>
        </div>
      </Card>

      <Modal
        open={showDelete}
        onClose={() => { if (!deleting) { setShowDelete(false); setVimOnly(false); } }}
        title={`Delete ${selected.size} invoice${selected.size !== 1 ? "s" : ""}?`}
        width={520}
        footer={
          <div className="flex justify-end gap-2">
            <Button variant="secondary" size="sm" type="button" onClick={() => { setShowDelete(false); setVimOnly(false); }} disabled={deleting}>
              Cancel
            </Button>
            <Button variant="danger" size="sm" type="button" onClick={handleBulkDelete} disabled={deleting}>
              {deleting ? "Deleting…" : "Delete"}
            </Button>
          </div>
        }
      >
        <div className="text-xs text-neutral-700 space-y-3">
          <p>The selected invoices will be removed from the inbox.</p>
          {selectedInSap > 0 && (
            isAdmin ? (
              <label className="flex items-start gap-2 bg-warning-bg border border-warning-base rounded-md px-3 py-2.5 cursor-pointer">
                <input type="checkbox" className="mt-0.5" checked={vimOnly} onChange={(e) => setVimOnly(e.target.checked)} />
                <span className="text-warning-dark">
                  Also remove the <strong>{selectedInSap}</strong> invoice{selectedInSap !== 1 ? "s" : ""} parked/posted
                  in SAP — <strong>from VIM only</strong>. Their SAP documents and workflows are not touched;
                  handle those in SAP.
                </span>
              </label>
            ) : (
              <p className="text-warning-dark">
                {selectedInSap} of them {selectedInSap !== 1 ? "are" : "is"} parked/posted in SAP and will be skipped.
              </p>
            )
          )}
        </div>
      </Modal>
    </div>
  );
}
