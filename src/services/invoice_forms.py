"""Read the dashboard's numbered multipart fields into invoices and attachments."""

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from pydantic import ValidationError
from starlette.datastructures import FormData, UploadFile

from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM
from src.models.submissions import Invoice, SubmissionLineItem

ITEM_FIELD = re.compile(r"item_(name|usage|quantity|price)_(\d+)_(\d+)")
CAD_FEES = ("discount_amount", "hst_gst_amount", "shipping_amount")


class SubmissionError(Exception):
    """A batch that can be corrected and retried before delivery."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


@dataclass(frozen=True)
class InvoiceForm:
    number: (
        int  # Consecutive receipt number. Invoice.form_number preserves the input slot.
    )
    invoice: Invoice
    receipt: UploadFile
    proof: UploadFile | None


def _text(value: object, default: str = "") -> str:
    return value.strip() if isinstance(value, str) else default


def _upload(value: object) -> UploadFile | None:
    return value if isinstance(value, UploadFile) and value.filename else None


def _item_numbers(data: FormData) -> dict[int, set[int]]:
    """Ignore the default quantity of 1 in otherwise blank rows."""
    rows: dict[int, set[int]] = defaultdict(set)
    for key, value in data.items():
        match = ITEM_FIELD.fullmatch(key)
        text = _text(value)
        if not match or not text:
            continue
        field, form, item = match.groups()
        if field == "quantity" and text == "1":
            continue
        if 1 <= int(form) <= MAX_FORMS:
            rows[int(form)].add(int(item))
    return rows


def _items(data: FormData, number: int, rows: set[int]) -> list[SubmissionLineItem]:
    if not rows:
        raise SubmissionError("invalid_items", f"Invoice {number} has no items")
    if min(rows) < 1 or max(rows) > MAX_ITEMS_PER_FORM:
        raise SubmissionError(
            "too_many_items", f"Invalid row number on invoice {number}"
        )

    items = []
    for row in sorted(rows):
        fields = {
            field: _text(data.get(f"item_{field}_{number}_{row}"))
            for field in ("name", "usage", "quantity", "price")
        }
        if not all(fields.values()):
            raise SubmissionError(
                "invalid_items", f"Invoice {number}, row {row} is incomplete"
            )
        fields["unit_price"] = fields.pop("price")
        try:
            items.append(SubmissionLineItem.model_validate(fields))
        except ValidationError as exc:
            raise SubmissionError(
                "invalid_items", f"Invalid invoice {number}, row {row}"
            ) from exc
    return items


def _parse_invoice(
    data: FormData, number: int, rows: set[int], receipt_number: int
) -> InvoiceForm | None:
    def field(name: str, default: str = "") -> str:
        return _text(data.get(f"{name}_{number}"), default)

    vendor = field("vendor_name")
    currency = field("currency", "CAD")
    receipt = _upload(data.get(f"invoice_file_{number}"))
    proof = _upload(data.get(f"proof_of_payment_{number}"))
    if not vendor:
        other_fields = ("purchase_date", *CAD_FEES, "us_additional_fees")
        if (
            rows
            or receipt
            or proof
            or currency != "CAD"
            or any(field(name) for name in other_fields)
        ):
            raise SubmissionError(
                "missing_vendor", f"Invoice {number} is missing its vendor"
            )
        return None

    if currency not in {"CAD", "USD"} or not receipt:
        raise SubmissionError(
            "invalid_submission", f"Check invoice {number} currency and receipt"
        )
    if currency == "USD" and not proof:
        raise SubmissionError(
            "invalid_submission", f"Invoice {number} needs proof of payment"
        )

    # CAD purchases are calculated from items. USD purchases use the bank charge.
    amounts = (
        {
            "paid_cad": field("total_cad_amount"),
            "us_additional_fees": field("us_additional_fees"),
        }
        if currency == "USD"
        else {name: field(name) for name in CAD_FEES}
    )
    try:
        invoice = Invoice.model_validate(
            {
                "form_number": number,
                "vendor_name": vendor,
                "purchase_date": field("purchase_date"),
                "is_usd": currency == "USD",
                "items": _items(data, number, rows),
                **amounts,
            }
        )
        check_amounts(invoice)
    except (ValidationError, InvalidOperation) as exc:
        raise SubmissionError(
            "invalid_submission", f"Invalid invoice {number}"
        ) from exc

    return InvoiceForm(
        receipt_number, invoice, receipt, proof if invoice.is_usd else None
    )


def check_amounts(invoice: Invoice) -> None:
    number = invoice.form_number
    # Calculated subtotals have the same eight whole digits as posted money fields.
    if invoice.subtotal_amount >= Decimal("100000000"):
        raise SubmissionError(
            "invalid_submission", f"Invoice {number} subtotal is too large"
        )
    if invoice.is_usd and invoice.paid_cad <= 0:
        raise SubmissionError(
            "missing_cad_amount", f"Invoice {number} needs its Canadian amount"
        )
    if invoice.is_usd and invoice.us_total <= 0:
        raise SubmissionError(
            "zero_usd_total", f"Invoice {number} has a zero USD total"
        )


def parse_invoices(data: FormData, minimum_cad: Decimal) -> list[InvoiceForm]:
    rows = _item_numbers(data)
    forms = []
    for number in range(1, MAX_FORMS + 1):
        form = _parse_invoice(data, number, rows[number], len(forms) + 1)
        if form:
            forms.append(form)
    if not forms:
        raise SubmissionError("no_forms", "No invoices were submitted")
    total = sum(form.invoice.total_cad_amount for form in forms)
    if total < minimum_cad:
        raise SubmissionError(
            "below_minimum", f"Submission below minimum: ${total:.2f} CAD"
        )
    return forms
