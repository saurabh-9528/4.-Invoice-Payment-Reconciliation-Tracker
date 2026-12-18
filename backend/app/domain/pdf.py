from io import BytesIO
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.models.core import CreditNote, Customer, Invoice, InvoiceLine, Workspace


def format_inr_label(minor: int) -> str:
    """Format integer paise as readable 'INR X,XX,XXX.XX' label (Helvetica-safe)."""
    neg = minor < 0
    abs_val = abs(minor)
    rupees = abs_val // 100
    paise = abs_val % 100

    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.append(rest)
        grouped = ",".join(reversed(groups)) + "," + last3
    else:
        grouped = s
    prefix = "-INR " if neg else "INR "
    return f"{prefix}{grouped}.{paise:02d}"


def format_qty(quantity_milli: int) -> str:
    """Format milli-units cleanly (e.g. 1000 -> '1', 1500 -> '1.5')."""
    if quantity_milli % 1000 == 0:
        return str(quantity_milli // 1000)
    return f"{quantity_milli / 1000:.3f}".rstrip("0").rstrip(".")


def _format_address(addr: dict[str, Any] | None) -> str:
    if not addr:
        return ""
    parts = [str(v).strip() for v in addr.values() if v]
    return ", ".join(parts)


def render_commercial_invoice_pdf(
    *,
    invoice: Invoice,
    lines: list[InvoiceLine],
    credit_notes: list[CreditNote],
    workspace: Workspace,
    customer: Customer,
) -> bytes:
    """Render an ordinary commercial invoice PDF from frozen snapshots (or draft preview)."""
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"Invoice {invoice.invoice_number or 'DRAFT'}",
        author="Invoice & Payment Reconciliation Tracker",
        invariant=1,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "InvTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=18,
        textColor=colors.HexColor("#102138"),
        spaceAfter=4,
    )
    normal_style = ParagraphStyle(
        "InvNormal",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#142337"),
    )
    muted_style = ParagraphStyle(
        "InvMuted",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        textColor=colors.HexColor("#53647A"),
    )
    right_style = ParagraphStyle(
        "InvRight",
        parent=normal_style,
        alignment=2,
    )
    bold_right_style = ParagraphStyle(
        "InvBoldRight",
        parent=normal_style,
        fontName="Helvetica-Bold",
        alignment=2,
    )

    is_draft = invoice.lifecycle_status == "draft"
    is_void = invoice.lifecycle_status == "void"

    # Issued/Void invoices MUST use frozen snapshots, never current workspace/customer rows
    if is_draft:
        sup = {
            "name": workspace.name,
            "billing_address": workspace.billing_address,
        }
        cust = {
            "name": customer.name,
            "email": customer.email,
            "phone": customer.phone,
            "billing_address": customer.billing_address,
        }
    else:
        sup = invoice.supplier_snapshot or {"name": workspace.name}
        cust = invoice.customer_snapshot or {"name": customer.name}

    elements: list[Any] = []

    if is_draft:
        banner = Table(
            [[Paragraph("<b>DRAFT PREVIEW — NOT ISSUED</b>", normal_style)]],
            colWidths=[174 * mm],
        )
        banner.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEF3C7")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#F59E0B")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        elements.extend([banner, Spacer(1, 6 * mm)])
    elif is_void:
        banner = Table(
            [[Paragraph(f"<b>VOID INVOICE</b> — {invoice.void_reason or 'Voided'}", normal_style)]],
            colWidths=[174 * mm],
        )
        banner.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FEE2E2")),
                    ("BOX", (0, 0), (-1, -1), 0.75, colors.HexColor("#A3182D")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ]
            )
        )
        elements.extend([banner, Spacer(1, 6 * mm)])

    # Header block: Supplier left, Invoice metadata right
    inv_label = invoice.invoice_number or "DRAFT (Unassigned)"
    sup_addr = _format_address(sup.get("billing_address"))
    sup_text = f"<b>{sup.get('name', '')}</b>"
    if sup_addr:
        sup_text += f"<br/>{sup_addr}"

    meta_text = (
        f"<b>Commercial Invoice</b><br/>"
        f"Number: <b>{inv_label}</b><br/>"
        f"Issue Date: {invoice.issue_date or 'Not set'}<br/>"
        f"Due Date: {invoice.due_date or 'Not set'}<br/>"
        f"Currency: {invoice.currency_code}"
    )
    header_tbl = Table(
        [[Paragraph(sup_text, normal_style), Paragraph(meta_text, right_style)]],
        colWidths=[96 * mm, 78 * mm],
    )
    header_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    elements.extend([Paragraph("COMMERCIAL INVOICE", title_style), header_tbl, Spacer(1, 6 * mm)])

    # Billed To block
    cust_addr = _format_address(cust.get("billing_address"))
    cust_lines = [f"<b>Billed To:</b> {cust.get('name', '')}"]
    if cust.get("email"):
        cust_lines.append(f"Email: {cust['email']}")
    if cust.get("phone"):
        cust_lines.append(f"Phone: {cust['phone']}")
    if cust_addr:
        cust_lines.append(cust_addr)
    elements.extend([Paragraph("<br/>".join(cust_lines), normal_style), Spacer(1, 6 * mm)])

    # Line items table (repeats header on multi-page invoices)
    table_data: list[list[Any]] = [
        [
            Paragraph("<b>#</b>", muted_style),
            Paragraph("<b>Description</b>", muted_style),
            Paragraph("<b>Qty</b>", bold_right_style),
            Paragraph("<b>Unit Price</b>", bold_right_style),
            Paragraph("<b>Line Total</b>", bold_right_style),
        ]
    ]
    for ln in lines:
        table_data.append(
            [
                Paragraph(str(ln.line_order), normal_style),
                Paragraph(ln.description.replace("\n", "<br/>"), normal_style),
                Paragraph(format_qty(ln.quantity_milli), right_style),
                Paragraph(format_inr_label(ln.unit_price_minor), right_style),
                Paragraph(format_inr_label(ln.line_total_minor), right_style),
            ]
        )

    items_tbl = Table(
        table_data,
        colWidths=[10 * mm, 88 * mm, 18 * mm, 29 * mm, 29 * mm],
        repeatRows=1,
    )
    items_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
                ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.HexColor("#DDE4EC")),
                ("LINEBELOW", (0, 1), (-1, -1), 0.4, colors.HexColor("#DDE4EC")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.extend([items_tbl, Spacer(1, 6 * mm)])

    # Totals summary
    cn_applied = sum(cn.amount_minor for cn in credit_notes if cn.status == "issued")
    net_due = max(0, invoice.total_minor - cn_applied) if invoice.lifecycle_status == "issued" else invoice.total_minor

    totals_rows = [
        [Paragraph("Subtotal", muted_style), Paragraph(format_inr_label(invoice.subtotal_minor), right_style)],
        [Paragraph("<b>Invoice Total</b>", normal_style), Paragraph(format_inr_label(invoice.total_minor), bold_right_style)],
    ]
    if cn_applied > 0:
        totals_rows.append(
            [Paragraph("Credit Notes Applied", muted_style), Paragraph(f"-{format_inr_label(cn_applied)}", right_style)]
        )
        totals_rows.append(
            [Paragraph("<b>Balance Due</b>", normal_style), Paragraph(format_inr_label(net_due), bold_right_style)]
        )

    totals_tbl = Table(totals_rows, colWidths=[124 * mm, 50 * mm])
    totals_tbl.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, -1), (-1, -1), 0.75, colors.HexColor("#102138")),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    elements.append(totals_tbl)

    doc.build(elements)
    return buf.getvalue()


def render_payment_receipt_pdf(
    *,
    invoice: Invoice,
    payments: list[dict[str, Any]],
    workspace: Workspace,
    customer: Customer,
) -> bytes:
    """Render an invoice-scoped payment receipt PDF from frozen snapshots.

    Customer-visible allowlist only: invoice number, frozen supplier and
    customer names, currency, each contributing receipt's date, and the
    amount applied to this invoice. The total is labelled as payment applied
    to this invoice. Full split-receipt totals, bank references, internal
    IDs, and audit data are never shown.
    """
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"Payment Receipt — Invoice {invoice.invoice_number or ''}",
        author="Invoice & Payment Reconciliation Tracker",
        invariant=1,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "RcptTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=18,
        textColor=colors.HexColor("#102138"),
        spaceAfter=4,
    )
    normal_style = ParagraphStyle(
        "RcptNormal",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9.5,
        leading=13,
        textColor=colors.HexColor("#142337"),
    )
    muted_style = ParagraphStyle(
        "RcptMuted",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=12,
        textColor=colors.HexColor("#53647A"),
    )
    right_style = ParagraphStyle(
        "RcptRight",
        parent=normal_style,
        alignment=2,
    )
    bold_right_style = ParagraphStyle(
        "RcptBoldRight",
        parent=normal_style,
        fontName="Helvetica-Bold",
        alignment=2,
    )

    # Issued invoices always carry frozen issue-time snapshots.
    sup = invoice.supplier_snapshot or {"name": workspace.name}
    cust = invoice.customer_snapshot or {"name": customer.name}

    elements: list[Any] = []
    elements.append(Paragraph("PAYMENT RECEIPT", title_style))

    # Header block: supplier (issuer) left, receipt metadata right.
    sup_addr = _format_address(sup.get("billing_address"))
    sup_text = f"<b>{sup.get('name', '')}</b>"
    if sup_addr:
        sup_text += f"<br/>{sup_addr}"

    total_minor = sum(int(p["amount_minor"]) for p in payments)
    meta_text = (
        f"<b>Payment Receipt</b><br/>"
        f"Invoice: <b>{invoice.invoice_number or 'Not set'}</b><br/>"
        f"Currency: {invoice.currency_code}<br/>"
        f"Payment Applied to This Invoice: {format_inr_label(total_minor)}"
    )
    header_tbl = Table(
        [[Paragraph(sup_text, normal_style), Paragraph(meta_text, right_style)]],
        colWidths=[96 * mm, 78 * mm],
    )
    header_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    elements.extend([header_tbl, Spacer(1, 6 * mm)])

    # Paid-by block from the frozen customer snapshot.
    cust_addr = _format_address(cust.get("billing_address"))
    cust_lines = [f"<b>Paid By:</b> {cust.get('name', '')}"]
    if cust.get("email"):
        cust_lines.append(f"Email: {cust['email']}")
    if cust.get("phone"):
        cust_lines.append(f"Phone: {cust['phone']}")
    if cust_addr:
        cust_lines.append(cust_addr)
    elements.extend([Paragraph("<br/>".join(cust_lines), normal_style), Spacer(1, 6 * mm)])

    # Payment lines: one row per contributing receipt, showing only the amount
    # applied to this invoice (never a full split-receipt total).
    table_data: list[list[Any]] = [
        [
            Paragraph("<b>Receipt Date</b>", muted_style),
            Paragraph("<b>Amount Applied to This Invoice</b>", bold_right_style),
        ]
    ]
    for p in payments:
        table_data.append(
            [
                Paragraph(p["receipt_date"].isoformat(), normal_style),
                Paragraph(format_inr_label(int(p["amount_minor"])), right_style),
            ]
        )
    table_data.append(
        [
            Paragraph("<b>Total Payment Applied to This Invoice</b>", normal_style),
            Paragraph(f"<b>{format_inr_label(total_minor)}</b>", bold_right_style),
        ]
    )

    items_tbl = Table(
        table_data,
        colWidths=[120 * mm, 54 * mm],
        repeatRows=1,
    )
    items_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F1F5F9")),
                ("LINEBELOW", (0, 0), (-1, 0), 0.75, colors.HexColor("#DDE4EC")),
                ("LINEBELOW", (0, 1), (-1, -1), 0.4, colors.HexColor("#DDE4EC")),
                ("LINEABOVE", (0, -1), (-1, -1), 0.75, colors.HexColor("#102138")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elements.append(items_tbl)

    doc.build(elements)
    return buf.getvalue()
