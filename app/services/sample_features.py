"""Features of the approved sample, read once from its photo (2026-12-03).

When a PP sample / sealer photo is stored (from SRM or uploaded by QC), the AI lists every feature it can see -
garment type, color, neck, sleeve, closure, pockets, print and its placement, embroidery, trims, fabric look ...
The list is saved on the reference. Each visual check then compares the vendor's capture with the photo AND with
these features one by one ("Neck: sample round neck, vendor V-neck"), and QC sees the list next to the check.

Runs as a background job (services/jobs.py): the AI call takes 5-40 s and must not hold up the upload.
A photo shows only what is visible from one side - the list never replaces the physical sample for colour shade,
GSM, composition or measurements.
"""
import logging
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.models import BackgroundJob, ReferenceAsset
from app.services import jobs, storage
from app.services.ai_vision import VisionTask, get_provider

log = logging.getLogger("qc.features")

# Feature name -> what the AI should describe. Order = order shown to QC.
FEATURES: dict[str, str] = {
    "GARMENT": "garment type, e.g. crop top, cigarette pant, kurta",
    "COLOR": "main color(s) of the garment as seen",
    "PATTERN": "solid, stripes, checks, all-over print ...",
    "NECK": "neckline shape (round, V, square, collar ...)",
    "COLLAR": "collar type, or none",
    "SLEEVE": "sleeve length and type, or sleeveless",
    "LENGTH": "garment length (cropped, waist, hip, ankle, full ...)",
    "FIT": "silhouette / fit (fitted, regular, straight, flared ...)",
    "CLOSURE": "buttons / zip / drawcord / hooks: type, number, color, position - or none",
    "POCKETS": "number, type and position of pockets - or none",
    "WAISTBAND": "waistband type (elastic, belt loops, drawstring ...) - or none",
    "HEM": "hem finish (rib, turned, raw, slit ...)",
    "PRINT": "print / graphic / text: what it shows, colors, approximate size - or none",
    "PRINT_PLACEMENT": "where the print sits (centre chest, left chest, back, all over ...)",
    "EMBROIDERY": "embroidery / applique: design, colors, position - or none",
    "TRIMS": "lace, piping, tapes, badges, visible labels, contrast panels - or none",
    "FABRIC": "fabric look: knit or woven, rib, denim, texture, sheen",
    "OTHER": "anything else distinctive (pleats, gathers, cut-outs, slits ...)",
}

# Which features each visual check compares (check 1 is colour by Delta-E - its features are shown to QC only).
CHECK_FEATURES: dict[int, tuple[str, ...]] = {
    1: ("COLOR", "PATTERN"),
    7: ("GARMENT", "NECK", "COLLAR", "SLEEVE", "LENGTH", "FIT", "CLOSURE", "POCKETS", "WAISTBAND", "HEM", "TRIMS", "OTHER"),
    11: ("PRINT", "PRINT_PLACEMENT", "PATTERN"),
    12: ("FABRIC", "PATTERN", "COLOR"),
    13: ("EMBROIDERY",),
}
KINDS = ("pps", "sealer")     # garment photos; label / packing references are not read this way

_EMPTY = {"", "-", "?", "n/a", "na", "unknown", "not visible", "not clear"}


def _instruction() -> str:
    names = "\n".join(f"- {k}: {v}" for k, v in FEATURES.items())
    return ("This photo is the APPROVED SAMPLE that production must match (not a vendor capture). Describe every "
            "feature you can see, briefly and exactly, so an inspector can compare a bulk garment with it. Put them "
            "all in observed_text, one per line as 'NAME: value', using these names:\n" + names +
            "\nDescribe only the garment itself - ignore cards, handwritten notes, tags lying beside it, fabric "
            "swatches, the table and the background. Write 'none' when the feature is clearly absent (e.g. 'POCKETS: none') and '-' when the photo does "
            "not show it. Do not guess. verdict: \"pass\" if the garment is clearly visible, \"unsure\" if not.")


def parse(text: str) -> dict[str, str]:
    """'NECK: round | POCKETS: none' or one per line -> {"NECK": "round", "POCKETS": "none"}; '-' = not shown."""
    out: dict[str, str] = {}
    for part in re.split(r"[|\n]", text or ""):
        name, sep, value = part.partition(":")
        key = re.sub(r"[^A-Z_]", "", name.strip().upper().replace(" ", "_"))
        value = value.strip().strip(".")
        # "none visible" = the photo does not show it (e.g. back pockets on a front photo) - not "there is none"
        unseen = value.casefold().startswith(("none visible", "not visible", "not shown", "cannot see", "can't see"))
        if sep and key in FEATURES and value.casefold() not in _EMPTY and not unseen:
            out[key] = value[:200]
    return out


def for_check(ref: ReferenceAsset | None, check_no: int) -> dict[str, str]:
    """The sample's features this check compares (empty when none were read)."""
    items = ((ref.features or {}).get("items") or {}) if ref is not None else {}
    return {k: items[k] for k in CHECK_FEATURES.get(check_no, ()) if items.get(k)}


def queue(db: Session, ref: ReferenceAsset) -> BackgroundJob | None:
    """Read the features of a newly stored sample photo in the background. The caller commits, then jobs.kick()."""
    if ref.kind not in KINDS:
        return None
    if ref.id is None:
        db.flush()
    ref.features = {"status": "pending"}
    return jobs.enqueue(db, "sample_features", {"reference_id": ref.id})


def extract_now(factory: sessionmaker, reference_id: int) -> dict | None:
    with factory() as db:
        ref = db.get(ReferenceAsset, reference_id)
        if ref is None:
            return None
        path = ref.file_path
    image = storage.read_file(path)
    if settings.ai_provider == "mock":
        result = {"status": "no_ai", "items": {}}
    else:
        r = get_provider().analyze(VisionTask("Approved sample features", _instruction(), image,
                                              frame_label="APPROVED SAMPLE photo (PP / sealer):"))
        items = parse(r.observed_text)
        if not items:
            if r.verdict == "unsure" and "not configured" in (r.reason or ""):
                result = {"status": "no_ai", "items": {}, "reason": r.reason}
            else:
                raise RuntimeError(f"no features read from the sample photo: {r.reason or 'empty answer'}")   # retried
        else:
            result = {"status": "done", "items": items, "provider": settings.ai_provider}
    result["read_at"] = datetime.now(timezone.utc).isoformat()
    with factory() as db:
        ref = db.get(ReferenceAsset, reference_id)
        if ref is None:
            return None
        ref.features = result
        db.commit()
    log.info("sample features for reference %s: %s (%d)", reference_id, result["status"], len(result["items"]))
    return result


@jobs.handler("sample_features")
def _run(factory: sessionmaker, payload: dict) -> None:
    extract_now(factory, int(payload["reference_id"]))
