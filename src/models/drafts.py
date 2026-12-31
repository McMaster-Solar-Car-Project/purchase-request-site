"""Incomplete editor values stay as text. Only the financial models compute money."""

from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.core.business_time import business_time
from src.core.settings import MAX_LINE_ITEMS_PER_RECEIPT, MAX_RECEIPTS, get_settings
from src.db.models import ClaimDraft
from src.models.claims import ClaimError, Receipt, check_amounts

CAD_FEES = ("discount_amount", "hst_gst_amount", "shipping_amount")

type Evidence = Literal["receipt", "proof"]
type Value = Annotated[str, Field(max_length=128, pattern=r"^[^\x00]*$")]
type Label = Annotated[str, Field(max_length=1024, pattern=r"^[^\x00]*$")]


class Fields(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DraftLineItem(Fields):
    id: UUID
    name: Label = ""
    usage: Label = ""
    quantity: Value = "1"
    price: Value = ""


class DraftReceipt(Fields):
    id: UUID
    vendor_name: Label = ""
    purchase_date: Value = ""
    currency: Literal["CAD", "USD"] = "CAD"
    discount_amount: Value = ""
    hst_gst_amount: Value = ""
    shipping_amount: Value = ""
    us_additional_fees: Value = ""
    total_cad_amount: Value = ""
    line_items: list[DraftLineItem] = Field(
        min_length=1, max_length=MAX_LINE_ITEMS_PER_RECEIPT, serialization_alias="items"
    )

    @model_validator(mode="after")
    def distinct_rows(self):
        if len({item.id for item in self.line_items}) != len(self.line_items):
            raise ValueError("Repeated item ID")
        return self


class Attachment(Fields):
    receipt_id: UUID = Field(serialization_alias="invoice_id")
    kind: Evidence


class FileSpec(Attachment):
    size: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class DraftContents(Fields):
    receipts: list[DraftReceipt] = Field(
        max_length=MAX_RECEIPTS, serialization_alias="invoices"
    )

    @model_validator(mode="after")
    def distinct_receipts(self):
        if len({i.id for i in self.receipts}) != len(self.receipts):
            raise ValueError("Repeated receipt ID")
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
    draft_receipt: dict, files: set[str], number: int
) -> tuple[dict, Receipt | None]:
    errors: dict[str, str] = {}
    usd = draft_receipt["currency"] == "USD"
    for kind in ["receipt", "proof"] if usd else ["receipt"]:
        if kind not in files:
            errors[kind] = (
                "Upload the receipt."
                if kind == "receipt"
                else "Upload proof of payment."
            )
    if not draft_receipt["vendor_name"].strip():
        errors["vendor_name"] = "Enter a vendor."
    if not draft_receipt["purchase_date"]:
        errors["purchase_date"] = "Choose a purchase date."
    rows = []
    for item in draft_receipt["line_items"]:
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
            "paid_cad": draft_receipt["total_cad_amount"],
            "us_additional_fees": draft_receipt["us_additional_fees"],
        }
        if usd
        else {field: draft_receipt[field] for field in CAD_FEES}
    )
    result = {"errors": errors, "amount": None, "subtotal": None}
    calculated = None
    try:
        receipt = Receipt.model_validate(
            {
                "number": number,
                "vendor_name": draft_receipt["vendor_name"].strip() or "—",
                "purchase_date": draft_receipt["purchase_date"]
                or business_time().date(),
                "is_usd": usd,
                "line_items": rows,
                **amounts,
            }
        )
        check_amounts(receipt)
        if not any(
            k.endswith((".price", ".quantity"))
            or k in amounts
            or k == "total_cad_amount"
            for k in errors
        ):
            calculated = receipt
            result.update(
                amount=money(receipt.total_cad_amount),
                subtotal=money(receipt.subtotal_amount),
            )
    except ValidationError as exc:
        for issue in exc.errors():
            path = issue["loc"]
            if path[0] == "line_items":
                item = draft_receipt["line_items"][int(path[1])]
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
    except ClaimError as exc:
        if exc.error_code == "missing_cad_amount":
            errors["total_cad_amount"] = "Enter the actual CAD charge."
        elif exc.error_code == "zero_usd_total":
            errors["us_additional_fees"] = (
                "USD subtotal and fees must total more than zero."
            )
        else:
            errors[f"{draft_receipt['line_items'][0]['id']}.price"] = (
                "Subtotal must be below 100,000,000."
            )
    except InvalidOperation:
        errors[f"{draft_receipt['line_items'][0]['id']}.quantity"] = (
            "Check this quantity."
        )
    return result, calculated


def _assess(draft: ClaimDraft | None) -> tuple[dict, list[Receipt]]:
    receipts = []
    minimum = get_settings().minimum_total_cad_amount
    total = Decimal(0)
    previews = {}
    if draft:
        for number, receipt in enumerate(draft.receipts, 1):
            evidence = {
                doc["kind"]
                for doc in draft.attachments
                if doc["receipt_id"] == receipt["id"]
            }
            summary, calculated = preview(receipt, evidence, number)
            previews[receipt["id"]] = summary
            if calculated is not None:
                total += calculated.total_cad_amount
                if not summary["errors"]:
                    receipts.append(calculated)
    remaining = max(Decimal(0), minimum - total)
    return {
        "id": draft.id if draft else None,
        "revision": draft.revision if draft else 0,
        "last_operation_id": draft.last_write["id"]
        if draft and draft.last_write
        else None,
        "receipts": draft.receipts if draft else [],
        "attachments": draft.attachments if draft else [],
        "previews": previews,
        "total": money(total),
        "remaining": money(remaining),
        "minimum": money(minimum),
        "ready": bool(previews) and not remaining and len(receipts) == len(previews),
    }, receipts


def snapshot(draft: ClaimDraft | None) -> dict:
    return _assess(draft)[0]


def validated_claim(draft: ClaimDraft) -> tuple[dict, list[Receipt]]:
    """Return only complete receipts, in the same order used for the preview."""
    DraftContents.model_validate({"receipts": draft.receipts})
    summary, receipts = _assess(draft)
    if not summary["ready"]:
        raise ClaimError(
            "incomplete",
            "Complete each receipt and reach the minimum before reviewing.",
        )
    return summary, receipts
