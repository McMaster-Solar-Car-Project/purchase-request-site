from io import BytesIO

import pytest
from openpyxl import Workbook
from PIL import Image

from src.image_processing import (
    MAX_SIGNATURE_WIDTH,
    convert_signature_to_png_bytes,
    insert_signature_at_cell,
)


def _make_image_bytes(width: int, height: int, fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (width, height), color="white")
    buf = BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


def test_convert_signature_to_png_bytes_resizes_wide_images() -> None:
    source = _make_image_bytes(MAX_SIGNATURE_WIDTH * 2, 100)
    converted = convert_signature_to_png_bytes(source)

    out = Image.open(BytesIO(converted))
    assert out.format == "PNG"
    assert out.width == MAX_SIGNATURE_WIDTH


def test_invalid_signature_raises_validation_error():
    with pytest.raises(ValueError, match="PNG or JPEG"):
        convert_signature_to_png_bytes(b"broken")


def test_missing_signature_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        insert_signature_at_cell(Workbook().active, tmp_path, "B5", 200, 60)


def test_insert_signature_at_cell_inserts_existing_png(tmp_path) -> None:
    (tmp_path / "signature.png").write_bytes(_make_image_bytes(50, 20))
    ws = Workbook().active

    insert_signature_at_cell(ws, tmp_path, "B5", 200, 60)
    (image,) = ws._images
    assert (image.anchor, image.width, image.height) == ("B5", 200, 60)
