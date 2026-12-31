"""Incomplete editor values stay as text. Only the financial models compute money."""

from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.core.business_time import business_time
from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM, get_settings
from src.db.models import ClaimDraft
from src.models.submissions import Invoice, SubmissionError, check_amounts

CAD_FEES = ("discount_amount", "hst_gst_amount", "shipping_amount")

type Evidence = Literal["receipt", "proof"]
type Value = Annotated[str, Field(max_length=128, pattern=r"^[^\x00]*$")]
type Label = Annotated[str, Field(max_length=1024, pattern=r"^[^\x00]*$")]


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Item(Fields):
    id: UUID
    name: Label = ""
    usage: Label = ""
    quantity: Value = "1"
    price: Value = ""


class Purchase(Fields):
    id: UUID
    vendor_name: Label = ""
    purchase_date: Value = ""
    currency: Literal["CAD", "USD"] = "CAD"
    discount_amount: Value = ""
    hst_gst_amount: Value = ""
    shipping_amount: Value = ""
    us_additional_fees: Value = ""
    total_cad_amount: Value = ""
    items: list[Item] = Field(min_length=1, max_length=MAX_ITEMS_PER_FORM)

    @model_validator(mode="after")
    def distinct_rows(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("Repeated item ID")
        return self


class Attachment(Fields):
    invoice_id: UUID
    kind: Evidence


class FileSpec(Attachment):
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DraftContents(Fields):
    invoices: list[Purchase] = Field(max_length=MAX_FORMS)

    @model_validator(mode="after")
    def distinct_invoices(self):
        if len({i.id for i in self.invoices}) != len(self.invoices):
            raise ValueError("Repeated invoice ID")
        return self


class Review(Fields):
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


def money(amount: Decimal) -> str:
    # Item subtotals and previously accepted claims may include fractional cents.
    return (
        format(amount, ".2f")
        if amount == amount.quantize(Decimal("0.01"))
        else format(amount.normalize(), "f")
    )


def preview(
    purchase: dict, files: set[str], number: int
) -> tuple[dict, Invoice | None]:
    errors: dict[str, str] = {}
    usd = purchase["currency"] == "USD"
    for kind in ["receipt", "proof"] if usd else ["receipt"]:
        if kind not in files:
            errors[kind] = (
                "Upload the receipt."
                if kind == "receipt"
                else "Upload proof of payment."
            )
    if not purchase["vendor_name"].strip():
        errors["vendor_name"] = "Enter a vendor."
    if not purchase["purchase_date"]:
        errors["purchase_date"] = "Choose a purchase date."
    rows = []
    for item in purchase["items"]:
        for key in ("name", "usage", "quantity", "price"):
            if not item[key].strip():
                errors[f"{item['id']}.{key}"] = "Complete this field."
        rows.append(
            {
                "name": item["name"].strip() or "—",
                "usage": item["usage"].strip() or "—",
                "quantity": item["quantity"].strip(),
                "unit_price": item["price"].strip(),
            }
        )
    amounts = (
        {
            "paid_cad": purchase["total_cad_amount"],
            "us_additional_fees": purchase["us_additional_fees"],
        }
        if usd
        else {field: purchase[field] for field in CAD_FEES}
    )
    result = {"errors": errors, "amount": None, "subtotal": None}
    calculated = None
    try:
        invoice = Invoice.model_validate(
            {
                "form_number": number,
                "vendor_name": purchase["vendor_name"].strip() or "—",
                "purchase_date": purchase["purchase_date"] or business_time().date(),
                "is_usd": usd,
                "items": rows,
                **amounts,
            }
        )
        check_amounts(invoice)
        if not any(
            k.endswith((".price", ".quantity"))
            or k in amounts
            or k == "total_cad_amount"
            for k in errors
        ):
            calculated = invoice
            result.update(
                amount=money(invoice.total_cad_amount),
                subtotal=money(invoice.subtotal_amount),
            )
    except ValidationError as exc:
        for issue in exc.errors():
            path = issue["loc"]
            if path[0] == "items":
                item = purchase["items"][int(path[1])]
                field = "price" if path[2] == "unit_price" else path[2]
                errors[f"{item['id']}.{field}"] = (
                    "Use a positive whole quantity."
                    if field == "quantity"
                    else "Use a nonnegative price with up to eight decimal places."
                )
            elif path[0] == "purchase_date":
                errors["purchase_date"] = (
                    "Choose a valid date no later than today in Toronto."
                )
            else:
                errors[
                    "total_cad_amount" if path[0] == "paid_cad" else str(path[0])
                ] = "Enter a nonnegative amount with up to eight decimal places."
    except SubmissionError as exc:
        if exc.error_code == "missing_cad_amount":
            errors["total_cad_amount"] = "Enter the actual CAD charge."
        elif exc.error_code == "zero_usd_total":
            errors["us_additional_fees"] = (
                "USD subtotal and fees must total more than zero."
            )
        else:
            errors[f"{purchase['items'][0]['id']}.price"] = (
                "Subtotal must be below 100,000,000."
            )
    except InvalidOperation:
        errors[f"{purchase['items'][0]['id']}.quantity"] = "Check this quantity."
    return result, calculated


def _assess(draft: ClaimDraft | None) -> tuple[dict, list[Invoice]]:
    invoices = []
    minimum = get_settings().minimum_total_cad_amount
    total = Decimal(0)
    previews = {}
    if draft:
        for number, invoice in enumerate(draft.invoices, 1):
            evidence = {
                doc["kind"]
                for doc in draft.attachments
                if doc["invoice_id"] == invoice["id"]
            }
            summary, calculated = preview(invoice, evidence, number)
            previews[invoice["id"]] = summary
            if calculated is not None:
                total += calculated.total_cad_amount
                if not summary["errors"]:
                    invoices.append(calculated)
    remaining = max(Decimal(0), minimum - total)
    return {
        "id": draft.id if draft else None,
        "revision": draft.revision if draft else 0,
        "last_operation_id": draft.last_write["id"]
        if draft and draft.last_write
        else None,
        "invoices": draft.invoices if draft else [],
        "attachments": draft.attachments if draft else [],
        "previews": previews,
        "total": money(total),
        "remaining": money(remaining),
        "minimum": money(minimum),
        "ready": bool(previews) and not remaining and len(invoices) == len(previews),
    }, invoices


def snapshot(draft: ClaimDraft | None) -> dict:
    return _assess(draft)[0]


def validated_claim(draft: ClaimDraft) -> tuple[dict, list[Invoice]]:
    """Return only complete invoices, in the same order used for the preview."""
    DraftContents.model_validate({"invoices": draft.invoices})
    summary, invoices = _assess(draft)
    if not summary["ready"]:
        raise SubmissionError(
            "incomplete",
            "Complete each receipt and reach the minimum before reviewing.",
        )
    return summary, invoices
