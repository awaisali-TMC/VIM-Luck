"""One invoice, several POs (client email 2026-11-27, point 7).

The user chose: the goods receipts decide the split. Each invoice line is paired
with an item of every PO it matches (one match result per PO); the GRs ticked
across those POs say how much of the line goes on which PO, so even Lucky's
one-line invoice (424.94 MT GYPSUM) can be spread over two POs. A line that only
one PO carries simply goes on that PO. Goods only: freight with several POs is not
offered (the user's choice). SAP gets one document with one ITEMDATA row per GR,
each with its own PO_NUMBER; all POs must have the same vendor, company code and
currency, because one SAP invoice has one vendor.
"""
import asyncio
import json
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.invoice import Invoice
from app.models.purchase_order import POMatchResult, PurchaseOrder
from app.services.invoice_pos import invoice_po_ids


@dataclass
class LineGroup:
    """Invoice lines that share PO items, with every (po_id, item) they can go on."""
    line_ids: list = field(default_factory=list)
    positions: list = field(default_factory=list)
    descriptions: list = field(default_factory=list)
    quantity: float = 0.0
    amount: float = 0.0
    cands: set = field(default_factory=set)

    def label(self) -> str:
        names = [f'line {p} "{d[:40]}"' if d else f"line {p}" for p, d in zip(self.positions, self.descriptions)]
        return ", ".join(names)


async def load_pos(db: AsyncSession, ids: list[int]) -> list[PurchaseOrder]:
    rows = (await db.execute(select(PurchaseOrder).options(selectinload(PurchaseOrder.line_items))
                             .where(PurchaseOrder.id.in_(ids)))).scalars().all()
    by_id = {p.id: p for p in rows}
    return [by_id[i] for i in ids if i in by_id]


async def pairings(db: AsyncSession, invoice: Invoice, po: PurchaseOrder) -> dict[int, int]:
    """{invoice line id: PO item number} from the invoice's latest match with this PO."""
    item_no = {li.id: li.item_number for li in po.line_items}
    mr = (await db.execute(
        select(POMatchResult).options(selectinload(POMatchResult.line_matches))
        .where(POMatchResult.invoice_id == invoice.id, POMatchResult.po_id == po.id)
        .order_by(POMatchResult.created_at.desc(), POMatchResult.id.desc())
    )).scalars().first()
    return {m.invoice_line_item_id: item_no[m.po_line_item_id]
            for m in (mr.line_matches if mr else [])
            if m.invoice_line_item_id and item_no.get(m.po_line_item_id) is not None}


def saved_selection(invoice: Invoice) -> set | None:
    """Lines saved for parking that still exist; None = every line."""
    try:
        ids = set(json.loads(invoice.parking_line_item_ids)) if invoice.parking_line_item_ids else set()
    except (TypeError, ValueError):
        ids = set()
    ids &= {li.id for li in invoice.line_items}
    return ids or None


async def line_groups(db: AsyncSession, invoice: Invoice, pos: list[PurchaseOrder],
                      selected_ids: set | None) -> tuple[list[LineGroup], list[dict]]:
    """(groups, unrouted). A line goes on the item each PO's match paired it with (or a
    PO's only item); lines sharing any such item form one group, because SAP can only
    take the GRs of a PO item once. Unrouted = selected lines no PO carries."""
    pairs = {po.id: await pairings(db, invoice, po) for po in pos}
    single = {po.id: po.line_items[0].item_number for po in pos if len(po.line_items) == 1}
    groups: list[LineGroup] = []
    unrouted: list[dict] = []
    for position, line in enumerate(invoice.line_items, start=1):
        if selected_ids is not None and line.id not in selected_ids:
            continue
        # The match pairs first; a PO's only item only for a line no match paired
        # (one PO "only item" must not pull in the lines of another PO).
        cands = {(po.id, pairs[po.id][line.id]) for po in pos if line.id in pairs[po.id]}
        if not cands:
            cands = {(po.id, single[po.id]) for po in pos if po.id in single}
        if not cands:
            unrouted.append({"line_item_id": line.id, "position": position,
                             "description": (line.description or "").strip(),
                             "amount": float(line.amount or 0)})
            continue
        joined = [g for g in groups if g.cands & cands]
        grp = LineGroup()
        for g in joined:
            groups.remove(g)
            grp.line_ids += g.line_ids
            grp.positions += g.positions
            grp.descriptions += g.descriptions
            grp.quantity += g.quantity
            grp.amount += g.amount
            grp.cands |= g.cands
        grp.line_ids.append(line.id)
        grp.positions.append(position)
        grp.descriptions.append((line.description or "").strip())
        grp.quantity += float(line.quantity or 0)
        grp.amount += float(line.amount or 0)
        grp.cands |= cands
        groups.append(grp)
    groups.sort(key=lambda g: min(g.positions))
    return groups, unrouted


async def open_grs_of(pos: list[PurchaseOrder]) -> dict:
    """fetch_gr_overview for each PO, every GR tagged with its PO. {open, closed, rows, unused}."""
    from app.services.sap_po_service import fetch_gr_overview
    out = {"open": [], "closed": [], "rows": 0, "unused": []}
    for po in pos:
        ov = await asyncio.to_thread(fetch_gr_overview, po.po_number)
        lines = {li.item_number: li for li in po.line_items}
        for g in ov["open"] + ov["closed"]:
            li = lines.get(g["po_item"])
            g.update(po_id=po.id, po_number=po.po_number,
                     description=li.description if li else "", unit=(li.unit if li else "") or "")
        out["open"] += ov["open"]
        out["closed"] += ov["closed"]
        out["rows"] += ov["rows"]
        out["unused"] += ov["unused"]
    return out


async def suggest(db: AsyncSession, invoice: Invoice, pos: list[PurchaseOrder], open_grs: list[dict]) -> list[str]:
    """The GRs the card ticks: per line group, among the open GRs of its PO items, all
    of them when they add up to its quantity, else the only combination that does."""
    from app.services.gr_suggest import grs_on_other_invoices, matching_grs
    rejected = (invoice.sap_wf_status or "").upper() == "REJ" and invoice.sap_doc_status != "posted"
    if invoice.sap_document_number and not rejected:
        return []
    groups, _ = await line_groups(db, invoice, pos, saved_selection(invoice))
    billed, pseudo = {}, []
    for i, grp in enumerate(groups):
        billed[i] = grp.quantity
        pseudo += [{**g, "po_item": i} for g in open_grs if (g["po_id"], g["po_item"]) in grp.cands]
    receipts = json.loads(invoice.srn_list) if invoice.srn_list else None
    return matching_grs(billed, pseudo, await grs_on_other_invoices(db, invoice),
                        invoice.sap_document_number, receipts)


def allocation(groups: list[LineGroup], open_grs: list[dict], ticked: list[str]) -> list[dict]:
    """What the ticked GRs put on each PO, for the review before parking:
    [{po_number, quantity, amount}], amounts at each line group's price."""
    by_key = {g["gr_key"]: g for g in open_grs}
    out: dict[str, dict] = {}
    for grp in groups:
        price = grp.amount / grp.quantity if grp.quantity else 0.0
        for k in ticked:
            g = by_key.get(k)
            if g and (g["po_id"], g["po_item"]) in grp.cands:
                row = out.setdefault(g["po_number"], {"po_number": g["po_number"], "quantity": 0.0, "amount": 0.0})
                row["quantity"] = round(row["quantity"] + g["open_qty"], 3)
                row["amount"] = round(row["amount"] + g["open_qty"] * price, 2)
    return list(out.values())


async def build_goods_items(db: AsyncSession, invoice: Invoice, pos: list[PurchaseOrder], sap_pos: dict,
                            selected_ids: set | None, tax_code: str) -> tuple[list[dict], list[str], bool]:
    """ITEMDATA rows for a goods invoice on several POs: (rows, gr_keys used, chosen
    automatically). Raises ValueError with a message for the user."""
    from app.services.invoice_line_rules import unrouted_lines_message
    from app.services.sap_po_service import fetch_service_grn_refs, split_by_grs

    numbers = ", ".join(p.po_number for p in pos)
    groups, unrouted = await line_groups(db, invoice, pos, selected_ids)
    if unrouted:
        raise ValueError(unrouted_lines_message(unrouted, numbers))
    if not groups:
        raise ValueError("No line items are selected for parking. Select at least one line.")
    item = {}            # (po_id, item) -> SAP PO line
    for po in pos:
        for pl in sap_pos[po.id].get("line_items", []):
            item[(po.id, pl.get("item_number"))] = pl
    po_number = {po.id: po.po_number for po in pos}

    ov = await open_grs_of(pos)
    open_grs = {g["gr_key"]: g for g in ov["open"]}
    auto = invoice.parking_gr_refs is None
    chosen = await suggest(db, invoice, pos, ov["open"]) if auto else json.loads(invoice.parking_gr_refs)
    gone = [k for k in chosen if k not in open_grs]
    if gone:
        raise ValueError("These selected goods receipts are no longer open in SAP (already invoiced or reversed): "
                         f"{', '.join(k.split('/')[1] + '/' + k.split('/')[2] for k in gone)}. "
                         "Refresh the Goods Receipts list and select again.")
    every = set().union(*(g.cands for g in groups))
    stray = sorted({f"{open_grs[k]['po_number']} item {open_grs[k]['po_item']}" for k in chosen
                    if (open_grs[k]["po_id"], open_grs[k]["po_item"]) not in every})
    if stray:
        raise ValueError(f"Goods receipts are ticked for {', '.join(stray)}, but no invoice line is parked on "
                         "them. Untick them or select those lines.")

    refs: dict[int, dict] = {}

    async def ref_of(po_id, item_no):
        if po_id not in refs:
            refs[po_id] = await asyncio.to_thread(fetch_service_grn_refs, po_number[po_id])
        return refs[po_id].get(item_no)

    rows = []
    for grp in groups:
        if grp.quantity <= 0 and any(not item.get(c, {}).get("is_service") for c in grp.cands):
            raise ValueError(f"{grp.label()} has an amount but no quantity. Enter the quantity, then try again.")
        mine = sorted((open_grs[k] for k in chosen if (open_grs[k]["po_id"], open_grs[k]["po_item"]) in grp.cands),
                      key=lambda g: (g["posting_date"], g["gr_key"]))
        base = {"amount": round(grp.amount, 2), "quantity": grp.quantity, "tax_code": tax_code}
        if mine:
            if any(item.get((g["po_id"], g["po_item"]), {}).get("is_service") for g in mine):
                raise ValueError(f"{grp.label()}: service items can't be split over goods receipts.")
            split = split_by_grs({**base, "po_item": f"for {grp.label()}"}, mine)
            for row, g in zip(split, mine):
                pl = item.get((g["po_id"], g["po_item"]), {})
                row.update(po_number=g["po_number"], po_item=g["po_item"], po_unit=pl.get("unit") or "ST")
            rows += split
            continue
        if len(grp.cands) > 1:
            on = ", ".join(sorted(f"{po_number[p]} item {i}" for p, i in grp.cands))
            raise ValueError(f"{grp.label()} can go on {on}. Tick the goods receipts that split it in the "
                             "Goods Receipts card.")
        po_id, item_no = next(iter(grp.cands))
        pl = item.get((po_id, item_no), {})
        row = {**base, "po_number": po_number[po_id], "po_item": item_no, "po_unit": pl.get("unit") or "ST"}
        if pl.get("is_service") or pl.get("gr_based_iv"):
            ref = await ref_of(po_id, item_no)
            if pl.get("is_service"):
                if not (ref and ref.get("sheet_no")):
                    raise ValueError(f"PO {po_number[po_id]} item {item_no} is a service line with no accepted "
                                     "Service Entry Sheet in SAP. Enter and accept the service (ML81N) first.")
                row.update(sheet_no=ref["sheet_no"], sheet_item=ref["sheet_item"])
            else:
                if not (ref and ref.get("ref_doc")):
                    raise ValueError(f"PO {po_number[po_id]} item {item_no} needs a goods receipt before invoicing "
                                     "(GR-based invoice verification). Post the goods receipt (MIGO) first.")
                latest = open_grs.get(f"{ref['ref_doc_year']}/{str(ref['ref_doc']).zfill(10)}/"
                                      f"{str(ref['ref_doc_item']).zfill(4)}")
                left = latest["open_qty"] if latest else 0.0
                if round(grp.quantity - left, 3) > 0.001:
                    raise ValueError(f"PO {po_number[po_id]} item {item_no}: the invoice bills {grp.quantity:g}, but the "
                                     f"latest goods receipt ({ref['ref_doc']}) has only {left:g} open. Tick the goods "
                                     "receipts this invoice covers in the Goods Receipts card.")
                row.update(ref_doc=ref["ref_doc"], ref_doc_year=ref["ref_doc_year"], ref_doc_item=ref["ref_doc_item"])
        rows.append(row)
    return rows, chosen, auto and bool(chosen)


def same_party_problem(pos: list[PurchaseOrder], sap_pos: dict) -> str | None:
    """One SAP invoice has one vendor, one company code and one currency."""
    def norm(v):
        return (v or "").strip().lstrip("0").upper()

    for what, key in (("vendor", "vendor_number"), ("company code", "company_code"), ("currency", "currency")):
        values = {p.po_number: norm(sap_pos[p.id].get(key)) for p in pos}
        if len({v for v in values.values() if v}) > 1:
            shown = ", ".join(f"{n}: {v or '—'}" for n, v in values.items())
            return f"The POs of one invoice must have the same {what} in SAP ({shown})."
    return None


async def invoice_pos(db: AsyncSession, invoice: Invoice) -> list[PurchaseOrder]:
    return await load_pos(db, invoice_po_ids(invoice))
