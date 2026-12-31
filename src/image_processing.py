from io import BytesIO
from pathlib import Path

from openpyxl.drawing.image import Image as WorkbookImage
from openpyxl.worksheet.worksheet import Worksheet
from PIL import Image

MAX_SIGNATURE_WIDTH = 400


def convert_signature_to_png_bytes(source: bytes) -> bytes:
    """Normalize a member's signature before saving it to their profile."""
    try:
        with Image.open(BytesIO(source), formats=("PNG", "JPEG")) as original:
            img = original.convert("RGBA")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Choose a valid PNG or JPEG signature.") from exc
    if img.width > MAX_SIGNATURE_WIDTH:
        height = max(1, img.height * MAX_SIGNATURE_WIDTH // img.width)
        img = img.resize((MAX_SIGNATURE_WIDTH, height), Image.Resampling.LANCZOS)
    out = BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


def insert_signature_at_cell(
    ws: Worksheet, folder: Path, cell: str, width: int, height: int
) -> None:
    image = WorkbookImage(str(folder / "signature.png"))
    image.width = width
    image.height = height
    ws.add_image(image, cell)
