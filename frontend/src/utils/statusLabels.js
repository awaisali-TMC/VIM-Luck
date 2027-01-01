// One name per invoice status, the same on every dashboard as in the Inbox.
export const STATUS_LABELS = {
  draft: "Draft",
  pending_processing: "Processing",
  validated: "Validated",
  pending_approval: "In Approval",
  approved: "Approved",
  parked: "Parked in SAP",
  posted: "Posted in SAP",
  exception: "Exception",
  rejected: "Rejected",
};

export const statusLabel = (status) => STATUS_LABELS[status] || status;
