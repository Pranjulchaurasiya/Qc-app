"""Reads the files the SRM portal gives for a PO (option A, 2026-12-03: QC / admin uploads them; later a read-only
SRM query fills the same fields and these parsers are no longer needed).

- PO TXT ("Download PO"): one tab-separated line per size with article, EAN, color, inch size, size, season,
  design, product, MRP, style and quantity -> the PO and its per-size expected tag values (`size_codes`).
- Barcode PDF / TF PDF: one page per size (price tag / taffeta label artwork). Each page is turned into a PNG
  reference image so QC sees exactly what the tag should look like, and assigned to its size by the article / EAN
  printed on it.
"""
import re
from dataclasses import dataclass

from fastapi import HTTPException

# Column order of the SRM PO TXT (real file PO_5100228308.TXT, 2026-12-03)
_COLUMNS = ("po_number", "line", "article", "category", "ean", "color", "inch_size", "size", "season",
            "design_no", "product", "_blank", "mrp", "style", "qty")


@dataclass(frozen=True)
class PoLine:
    po_number: str
    article: str
    ean: str
    color: str
    inch_size: str
    size: str
    season: str
    design_no: str
    product: str
    mrp: str
    style: str
    qty: int
    mc_code: str = ""          # 4th column: merchandise category code, e.g. 122130101 (SRM name L_CIG_PANT)


def _qty(text: str) -> int:
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def _mrp(text: str) -> str:
    """'325.00' -> '325'; '325.50' stays '325.50'."""
    try:
        value = float((text or "").replace(",", "").strip())
    except ValueError:
        return (text or "").strip()
    return f"{value:g}" if value == int(value) else f"{value:.2f}"


def parse_po_txt(text: str) -> list[PoLine]:
    """The SRM PO TXT -> one PoLine per size. Raises 422 when the file is not in that format."""
    lines = []
    for raw in text.splitlines():
        cells = [c.strip() for c in raw.split("\t")]
        if len(cells) < len(_COLUMNS) or not cells[0].isdigit():
            continue
        row = dict(zip(_COLUMNS, cells))
        if not row["size"] or not row["ean"]:
            continue
        lines.append(PoLine(
            po_number=row["po_number"], article=row["article"].lstrip("0") or row["article"], ean=row["ean"],
            color=row["color"], inch_size=row["inch_size"], size=row["size"].upper(), season=row["season"],
            design_no=row["design_no"], product=row["product"], mrp=_mrp(row["mrp"]), style=row["style"],
            qty=_qty(row["qty"]), mc_code=row["category"]))
    if not lines:
        raise HTTPException(422, "Not an SRM PO file: no size lines found (expected the tab-separated PO TXT)")
    if len({ln.po_number for ln in lines}) > 1:
        raise HTTPException(422, "The file has more than one PO number")
    if len({ln.color.casefold() for ln in lines}) > 1:
        raise HTTPException(422, "The file has more than one color - one PO here is one color")
    if len({ln.size for ln in lines}) != len(lines):
        raise HTTPException(422, "The file lists a size twice")
    return lines


def _inch(line: PoLine) -> float:
    m = re.match(r"\s*(\d+(?:\.\d+)?)", line.inch_size)
    return float(m.group(1)) if m else 1e9


def po_fields(lines: list[PoLine]) -> dict:
    """PO fields + per-size expected tag values from the parsed TXT. Sizes are ordered small to large (by inch)."""
    ordered = sorted(lines, key=_inch)
    first = ordered[0]
    return {
        "po_number": first.po_number,
        "article_number": first.article,
        "style_number": first.design_no,
        "color_name": first.color,
        "mc": first.product,              # MC = merchandise category = PRODUCT on the barcode label
        "barcode_number": first.ean,
        "taffeta_number": first.ean,
        "sizes": [ln.size for ln in ordered],
        "order_qty": sum(ln.qty for ln in ordered),
        "size_codes": {ln.size: {
            "article_number": ln.article, "barcode_number": ln.ean, "taffeta_number": ln.ean,
            "inch_size": ln.inch_size, "mrp": ln.mrp, "season": ln.season, "design_no": ln.design_no,
            "style": ln.style, "product": ln.product, "order_qty": str(ln.qty),
            **({"mc_code": ln.mc_code} if ln.mc_code else {})} for ln in ordered},
    }


# ---------- tag / taffeta PDFs ----------

MAX_PDF_PAGES = 60


def pdf_pages(data: bytes, scale: float = 4.0) -> list[tuple[bytes, str]]:
    """Each PDF page as (PNG bytes, page text). The SRM tag PDFs are small (one tag per page), so scale 4 gives a
    sharp ~500 px wide image."""
    import io

    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(data)
    except pdfium.PdfiumError:
        raise HTTPException(415, "File is not a readable PDF")
    try:
        if len(doc) > MAX_PDF_PAGES:
            raise HTTPException(422, f"PDF has {len(doc)} pages - at most {MAX_PDF_PAGES}")
        out = []
        for page in doc:
            text = page.get_textpage().get_text_range()
            img = page.render(scale=scale).to_pil().convert("RGB")
            buf = io.BytesIO()
            img.save(buf, "PNG", optimize=True)
            out.append((buf.getvalue(), text))
        return out
    finally:
        doc.close()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def size_of_page(text: str, sizes: list[str], size_codes: dict) -> str | None:
    """Which PO size a tag page is for: the size whose article number or EAN is printed on it."""
    found = {re.sub(r"\D", "", w) for w in (text or "").split()} - {""}
    for size in sizes:
        own = size_codes.get(size) or {}
        ids = {_digits(own.get(k, "")) for k in ("article_number", "barcode_number", "taffeta_number")} - {""}
        if ids & found:
            return size
    return None
