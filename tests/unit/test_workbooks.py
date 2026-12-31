import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from src import workbooks
from src.models.submissions import Invoice, SubmissionLineItem
from src.models.user_info import SubmissionUserInfo
from src.workbooks import ExpenseLayout, PurchaseLayout


def _make_form(price: str = "1", **overrides) -> Invoice:
    return Invoice.model_validate(
        {
            "form_number": 1,
            "vendor_name": "Vendor",
            "purchase_date": date(2024, 1, 15),
            "is_usd": False,
            "items": [
                SubmissionLineItem(
                    name="Item", usage="Test", quantity=1, unit_price=Decimal(price)
                )
            ],
            **overrides,
        }
    )


def _make_user_info() -> SubmissionUserInfo:
    return SubmissionUserInfo(
        name="Test User",
        email="test@example.com",
        e_transfer_email="transfer@example.com",
        address="123 Main St",
        team="Software",
    )


def _make_items(count: int) -> list[SubmissionLineItem]:
    return [
        SubmissionLineItem(
            name=f"Item {item_number}",
            usage=f"Usage {item_number}",
            quantity=item_number,
            unit_price=Decimal("1.25"),
        )
        for item_number in range(1, count + 1)
    ]


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    assert isinstance(value, date)
    return value


def test_report_name_component_removes_path_characters() -> None:
    assert workbooks._report_name_component("O'Connor / Finance") == ("OConnorFinance")


def test_populate_expense_rows_supports_cad_and_usd() -> None:
    wb = Workbook()
    ws = wb.active

    submitted_forms = [
        _make_form(
            form_number=1,
            vendor_name="CAD Vendor",
            purchase_date=date(2024, 1, 15),
            is_usd=False,
            price="120",
            discount_amount=20.0,
            hst_gst_amount=13.0,
        ),
        _make_form(
            form_number=2,
            vendor_name="USD Vendor",
            purchase_date=date(2024, 2, 20),
            is_usd=True,
            price="80",
            us_additional_fees=20.0,
            paid_cad=135.0,
        ),
    ]

    workbooks._write_expense_rows(ws, submitted_forms)

    # First row (CAD) starts at row 6.
    assert _as_date(ws["B6"].value) == date(2024, 1, 15)
    assert ws["B6"].number_format == "yyyy-mm-dd"
    assert ws["C6"].value == "CAD Vendor"
    assert ws["F6"].value == 100.0  # subtotal - discount
    assert ws["G6"].value == 113.0
    assert ws["H6"].value == 13.0

    # Second row (USD) is row 7.
    assert _as_date(ws["B7"].value) == date(2024, 2, 20)
    assert ws["B7"].number_format == "yyyy-mm-dd"
    assert ws["C7"].value == "USD Vendor"
    assert ws["D7"].value == 100.0  # US total
    assert ws["E7"].value == Decimal("1.35")  # Exchange rate
    assert ws["F7"].value == 135.0  # Total amount in CAD
    assert ws["G7"].value == 135.0  # Total amount in CAD
    assert ws["H7"].value == 0  # No HST for US


@pytest.mark.parametrize(
    ("item_count", "expected_hidden_start"),
    [
        (1, 24),
        (15, 24),
        (30, 39),
        (50, None),
    ],
)
def test_create_purchase_request_supports_fifty_item_template_rows(
    monkeypatch, tmp_path, item_count: int, expected_hidden_start: int | None
) -> None:
    signature_calls: list[tuple[str, str, int, int]] = []

    def fake_insert_signature_at_cell(
        ws, _session_folder: Path, cell_location: str, width: int, height: int
    ) -> bool:
        signature_calls.append((ws.title, cell_location, width, height))
        return True

    monkeypatch.setattr(
        workbooks, "insert_signature_at_cell", fake_insert_signature_at_cell
    )

    items = _make_items(item_count)
    output = workbooks.create_purchase_request(
        _make_user_info(),
        [
            _make_form(
                items=items,
                discount_amount=20.0,
                hst_gst_amount=16.25,
                shipping_amount=10.0,
            )
        ],
        tmp_path,
    )

    assert re.fullmatch(
        r"[A-Z][a-z]+[1-9][0-9]?-\d{4}-PurchaseRequest-TestUser\.xlsx",
        output.name,
    )
    assert not (tmp_path / "purchase_request.xlsx").exists()

    wb = load_workbook(output)
    try:
        assert wb.sheetnames == ["Receipt1"]
        ws = wb["Receipt1"]
        assert _as_date(ws["B1"].value) == date(2024, 1, 15)
        assert ws["B1"].number_format == "yyyy-mm-dd"
        assert ws["B67"].value == "123 Main St"
        subtotal = sum(item.total for item in items)
        assert ws["F59"].value == subtotal - 20
        assert ws["F60"].value == 16.25
        assert ws["F61"].value == 10.0
        assert ws["F62"].value == subtotal - 20 + Decimal("16.25") + 10

        for index, item in enumerate(items, start=PurchaseLayout.FIRST_ROW):
            assert ws[f"B{index}"].value == item.name
            assert ws[f"C{index}"].value == item.usage
            assert ws[f"D{index}"].value == item.quantity
            assert ws[f"E{index}"].value == item.unit_price
            assert ws[f"F{index}"].value == item.total

        for row in range(PurchaseLayout.FIRST_ROW, PurchaseLayout.LAST_ROW + 1):
            expected_hidden = (
                expected_hidden_start is not None and row >= expected_hidden_start
            )
            assert ws.row_dimensions[row].hidden is expected_hidden
    finally:
        wb.close()

    assert signature_calls == [("Receipt1", "B68", 280, 70)]


def test_create_purchase_request_deletes_unsubmitted_receipt_sheets(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        workbooks,
        "insert_signature_at_cell",
        lambda *_args, **_kwargs: True,
    )

    output = workbooks.create_purchase_request(
        _make_user_info(),
        [
            _make_form(
                form_number=1,
                vendor_name="First Vendor",
                price="125",
                discount_amount=20.0,
            ),
            _make_form(
                form_number=3,
                vendor_name="Third Vendor",
                paid_cad=110,
                is_usd=True,
                price="80",
            ),
        ],
        tmp_path,
    )

    wb = load_workbook(output)
    try:
        assert wb.sheetnames == ["Receipt1", "Receipt3"]
        assert wb["Receipt1"]["B7"].value == "First Vendor"
        assert wb["Receipt1"]["F59"].value == 105.0
        assert wb["Receipt3"]["B7"].value == "Third Vendor"
        assert wb["Receipt3"]["F59"].value == 80.0
    finally:
        wb.close()


def test_create_purchase_request_populates_receipt25_and_removes_unused_sheets(
    monkeypatch, tmp_path
) -> None:
    signature_calls: list[tuple[str, str, int, int]] = []

    def fake_insert_signature_at_cell(
        ws, _session_folder: Path, cell_location: str, width: int, height: int
    ) -> bool:
        signature_calls.append((ws.title, cell_location, width, height))
        return True

    monkeypatch.setattr(
        workbooks, "insert_signature_at_cell", fake_insert_signature_at_cell
    )

    output = workbooks.create_purchase_request(
        _make_user_info(),
        [
            _make_form(
                form_number=25,
                vendor_name="Vendor 25",
                price="200",
                hst_gst_amount=26.0,
                shipping_amount=5.0,
            )
        ],
        tmp_path,
    )

    wb = load_workbook(output)
    try:
        assert wb.sheetnames == ["Receipt25"]
        ws = wb["Receipt25"]
        assert _as_date(ws["B1"].value) == date(2024, 1, 15)
        assert ws["B7"].value == "Vendor 25"
        assert ws["B9"].value == "Item"
        assert ws["C9"].value == "Test"
        assert ws["B67"].value == "123 Main St"
        assert ws["F59"].value == 200.0
        assert ws["F60"].value == 26.0
        assert ws["F61"].value == 5.0
        assert ws["F62"].value == 231.0
    finally:
        wb.close()

    assert signature_calls == [("Receipt25", "B68", 280, 70)]


def test_filtering_receipt_tabs_preserves_sheet_local_print_areas(tmp_path) -> None:
    template = tmp_path / "template.xlsx"
    report = tmp_path / "report.xlsx"
    wb = Workbook()
    wb.active.title = "Receipt1"
    wb.active.print_area = "B1:F10"
    wb.create_sheet("Receipt25").print_area = "A2:G70"
    wb.save(template)
    wb.close()

    with workbooks._template_workbook(template, report, {"Receipt25"}):
        pass

    result = load_workbook(report)
    try:
        assert result.sheetnames == ["Receipt25"]
        assert result["Receipt25"].print_area == "'Receipt25'!$A$2:$G$70"
    finally:
        result.close()


@pytest.mark.parametrize(
    ("form_count", "expected_hidden_start"),
    [
        (1, ExpenseLayout.FIRST_ROW + ExpenseLayout.MIN_ROWS),
        (10, ExpenseLayout.FIRST_ROW + ExpenseLayout.MIN_ROWS),
        (12, ExpenseLayout.FIRST_ROW + 12),
        (25, None),
    ],
)
def test_create_expense_report_supports_twenty_five_rows_and_hides_unused(
    monkeypatch, tmp_path, form_count: int, expected_hidden_start: int | None
) -> None:
    signature_calls: list[tuple[str, int, int]] = []

    def fake_insert_signature_at_cell(
        _ws, _session_folder: Path, cell_location: str, width: int, height: int
    ) -> bool:
        signature_calls.append((cell_location, width, height))
        return True

    monkeypatch.setattr(
        workbooks, "insert_signature_at_cell", fake_insert_signature_at_cell
    )

    submitted_forms = [
        _make_form(
            form_number=form_number,
            vendor_name=f"Vendor {form_number}",
            price=str(100 + form_number),
            hst_gst_amount=13.0,
        )
        for form_number in range(1, form_count + 1)
    ]

    output = workbooks.create_expense_report(
        _make_user_info(), submitted_forms, tmp_path
    )
    assert output.parent == tmp_path and output.name.endswith(
        "-ExpenseReport-TestUser.xlsx"
    )
    wb = load_workbook(output, data_only=False)
    try:
        ws = wb.active
        assert _as_date(ws["B6"].value) == date(2024, 1, 15)
        assert ws["B6"].number_format == "yyyy-mm-dd"
        assert ws["C6"].value == "Vendor 1"
        assert ws[f"C{ExpenseLayout.FIRST_ROW + form_count - 1}"].value == (
            f"Vendor {form_count}"
        )
        assert ws["D31"].value == "=SUM(D6:D30)"
        assert ws["E31"].value == "=SUM(E6:E30)"
        assert ws["F31"].value == "=SUM(F6:F30)"
        assert ws["G31"].value == "=SUM(G6:G30)"
        assert ws["H31"].value == "=SUM(H6:H30)"
        assert ws["G32"].value == "=G31"

        for row in range(ExpenseLayout.FIRST_ROW, ExpenseLayout.LAST_ROW + 1):
            expected_hidden = (
                expected_hidden_start is not None and row >= expected_hidden_start
            )
            assert ws.row_dimensions[row].hidden is expected_hidden
    finally:
        wb.close()

    assert signature_calls == [("A34", 200, 60)]


@pytest.mark.parametrize(
    "writer", [workbooks.create_purchase_request, workbooks.create_expense_report]
)
def test_workbook_failure_propagates_and_removes_partial_file(
    tmp_path, monkeypatch, writer
):
    def partial_save(_self, path):
        path.write_bytes(b"partial")
        raise OSError("Cannot save")

    monkeypatch.setattr(workbooks, "insert_signature_at_cell", lambda *_: True)
    monkeypatch.setattr(Workbook, "save", partial_save)
    with pytest.raises(OSError, match="Cannot save"):
        writer(_make_user_info(), [_make_form()], tmp_path)
    assert not list(tmp_path.iterdir())


def test_writers_keep_decimal_values_until_serialization():
    receipt = _make_form("100.005")
    book = Workbook()
    workbooks._write_receipt(book.active, _make_user_info(), receipt)
    for cell in ("E9", "F9", "F59", "F62"):
        assert isinstance(book.active[cell].value, Decimal)
    assert book.active["F62"].value == Decimal("100.01")
    expense = book.create_sheet()
    workbooks._write_expense_rows(expense, [receipt])
    assert isinstance(expense["G6"].value, Decimal)
    assert expense["G6"].value == book.active["F62"].value
    book.close()
