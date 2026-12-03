"""PO master data the checks read from the database (senior's decisions of 2026-11-27).

- expected supplier code + batch for checks 17-20 ("a simple fixed query by PO, no NLP")
- ASN shipped quantity for check 14
- the article / barcode / taffeta of the inspected size (per-size codes, 2026-12-02)

Today these read the local tables `po_suppliers` and `asn_shipments`. When the SRM / Supabase tables are
confirmed, only the two functions below change (to a read-only fixed query); the checks stay the same.
"""
from dataclasses import dataclass

from app.models import PurchaseOrder


@dataclass(frozen=True)
class SupplierLot:
    supplier_code: str
    batch_no: str


def _norm(text: str | None) -> str:
    return "".join((text or "").split()).casefold()


def expected_supplier(po: PurchaseOrder, category: str | None) -> SupplierLot | None:
    """Supplier code + batch recorded for this PO and category, or None when nothing is recorded."""
    row = next((s for s in (getattr(po, "suppliers", None) or []) if s.category == category), None)
    return SupplierLot(row.supplier_code, row.batch_no or "") if row else None


def asn_quantity(po: PurchaseOrder) -> int | None:
    """Shipped quantity of the PO's ASN, or None when it is not known."""
    if not getattr(po, "asn_number", None):
        return None
    row = next((s for s in (getattr(po, "shipments", None) or []) if _norm(s.asn_number) == _norm(po.asn_number)), None)
    return row.shipped_qty if row else None


CODE_FIELDS = ("article_number", "barcode_number", "taffeta_number")


@dataclass(frozen=True)
class SizeCodes:
    article_number: str
    barcode_number: str
    taffeta_number: str


def codes_for(po: PurchaseOrder, size: str | None) -> SizeCodes:
    """Article, barcode and taffeta for one size: the size's own value from `size_codes`, else the PO's."""
    own = (getattr(po, "size_codes", None) or {}).get(size or "") or {}
    return SizeCodes(*(str(own.get(f) or getattr(po, f, "") or "") for f in CODE_FIELDS))


# Extra per-size values printed on the price / barcode tag, from the SRM PO file (2026-12-03). Optional: a PO
# entered by hand has none of them and the tag check then compares only what it has.
# mc_code / mc_name: merchandise category code and SRM short name (122130101 / L_CIG_PANT); the label prints the
# full name, which is `product` (and the PO's `mc`).
TAG_FIELDS = ("inch_size", "mrp", "season", "design_no", "style", "product", "order_qty", "mc_code", "mc_name")


def tag_spec(po: PurchaseOrder, size: str | None) -> dict[str, str]:
    """What the barcode / price tag of this size must show, field by field (empty fields are left out)."""
    own = (getattr(po, "size_codes", None) or {}).get(size or "") or {}
    ids = codes_for(po, size)
    spec = {
        "size": size or "",
        "inch_size": own.get("inch_size", ""),
        "color": getattr(po, "color_name", "") or "",
        "ean": ids.barcode_number,
        "article": ids.article_number,
        "design_no": own.get("design_no", ""),
        "style": own.get("style", ""),
        "season": own.get("season", ""),
        "mrp": own.get("mrp", ""),
        "product": own.get("product", ""),
        "mc_name": own.get("mc_name", ""),
        "mc_code": own.get("mc_code", ""),
    }
    return {k: str(v).strip() for k, v in spec.items() if str(v or "").strip()}
