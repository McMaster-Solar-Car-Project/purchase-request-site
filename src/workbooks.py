import logging
import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from src.core.business_time import business_time
from src.core.settings import MAX_FORMS, MAX_ITEMS_PER_FORM
from src.image_processing import insert_signature_at_cell
from src.models.submissions import Invoice
from src.models.user_info import SubmissionUserInfo

logger = logging.getLogger(__name__)
TEMPLATES = Path(__file__).with_name("excel_templates")


class ExpenseLayout:
    TEMPLATE = TEMPLATES / "expense_report_template.xlsx"
    NAME = "C2"
    DATE = "F2"
    EMAIL = "C3"
    ADDRESS = "F3"
    SIGNATURE = "A34"
    FIRST_ROW = 6
    LAST_ROW = FIRST_ROW + MAX_FORMS - 1
    MIN_ROWS = 10
    PURCHASE_DATE = "B"
    VENDOR = "C"
    USD = "D"
    EXCHANGE_RATE = "E"
    NET_CAD = "F"
    TOTAL_CAD = "G"
    TAX = "H"


class PurchaseLayout:
    TEMPLATE = TEMPLATES / "purchase_request_template.xlsx"
    DATE = "B1"
    CURRENCY = "D1"
    NAME = "B3"
    ETRANSFER_EMAIL = "D3"
    TEAM = "B4"
    VENDOR = "B7"
    EXCHANGE_RATE = "D7"
    ADDRESS = "B67"
    SIGNATURE = "B68"
    FIRST_ROW = 9
    LAST_ROW = FIRST_ROW + MAX_ITEMS_PER_FORM - 1
    MIN_ROWS = 15
    ITEM = "B"
    USAGE = "C"
    QUANTITY = "D"
    UNIT_PRICE = "E"
    LINE_TOTAL = "F"
    SUBTOTAL = "F59"
    TAX_OR_FEES = "F60"
    SHIPPING_OR_USD_TOTAL = "F61"
    TOTAL_CAD = "F62"


def _report_name_component(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name)
    return "".join(word.capitalize() for word in words) or "User"


def _report_filename(report: str, name: str, now: datetime) -> str:
    return (
        f"{now:%B}{now.day}-{now:%Y}-{report}-{_report_name_component(name)[:160]}.xlsx"
    )


@contextmanager
def _template_workbook(
    template_path: str | Path,
    output_path: str | Path,
    receipt_names: set[str] | None = None,
) -> Generator[Workbook]:
    """Load a fresh template and remove partial output if generation fails."""
    with closing(load_workbook(template_path)) as workbook:
        if receipt_names is not None:
            for sheet in workbook.worksheets:
                if sheet.title not in receipt_names:
                    workbook.remove(sheet)
        try:
            yield workbook
            workbook.save(output_path)
        except Exception:
            try:
                Path(output_path).unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    "Failed to remove partial output %s: %s", output_path, exc
                )
            raise


def _hide_unused_rows(
    ws: Worksheet,
    used_count: int,
    *,
    start_row: int,
    end_row: int,
    min_visible_rows: int,
) -> None:
    available_rows = end_row - start_row + 1
    if used_count > available_rows:
        raise ValueError(
            f"{ws.title} has {used_count} entries but only {available_rows} rows"
        )

    first_hidden_row = start_row + max(min_visible_rows, used_count)
    for row in range(start_row, end_row + 1):
        ws.row_dimensions[row].hidden = row >= first_hidden_row


def create_expense_report(
    profile: SubmissionUserInfo,
    receipts: list[Invoice],
    folder: Path,
    *,
    accepted_at: datetime | None = None,
) -> Path:
    layout = ExpenseLayout
    now = business_time(accepted_at)
    output = folder / _report_filename("ExpenseReport", profile.name, now)
    with _template_workbook(layout.TEMPLATE, output) as wb:
        ws = wb.active
        ws[layout.NAME] = profile.name
        ws[layout.DATE] = now.strftime("%Y-%m-%d")
        ws[layout.EMAIL] = profile.email
        ws[layout.ADDRESS] = profile.address
        _write_expense_rows(ws, receipts)
        if not insert_signature_at_cell(ws, folder, layout.SIGNATURE, 200, 60):
            raise ValueError("Could not sign the expense report")
    return output


def _write_expense_rows(ws: Worksheet, receipts: list[Invoice]) -> None:
    layout = ExpenseLayout
    _hide_unused_rows(
        ws,
        len(receipts),
        start_row=layout.FIRST_ROW,
        end_row=layout.LAST_ROW,
        min_visible_rows=layout.MIN_ROWS,
    )
    for row, receipt in enumerate(receipts, start=layout.FIRST_ROW):
        ws[f"{layout.PURCHASE_DATE}{row}"] = receipt.purchase_date
        ws[f"{layout.PURCHASE_DATE}{row}"].number_format = "yyyy-mm-dd"
        ws[f"{layout.VENDOR}{row}"] = receipt.vendor_name
        ws[f"{layout.TOTAL_CAD}{row}"] = receipt.total_cad_amount
        if receipt.is_usd:
            ws[f"{layout.USD}{row}"] = receipt.us_total
            ws[f"{layout.EXCHANGE_RATE}{row}"] = receipt.exchange_rate
            ws[f"{layout.NET_CAD}{row}"] = receipt.total_cad_amount
            ws[f"{layout.TAX}{row}"] = 0
        else:
            ws[f"{layout.NET_CAD}{row}"] = (
                receipt.subtotal_amount - receipt.discount_amount
            )
            ws[f"{layout.TAX}{row}"] = receipt.hst_gst_amount


def create_purchase_request(
    profile: SubmissionUserInfo,
    receipts: list[Invoice],
    folder: Path,
    *,
    accepted_at: datetime | None = None,
) -> Path:
    layout = PurchaseLayout
    output = folder / _report_filename(
        "PurchaseRequest", profile.name, business_time(accepted_at)
    )
    tabs = {f"Receipt{receipt.form_number}" for receipt in receipts}
    with _template_workbook(layout.TEMPLATE, output, tabs) as wb:
        for receipt in receipts:
            tab = f"Receipt{receipt.form_number}"
            if tab not in wb.sheetnames:
                raise ValueError(f"Purchase request template is missing {tab}")
            ws = wb[tab]
            _write_receipt(ws, profile, receipt)
            if not insert_signature_at_cell(ws, folder, layout.SIGNATURE, 280, 70):
                raise ValueError(f"Could not sign {tab}")
    return output


def _write_receipt(
    ws: Worksheet, profile: SubmissionUserInfo, receipt: Invoice
) -> None:
    layout = PurchaseLayout
    _hide_unused_rows(
        ws,
        len(receipt.items),
        start_row=layout.FIRST_ROW,
        end_row=layout.LAST_ROW,
        min_visible_rows=layout.MIN_ROWS,
    )
    ws[layout.DATE] = receipt.purchase_date
    ws[layout.DATE].number_format = "yyyy-mm-dd"
    ws[layout.CURRENCY] = "USD" if receipt.is_usd else "CAD"
    ws[layout.NAME] = profile.name
    ws[layout.ETRANSFER_EMAIL] = profile.e_transfer_email
    ws[layout.TEAM] = profile.team
    ws[layout.VENDOR] = receipt.vendor_name
    ws[layout.ADDRESS] = profile.address

    for row, item in enumerate(receipt.items, start=layout.FIRST_ROW):
        ws[f"{layout.ITEM}{row}"] = item.name
        ws[f"{layout.USAGE}{row}"] = item.usage
        ws[f"{layout.QUANTITY}{row}"] = item.quantity
        ws[f"{layout.UNIT_PRICE}{row}"] = item.unit_price
        ws[f"{layout.LINE_TOTAL}{row}"] = item.total

    if receipt.is_usd:
        ws[layout.EXCHANGE_RATE] = round(receipt.exchange_rate, 4)
        ws[layout.SUBTOTAL] = receipt.subtotal_amount
        ws[layout.TAX_OR_FEES] = receipt.us_additional_fees
        ws[layout.SHIPPING_OR_USD_TOTAL] = receipt.us_total
    else:
        ws[layout.SUBTOTAL] = receipt.subtotal_amount - receipt.discount_amount
        ws[layout.TAX_OR_FEES] = receipt.hst_gst_amount
        ws[layout.SHIPPING_OR_USD_TOTAL] = receipt.shipping_amount
    ws[layout.TOTAL_CAD] = receipt.total_cad_amount
