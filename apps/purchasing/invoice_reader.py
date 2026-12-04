"""Read a supplier invoice (PDF or photo) with Claude: supplier, invoice no., date, currency, lines, totals.

The result goes through the same matching and check page as a sheet (table_import), so the person checks and
confirms every line before anything is added; nothing is put in stock from here. Needs ANTHROPIC_API_KEY in the
server environment (optional ANTHROPIC_INVOICE_MODEL); one invoice costs a few cents.
"""

import base64
import json
import os
from decimal import Decimal, InvalidOperation

from .table_import import SheetRow

MODEL = "claude-opus-5-5"
MAX_BYTES = 30 * 1024 * 1024
MEDIA = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webp": "image/webp", ".gif": "image/gif"}

PROMPT = """This is a supplier invoice, order confirmation, order summary (possibly a screenshot of a web shop or e-mail) or receipt for LEGO products bought by a LEGO reseller \
(BeHobby, Belgium). Read it and return the JSON described by the schema.

- supplier: the seller's company or shop name, as printed.
- invoice_no / order_no / invoice_date (YYYY-MM-DD) / currency (ISO code, e.g. EUR, GBP, USD).
- lines: one per product line. Copy the description. Fill set_number when the line is a LEGO set (e.g. 75367 \
or 75367-1), ean when an EAN/GTIN barcode number is printed, item_no when a BrickLink-style part or minifig number \
is printed (e.g. 3001, sw0001a), colour only for loose parts. item_type: S set, P part, M minifig, G gear, B book, \
I instructions, or "" when unsure. quantity: units. unit_price_excl_vat: price per unit without VAT, after line \
discounts; if the invoice only shows prices incl. VAT, take the VAT out with the rate on the invoice.
- Leave out lines that are not products (shipping, payment fees, deposits, totals): put shipping in shipping_excl_vat \
and payment or other fees in fees_excl_vat.
- goods_total_excl_vat: the total of the product lines without VAT, as on the invoice when it is printed.
- vat_rate: the main VAT rate in % (0 when none, e.g. margin scheme or private seller).
- Use null for anything that is not on the document. Never guess numbers."""

SCHEMA = {
    "type": "object",
    "properties": {
        "supplier": {"type": ["string", "null"]},
        "invoice_no": {"type": ["string", "null"]},
        "order_no": {"type": ["string", "null"]},
        "invoice_date": {"type": ["string", "null"]},
        "currency": {"type": ["string", "null"]},
        "goods_total_excl_vat": {"type": ["number", "null"]},
        "shipping_excl_vat": {"type": ["number", "null"]},
        "fees_excl_vat": {"type": ["number", "null"]},
        "vat_rate": {"type": ["number", "null"]},
        "lines": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "description": {"type": "string"},
                "item_type": {"type": "string"},
                "set_number": {"type": ["string", "null"]},
                "item_no": {"type": ["string", "null"]},
                "ean": {"type": ["string", "null"]},
                "colour": {"type": ["string", "null"]},
                "quantity": {"type": "number"},
                "unit_price_excl_vat": {"type": ["number", "null"]},
            },
            "required": ["description", "item_type", "set_number", "item_no", "ean", "colour", "quantity",
                         "unit_price_excl_vat"],
            "additionalProperties": False,
        }},
    },
    "required": ["supplier", "invoice_no", "order_no", "invoice_date", "currency", "goods_total_excl_vat",
                 "shipping_excl_vat", "fees_excl_vat", "vat_rate", "lines"],
    "additionalProperties": False,
}


class InvoiceError(ValueError):
    pass


def media_type(name: str, data: bytes) -> str:
    if data[:4] == b"%PDF":
        return "application/pdf"
    ext = os.path.splitext(name.lower())[1]
    if ext not in MEDIA:
        raise InvoiceError("Upload the invoice as a PDF or a photo (JPG, PNG, WebP)")
    return MEDIA[ext]


def read(name: str, data: bytes, client=None, *, user=None, shop=None) -> dict:
    """The invoice as a dict (see SCHEMA). Every answer is logged with its tokens and cost (core.AiUsage); the log
    row's id comes back as invoice["_usage_id"] so the purchase can be linked to it."""
    if len(data) > MAX_BYTES:
        raise InvoiceError("The file is too big (max 30 MB)")
    kind = media_type(name, data)
    if client is None:
        if not os.environ.get("ANTHROPIC_API_KEY"):
            raise InvoiceError("Reading invoices needs an Anthropic API key on the server (ANTHROPIC_API_KEY)")
        import anthropic

        client = anthropic.Anthropic()
    import anthropic

    source = {"type": "base64", "media_type": kind, "data": base64.standard_b64encode(data).decode()}
    block = {"type": "document" if kind == "application/pdf" else "image", "source": source}
    try:
        response = client.beta.messages.create(
            model=os.environ.get("ANTHROPIC_INVOICE_MODEL", MODEL),
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
            messages=[{"role": "user", "content": [block, {"type": "text", "text": PROMPT}]}],
        )
    except anthropic.AuthenticationError:
        raise InvoiceError("The Anthropic API key on the server is not accepted") from None
    except anthropic.RateLimitError:
        raise InvoiceError("The invoice reader is busy: try again in a minute") from None
    except anthropic.BadRequestError as exc:
        raise InvoiceError(f"The invoice could not be read: {exc.message}") from None
    except anthropic.APIStatusError as exc:
        raise InvoiceError(f"The invoice reader answered {exc.status_code}: try again later") from None
    except anthropic.APIConnectionError:
        raise InvoiceError("The invoice reader can't be reached: try again later") from None
    from apps.core import ai_usage

    problem = None
    if response.stop_reason == "refusal":
        problem = "The invoice reader declined this document"
    elif response.stop_reason == "max_tokens":
        problem = "This invoice is too long to read in one go: split the PDF"
    invoice = None
    if problem is None:
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            invoice = json.loads(text)
        except ValueError:
            problem = "The invoice reader gave no usable answer: try again"
    logged = ai_usage.record(response, feature="invoice", shop=shop, user=user,
                             note=name if problem is None else f"{name}: {problem}", ok=problem is None)
    if problem:
        raise InvoiceError(problem)
    if isinstance(invoice, dict) and logged is not None:
        invoice["_usage_id"] = logged.pk
    return invoice


def _num(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.0001"))
    except InvalidOperation:
        return None


def sheet_rows(invoice: dict) -> list[SheetRow]:
    """The invoice lines as sheet rows for table_import.match (EAN first, then set or item number)."""
    rows = []
    for n, line in enumerate(invoice.get("lines") or [], start=1):
        set_no = (line.get("set_number") or "").strip()
        item_no = (line.get("item_no") or "").strip()
        item_type = (line.get("item_type") or "").strip().upper()[:1]
        if set_no and not item_no:
            item_no, item_type = set_no, item_type or "S"
        price = _num(line.get("unit_price_excl_vat"))
        qty = _num(line.get("quantity"))
        rows.append(SheetRow(line=n, values={
            "type": item_type, "number": item_no or (line.get("ean") or "").strip() or (line.get("description") or "?")[:60],
            "ean": (line.get("ean") or "").strip(), "name": (line.get("description") or "")[:300],
            "color": (line.get("colour") or "").strip(), "condition": "N",
            "quantity": str(int(qty)) if qty is not None and qty == qty.to_integral_value() else str(qty or ""),
            "paid": "" if price is None else str(price),
        }))
    return rows


def money(invoice: dict, key: str) -> Decimal | None:
    return _num(invoice.get(key))


def prepare(purchase, invoice: dict, *, new: bool, file_name: str = "") -> int:
    """Fill the purchase from the invoice (a new purchase gets its details; an existing one adds the goods to its
    invoice total) and add shipping and fees as extra costs on the receipt about to come in. Returns that receipt."""
    from datetime import date

    from django.db.models import Max

    from .models import PurchaseCost, Supplier

    receipt = (purchase.lines.aggregate(n=Max("receipt_no"))["n"] or 0) + 1
    currency = (invoice.get("currency") or purchase.currency or "EUR").upper()[:3]
    goods = money(invoice, "goods_total_excl_vat")
    if goods is None:
        goods = sum(((_num(l.get("unit_price_excl_vat")) or 0) * (_num(l.get("quantity")) or 0)
                     for l in invoice.get("lines") or []), Decimal(0))
    supplier = (invoice.get("supplier") or "").strip()[:200]
    invoice_no = (invoice.get("invoice_no") or "").strip()[:100]
    if new:
        if supplier:
            purchase.supplier = Supplier.objects.get_or_create(name=supplier)[0]
        try:
            purchase.purchase_date = date.fromisoformat(invoice.get("invoice_date") or "")
        except ValueError:
            pass
        purchase.currency = currency
        purchase.invoice_no = invoice_no or purchase.invoice_no
        purchase.supplier_order_no = (invoice.get("order_no") or "").strip()[:100] or purchase.supplier_order_no
        purchase.description = purchase.description or f"Invoice {invoice_no or file_name} {supplier}".strip()[:300]
        purchase.invoice_total = goods
    else:
        if currency != purchase.currency:
            raise InvoiceError(f"The invoice is in {currency}, this purchase in {purchase.currency}: "
                               "start a new purchase for it")
        if purchase.invoice_total is not None:
            purchase.invoice_total += goods
        purchase.invoice_no = purchase.invoice_no or invoice_no
        purchase.notes = (purchase.notes + f"\nReceipt {receipt}: invoice {invoice_no or file_name} {supplier}").strip()
    purchase.notes = (purchase.notes + f"\nRead by BeSync from {file_name or 'the invoice'}: check the lines.").strip()
    purchase.save()
    for kind, what, key in [(PurchaseCost.Kind.SHIPPING, "Shipping", "shipping_excl_vat"),
                            (PurchaseCost.Kind.FEE, "Fees", "fees_excl_vat")]:
        amount = money(invoice, key)
        if amount and amount > 0:
            PurchaseCost.objects.create(purchase=purchase, kind=kind, receipt_no=receipt, amount=amount,
                                        description=f"{what} (invoice {invoice_no})".strip()[:200])
    return receipt
