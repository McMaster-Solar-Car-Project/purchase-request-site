import logging
import re
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.reader.excel import ExcelReader
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from src.core.settings import (
    EXCEL_ITEM_END_ROW,
    EXCEL_ITEM_START_ROW,
    EXPENSE_REPORT_END_ROW,
    EXPENSE_REPORT_MIN_ROWS,
    EXPENSE_REPORT_START_ROW,
    MIN_EXCEL_ITEM_ROWS,
)
from src.image_processing import insert_signature_at_cell
from src.models.submissions import Invoice
from src.models.user_info import SubmissionUserInfo

logger = logging.getLogger(__name__)


def _report_name_component(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name)
    return "".join(word.capitalize() for word in words) or "User"


def _report_filename(report: str, name: str, now: datetime) -> str:
    return f"{now:%B}{now.day}-{now:%Y}-{report}-{_report_name_component(name)}.xlsx"


class _ReceiptTemplateReader(ExcelReader):
    def __init__(self, path: str | Path, receipt_names: set[str]):
        super().__init__(path)
        self.receipt_names = receipt_names

    def read_worksheets(self) -> None:
        # Print areas and other sheet-local names refer to the original tab indices.
        # When present, let openpyxl bind them before dropping any unused tabs.
        if not self.parser.defined_names:
            self.parser.sheets = [
                sheet
                for sheet, rel in self.parser.find_sheets()
                if sheet.name in self.receipt_names or rel.Type.endswith("/chartsheet")
            ]
        super().read_worksheets()

    def load(self) -> Workbook:
        try:
            self.read()
        finally:
            self.archive.close()
        for ws in self.wb.worksheets:
            if ws.title not in self.receipt_names:
                self.wb.remove(ws)
        return self.wb


@contextmanager
def _template_workbook(
    template_path: str | Path,
    output_path: str | Path,
    receipt_names: set[str] | None = None,
) -> Generator[Workbook]:
    """Load a fresh template and remove partial output if generation fails."""
    if receipt_names is None:
        workbook = load_workbook(template_path)
    else:
        workbook = _ReceiptTemplateReader(template_path, receipt_names).load()
    with closing(workbook):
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
    session_folder: str,
    user_info: SubmissionUserInfo,
    submitted_forms: list[Invoice],
) -> bool:
    """Copy the expense report template to the session folder and populate with user data."""
    template_path = "src/excel_templates/expense_report_template.xlsx"
    now = datetime.now()
    output_path = Path(session_folder) / _report_filename(
        "ExpenseReport", user_info.name, now
    )

    try:
        with _template_workbook(template_path, output_path) as wb:
            ws = wb.active
            ws["C2"] = user_info.name
            ws["F2"] = now.strftime("%Y-%m-%d")
            ws["C3"] = user_info.email
            ws["F3"] = user_info.address

            populate_expense_rows_from_submitted_forms(ws, submitted_forms)
            _hide_unused_rows(
                ws,
                len(submitted_forms),
                start_row=EXPENSE_REPORT_START_ROW,
                end_row=EXPENSE_REPORT_END_ROW,
                min_visible_rows=EXPENSE_REPORT_MIN_ROWS,
            )

            if not insert_signature_at_cell(ws, session_folder, "A34", 200, 60):
                raise ValueError("Could not sign the expense report")

        return True
    except Exception:
        logger.exception("Failed to create expense report")
        return False


def populate_expense_rows_from_submitted_forms(
    ws: Worksheet, submitted_forms: list[Invoice]
) -> None:
    """Populate expense report rows from submitted form data."""
    for row, form in enumerate(submitted_forms, start=EXPENSE_REPORT_START_ROW):
        ws[f"B{row}"] = form.purchase_date
        ws[f"B{row}"].number_format = "yyyy-mm-dd"
        ws[f"C{row}"] = form.vendor_name

        if not form.is_usd:
            ws[f"F{row}"] = float(form.subtotal_amount - form.discount_amount)
            ws[f"G{row}"] = float(form.total_cad_amount)
            ws[f"H{row}"] = float(form.hst_gst_amount)
        else:
            ws[f"D{row}"] = float(form.us_total)
            ws[f"E{row}"] = float(form.exchange_rate)
            ws[f"F{row}"] = float(form.total_cad_amount)
            ws[f"G{row}"] = float(form.total_cad_amount)
            ws[f"H{row}"] = 0


def create_purchase_request(
    user_info: SubmissionUserInfo,
    submitted_forms: list[Invoice],
    session_folder: str,
) -> str:
    """Create Purchase Request using a template with one tab per submitted form."""
    template_path = "src/excel_templates/purchase_request_template.xlsx"
    output_filename = _report_filename(
        "PurchaseRequest", user_info.name, datetime.now()
    )
    output_path = Path(session_folder) / output_filename
    receipt_names = {f"Receipt{form.form_number}" for form in submitted_forms}
    with _template_workbook(template_path, output_path, receipt_names) as wb:
        for form in submitted_forms:
            tab_name = f"Receipt{form.form_number}"

            if tab_name not in wb.sheetnames:
                raise ValueError(f"Purchase request template is missing {tab_name}")

            ws = wb[tab_name]
            _hide_unused_rows(
                ws,
                len(form.items),
                start_row=EXCEL_ITEM_START_ROW,
                end_row=EXCEL_ITEM_END_ROW,
                min_visible_rows=MIN_EXCEL_ITEM_ROWS,
            )

            ws["B1"] = form.purchase_date
            ws["B1"].number_format = "yyyy-mm-dd"
            ws["D1"] = "USD" if form.is_usd else "CAD"
            ws["B3"] = user_info.name
            ws["D3"] = user_info.e_transfer_email
            ws["B4"] = user_info.team
            ws["B7"] = form.vendor_name
            ws["B67"] = user_info.address

            for row, item in enumerate(form.items, start=EXCEL_ITEM_START_ROW):
                ws[f"B{row}"] = item.name
                ws[f"C{row}"] = item.usage
                ws[f"D{row}"] = item.quantity
                ws[f"E{row}"] = float(item.unit_price)
                ws[f"F{row}"] = float(item.total)

            if form.is_usd:
                ws["D7"] = float(round(form.exchange_rate, 4))
                ws["F59"] = float(form.us_subtotal)
                ws["F60"] = float(form.us_additional_fees)
                ws["F61"] = float(form.us_total)
            else:
                ws["F59"] = float(form.subtotal_amount - form.discount_amount)
                ws["F60"] = float(form.hst_gst_amount)
                ws["F61"] = float(form.shipping_amount)
            ws["F62"] = float(form.total_cad_amount)

            if not insert_signature_at_cell(ws, session_folder, "B68", 280, 70):
                raise ValueError(f"Could not sign {tab_name}")

    return output_filename
