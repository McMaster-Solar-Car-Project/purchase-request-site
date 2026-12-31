"""Shared Pydantic models for purchase request submissions.

These models represent a validated submission payload used across the
dashboard router, data processing (Excel generation), Google Drive/Sheets
clients, and tests.
"""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from src.core.business_time import business_time


class SubmissionError(Exception):
    """A batch that can be corrected and retried before delivery."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _blank_to_zero(value: object) -> object:
    if value is None:
        return 0
    if isinstance(value, str) and not value.strip():
        return 0
    return value


NonNegDecimal = Annotated[
    Decimal,
    BeforeValidator(_blank_to_zero),
    Field(ge=0, max_digits=16, decimal_places=8),
]
PositiveInt = Annotated[int, BeforeValidator(_blank_to_zero), Field(gt=0)]


class SubmissionLineItem(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1)
    usage: str = Field(min_length=1)
    quantity: PositiveInt
    unit_price: NonNegDecimal

    @property
    def total(self) -> Decimal:
        return self.unit_price * self.quantity


class Invoice(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    form_number: int = Field(ge=1)
    vendor_name: str = Field(min_length=1)
    purchase_date: date
    is_usd: bool
    items: list[SubmissionLineItem] = Field(min_length=1)
    discount_amount: NonNegDecimal = Decimal(0)
    hst_gst_amount: NonNegDecimal = Decimal(0)
    shipping_amount: NonNegDecimal = Decimal(0)
    us_additional_fees: NonNegDecimal = Decimal(0)
    paid_cad: NonNegDecimal = Decimal(0)  # Actual bank charge for a USD invoice.

    @property
    def subtotal_amount(self) -> Decimal:
        """Keep fractional cents until all charges and discounts are included."""
        return sum((item.total for item in self.items), start=Decimal(0))

    @property
    def total_cad_amount(self) -> Decimal:
        """Round each receipt's payable amount once, before summing the claim."""
        total = (
            self.paid_cad
            if self.is_usd
            else (
                self.subtotal_amount
                - self.discount_amount
                + self.hst_gst_amount
                + self.shipping_amount
            )
        )
        return max(Decimal(0), total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @field_validator("purchase_date")
    @classmethod
    def purchase_date_cannot_be_in_future(cls, value: date) -> date:
        if value > business_time().date():
            raise ValueError("Purchase date cannot be in the future")
        return value

    @property
    def us_total(self) -> Decimal:
        """Total USD paid (subtotal plus any additional fees/taxes/tariffs)."""
        return (
            self.subtotal_amount + self.us_additional_fees
            if self.is_usd
            else Decimal(0)
        )

    @property
    def exchange_rate(self) -> Decimal:
        if self.us_total <= 0 or self.paid_cad <= 0:
            return Decimal(0)
        return self.paid_cad / self.us_total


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
