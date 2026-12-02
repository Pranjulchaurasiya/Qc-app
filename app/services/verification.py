"""Runs one checklist point against one captured frame. BRD section 3 + section 4 special checks."""
import math
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.checklist import BY_NO, CheckDef, Method, input_fields
from app.core.config import settings
from app.models import CheckStatus, Inspection, NominatedVendor, ReferenceAsset
from app.services import barcode, imaging, po_data, storage
from app.services.ai_vision import AIResult, VisionTask, get_provider
from app.services.decision import from_ai

INNER_PACK_FIELD = "inner_pack_pcs"   # pieces counted in the opened inner pack (check 15)


@dataclass
class CheckInputs:
    codes: list[str] = field(default_factory=list)       # barcode values read by QC (never from the vendor)
    measured: dict = field(default_factory=dict)         # {"weight_g": 212} / {"gsm": 180} / {"inner_pack_pcs": 5}
    supplier_code: str | None = None                     # for nominated-vendor checks
    batch_no: str | None = None                          # supplier batch for checks 18-20


@dataclass
class Outcome:
    status: CheckStatus
    confidence: float | None
    expected: str
    observed: str
    reason: str
    extracted: dict = field(default_factory=dict)
    ai_decided: bool = False      # Pass / Fail came from the AI's judgement (see AI_AUTO_DECIDE)
    suggestion: CheckStatus | None = None   # the system's own Pass / Fail before any "QC to confirm" (pilot report)


def _norm(s: str) -> str:
    return "".join((s or "").split()).casefold()


_WEB_LINK = re.compile(r"^(https?://|www\.)", re.IGNORECASE)


def _is_web_link(code: str) -> bool:
    """Brand website QR printed on every tag (e.g. http://v2retail.com/) - not a product identifier."""
    return bool(_WEB_LINK.match(code.strip()))


def _tokens(s: str) -> list[str]:
    return re.findall(r"[0-9a-z]+", (s or "").casefold())


def _contains(expected: str, observed: str) -> bool:
    """True if `expected` appears in `observed` as whole words, ignoring case, spaces and punctuation.

    Unlike a substring test, size "S" does not match "SIZE L", "L" does not match "XL" and
    PO "4500123" does not match "45001234". Words may be split differently: "Navy Blue" matches "NAVYBLUE".
    """
    target = "".join(_tokens(expected))
    words = _tokens(observed)
    if not target:
        return False
    if target.isdigit() and any(w.isdigit() and w.lstrip("0") == target.lstrip("0") for w in words):
        return True   # numeric codes: SAP prints article 1122111417002 as 000001122111417002
    for i in range(len(words)):
        joined = ""
        for word in words[i:]:
            joined += word
            if joined == target:
                return True
            if len(joined) >= len(target):
                break
    return False


def _applies(ref: ReferenceAsset, insp: Inspection) -> bool:
    """A reference with no color / size applies to all; one for another color or size never applies."""
    if _norm(ref.color_name) and _norm(ref.color_name) != _norm(insp.color_name):
        return False
    return not (_norm(ref.size) and _norm(ref.size) != _norm(insp.size))


def applicable_references(db: Session, insp: Inspection, kind: str | None = None) -> list[ReferenceAsset]:
    """Approved references for this inspection's PO, color and size, newest first."""
    q = select(ReferenceAsset).where(ReferenceAsset.po_id == insp.po_id)
    if kind:
        q = q.where(ReferenceAsset.kind == kind)
    rows = db.scalars(q.order_by(ReferenceAsset.uploaded_at.desc(), ReferenceAsset.id.desc())).all()
    return [r for r in rows if _applies(r, insp)]


def release_connection(db) -> None:
    """Give the database connection back to the pool before a slow AI call.

    A check only reads; its result is written afterwards. Holding the connection while Gemini answers
    (5-40 s) capped the server at ~15 checks at once and made the 50-vendor load test fail with pool
    timeouts (2026-12-02). Loaded objects stay usable (expire_on_commit=False); nothing pending is ever
    committed here - with pending changes the connection is simply kept, as before."""
    if isinstance(db, Session) and db.in_transaction() and not (db.new or db.dirty or db.deleted):
        db.commit()


def _reference(db: Session, insp: Inspection, kind: str) -> bytes | None:
    """The approved reference for this PO, color and size (BRD 4C).

    A reference uploaded for another color or size is never used: a navy garment must not be judged
    against the red PPS. One that names this inspection's color and size is preferred, then the newest.
    """
    rows = applicable_references(db, insp, kind)
    release_connection(db)
    best = max(rows, key=lambda r: 2 * bool(_norm(r.color_name)) + bool(_norm(r.size)), default=None)
    return storage.read_file(best.file_path) if best else None


def _manual(expected: str, reason: str, **extra) -> Outcome:
    return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, "", reason, extra)


def _ai_status(r: AIResult) -> CheckStatus:
    return from_ai(r.verdict, r.confidence)


def auto_decide_allowed(check_no: int) -> bool:
    """AI Pass / Fail decides on its own only when switched on for all checks or for this check (after the pilot)."""
    if settings.ai_auto_decide:
        return True
    return str(check_no) in {p.strip() for p in settings.ai_auto_decide_checks.split(",") if p.strip()}


def run_check(db: Session, insp: Inspection, check: CheckDef, frame: bytes, inp: CheckInputs) -> Outcome:
    out = _run_check(db, insp, check, frame, inp)
    if out.status in (CheckStatus.PASS, CheckStatus.FAIL):
        out.suggestion = out.status   # kept for the pilot report even when QC has to confirm it
    # BRD section 10: automatic decisions only after validation against real inspections. Until the
    # pilot switches a check on (AI_AUTO_DECIDE / AI_AUTO_DECIDE_CHECKS), the AI's Pass / Fail is a suggestion.
    if out.ai_decided and out.status in (CheckStatus.PASS, CheckStatus.FAIL) and not auto_decide_allowed(check.no):
        out.reason = f"AI suggests {out.status.upper()} - QC to confirm. {out.reason}"
        out.status = CheckStatus.MANUAL_REVIEW
    return out


def _run_check(db: Session, insp: Inspection, check: CheckDef, frame: bytes, inp: CheckInputs) -> Outcome:
    po = insp.po
    quality = imaging.assess_quality(frame)
    q = {"sharpness": round(quality.sharpness, 1), "brightness": round(quality.brightness, 1)}
    # Photos the AI must read or judge go through the blur / brightness gate (#21: checks 17-20 read the supplier
    # print from the photo, so they are gated too). Check 6 is gated inside: a barcode decoded from the photo is
    # exact even on a soft image, so only "nothing decoded" + bad photo becomes a reshow.
    gated = check.method in {Method.COLOR_COMPARE, Method.OCR_MATCH, Method.VISUAL_COMPARE,
                             Method.DEFECT_SCAN, Method.DOCUMENT_RECONCILE, Method.VENDOR_MASTER}
    if gated and not quality.ok:
        return _manual("", "Reshow item: " + " ".join(quality.issues), quality=q)

    ai = get_provider()

    match check.method:
        case Method.COLOR_COMPARE:
            lighting = imaging.lighting_issues(frame)   # BRD 4A: unreliable lighting -> QC review
            if lighting:
                return _manual("", "Reshow item: " + " ".join(lighting), quality=q)
            ref = _reference(db, insp, check.reference_kind or "pps")
            if ref is None:
                return _manual("PPS reference", "No approved PPS reference uploaded for this PO/color.", quality=q)
            de = imaging.delta_e(frame, ref)
            limit = settings.color_delta_e_max
            obs = f"Delta-E {de:.2f} (limit {limit})"
            if de <= limit:
                return Outcome(CheckStatus.PASS, 0.9, f"Delta-E <= {limit}", obs, "Color within tolerance.", {"delta_e": de, **q})
            if de > 2 * limit:
                return Outcome(CheckStatus.FAIL, 0.9, f"Delta-E <= {limit}", obs, "Color clearly differs from PPS.", {"delta_e": de, **q})
            return Outcome(CheckStatus.MANUAL_REVIEW, 0.5, f"Delta-E <= {limit}", obs,
                           "Borderline color difference - QC to confirm under standard light.", {"delta_e": de, **q})

        case Method.OCR_MATCH:
            return _ocr_match(db, insp, check, frame, q)

        case Method.BARCODE_MATCH:
            return _barcode_taffeta(insp, check, frame, inp, q, None if quality.ok else quality.issues)

        case Method.VISUAL_COMPARE | Method.DEFECT_SCAN:
            ref = None
            if check.method == Method.VISUAL_COMPARE:
                # No fallback to the sealer: comparing a main label or inner pack with the garment
                # sealer photo would judge it against the wrong image.
                ref = _reference(db, insp, check.reference_kind or "sealer")
                if ref is None:
                    missing = _manual("Approved sealer", f"No '{check.reference_kind}' reference uploaded.", quality=q)
                    return _inner_pack(insp, inp, missing) if check.no == 15 else missing
                task = (f"Compare the live frame with the approved reference for: {check.title}. "
                        + _VISUAL_POINTS.get(check.no, "Check design, placement, color, size and visible defects."))
            else:
                task = "Inspect for creases, shine marks, burns, stains and other visible ironing / finishing defects."
            r = ai.analyze(VisionTask(check.title, task, frame, ref))
            obs = r.observed_text or "; ".join(r.defects)
            out = Outcome(_ai_status(r), r.confidence, "As per sealer" if ref else "No visible defects",
                          obs, r.reason, {"ai": r.__dict__, **q}, ai_decided=True)
            if check.no == 12 and out.status == CheckStatus.PASS:
                out.reason += " Composition / hand-feel not verifiable on video - QC to confirm if required."
            if check.no == 15:
                return _inner_pack(insp, inp, out)
            return out

        case Method.DOCUMENT_RECONCILE:
            return _packing_list(insp, check, frame, q)

        case Method.MEASUREMENT:
            return _measurement(check, insp, inp, q, frame)

        case Method.VENDOR_MASTER:
            return _nominated_vendor(db, insp, check, frame, inp, q)

    raise ValueError(f"Unhandled method {check.method}")


# What the AI must compare for each visual check - the points listed in BRD section 3 / 4C.
_VISUAL_POINTS = {
    4: "Check label presence, placement, branding and readable details.",
    7: "Check all visible trims, buttons, accessories and other components: type, color, size, placement and defects.",
    11: "Check print design, placement, color, size and visible print defects.",
    12: "Check visible fabric appearance, texture, pattern and construction. Judge only what is visible; "
        "composition and hand-feel cannot be judged on video.",
    13: "Check embroidery / applique design, placement, color, size, stitching quality and visible defects.",
    15: "Check the inner packing method, contents, labels and how the pieces are packed.",
}


# Reading tasks: the AI is not given the PO values - the system compares. Without this, Gemini answered "unsure,
# PO color name was not provided" on a perfectly read tag (live test 2026-12-01) and the check went to QC.
READ_ONLY = (" Only read - you are not given the PO values and must not compare them; the system compares."
             " verdict: \"pass\" if it is clearly readable, \"unsure\" if it is not visible or not readable.")


def _ocr_match(db: Session, insp: Inspection, check: CheckDef, frame: bytes, q: dict) -> Outcome:
    po = insp.po
    ai = get_provider()
    expected = insp.size if check.po_field == "size" else str(getattr(po, check.po_field or "", ""))
    label = {"size": "size", "color_name": "color name", "mc": "master carton (MC) details"}.get(check.po_field, check.po_field)
    r = ai.analyze(VisionTask(check.title, f"Read the {label} exactly as printed. Put it in observed_text." + READ_ONLY, frame))
    extracted = {"ai": r.__dict__, **q}
    if r.verdict == "unsure" or not r.observed_text:
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, r.observed_text, r.reason, extracted)
    if not _contains(expected, r.observed_text):
        return Outcome(from_ai("fail", r.confidence), r.confidence, expected, r.observed_text,
                       f"Label reads '{r.observed_text}', PO says '{expected}'.", extracted, ai_decided=True)
    if not check.reference_kind:
        return Outcome(from_ai("pass", r.confidence), r.confidence, expected, r.observed_text, "Matches PO.",
                       extracted, ai_decided=True)

    # Size label (check 5): the text must match the PO *and* the label must match the approved label standard.
    ref = _reference(db, insp, check.reference_kind)
    if ref is None:
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, r.observed_text,
                       f"Text matches PO, but no approved '{check.reference_kind}' reference uploaded - "
                       "QC to check the label standard.", extracted)
    std = ai.analyze(VisionTask(check.title, "Compare this label with the approved label standard: design, print, "
                                             "colors, content and placement. List every difference.", frame, ref))
    extracted["ai_standard"] = std.__dict__
    confidence = min(r.confidence, std.confidence)
    if std.verdict == "unsure":
        return Outcome(CheckStatus.MANUAL_REVIEW, confidence, expected, r.observed_text,
                       f"Text matches PO; label standard not confirmed: {std.reason}", extracted)
    reason = "Matches PO and approved label standard." if std.verdict == "pass" else \
        f"Text matches PO but differs from approved label: {std.reason}"
    return Outcome(from_ai(std.verdict, confidence), confidence, f"{expected} (approved label standard)",
                   r.observed_text, reason, extracted, ai_decided=True)


def _barcode_taffeta(insp: Inspection, check: CheckDef, frame: bytes, inp: CheckInputs, q: dict,
                     blur_issues: list[str] | None = None) -> Outcome:
    """BRD 4B: Match / Mismatch / Unable to Read. Missing, unreadable, duplicate or mismatched identifiers are flagged."""
    po = insp.po
    ids = po_data.codes_for(po, insp.size)   # this size's barcode / taffeta / article
    raw = [c.strip() for c in inp.codes + barcode.decode(frame) if c and c.strip()]
    links = list(dict.fromkeys(c for c in raw if _is_web_link(c)))
    codes = list(dict.fromkeys(c for c in raw if not _is_web_link(c)))
    expected = f"barcode {ids.barcode_number}, taffeta {ids.taffeta_number}, article {ids.article_number}"
    observed = ", ".join(codes)
    extracted = {"codes": codes, "ignored_links": links, **q}
    known = {_norm(ids.barcode_number), _norm(ids.taffeta_number)} - {""}
    norm_codes = {_norm(c) for c in codes}
    found_bar = bool(_norm(ids.barcode_number)) and _norm(ids.barcode_number) in norm_codes
    found_taf = bool(_norm(ids.taffeta_number)) and _norm(ids.taffeta_number) in norm_codes
    others = [c for c in codes if _norm(c) not in known]

    if not codes:
        if blur_issues:   # nothing decoded and the photo is blurry / dark: tell the vendor why, so the agent asks again
            return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, "", "Reshow item: " + " ".join(blur_issues), extracted)
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, "", "Unable to read - show labels closer.", extracted)
    if not found_bar:
        if not others:  # only the taffeta code was seen
            return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, observed,
                           "Unable to read the barcode label - show it closer.", extracted)
        return Outcome(CheckStatus.FAIL, 1.0, expected, observed, "Barcode does not match PO.", extracted)

    # Read the printed identifiers of both labels: taffeta number (often text, not a barcode) and article / style.
    r = get_provider().analyze(VisionTask(
        check.title, "Read every identifier printed on the barcode label and on the taffeta label exactly as printed "
                     "(article number, style number, taffeta number, color, size). Put them all in observed_text.", frame))
    extracted["ai"] = r.__dict__
    text = r.observed_text if r.verdict != "unsure" else ""
    taffeta_by_ai = not found_taf and r.verdict != "fail" and _contains(ids.taffeta_number, text)
    found_taf = found_taf or taffeta_by_ai
    article_seen = _contains(ids.article_number, text) or _contains(po.style_number, text)

    if others:
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, observed,
                       f"Extra / duplicate code(s) on the labels: {', '.join(others)} - QC to check the labels match each other.",
                       extracted)
    if r.verdict == "fail":  # BRD 4B: a mismatch the AI saw on the labels is flagged, never passed on the barcode alone
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected,
                       f"{observed}; labels read: {text}" if text else observed,
                       f"Barcode matches PO, but the AI flagged the labels: {r.reason} - QC to verify.", extracted)
    if not found_taf:
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, observed, "Barcode OK, taffeta number not confirmed.", extracted)
    if text and not article_seen:
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, f"{observed}; labels read: {text}",
                       f"Article {ids.article_number} / style {po.style_number} not found on the labels - QC to verify.",
                       extracted)
    article_note = (f" Article / style {ids.article_number} found on labels." if article_seen
                    else " Article / style text not read - identified by the barcode.")
    if taffeta_by_ai:
        return Outcome(from_ai("pass", r.confidence), r.confidence, expected, f"{observed}; labels read: {text}",
                       "Barcode matches PO; taffeta number read from the label." + article_note, extracted, ai_decided=True)
    return Outcome(CheckStatus.PASS, 1.0, expected, observed, "Barcode and taffeta match PO." + article_note, extracted)


def _packing_list(insp: Inspection, check: CheckDef, frame: bytes, q: dict) -> Outcome:
    """BRD check 14: reconcile article, color, size, quantity and PO details.
    Senior's decision: the quantity is matched against the ASN (shipped) quantity, and a total above the
    PO quantity is flagged for QC."""
    po = insp.po
    asn_qty = po_data.asn_quantity(po)
    need = {"PO": po.po_number, "article": po_data.codes_for(po, insp.size).article_number,
            "color": insp.color_name, "size": insp.size}
    if po.asn_number:
        need["ASN"] = po.asn_number
    if asn_qty is not None:
        need["ASN quantity"] = str(asn_qty)
    r = get_provider().analyze(VisionTask(
        check.title, "Read this packing list. Copy the PO number, ASN number, article, color, sizes, quantities and "
                     "the total quantity (as 'TOTAL <number>') into observed_text." + READ_ONLY, frame))
    expected = ", ".join(f"{k} {v}" for k, v in need.items())
    extracted = {"ai": r.__dict__, "asn_qty": asn_qty, **q}
    if r.verdict == "unsure":
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, r.observed_text, r.reason, extracted)

    flags = []
    if asn_qty is None:
        flags.append("ASN shipped quantity not available")
    elif po.order_qty and asn_qty > po.order_qty:
        flags.append(f"ASN quantity {asn_qty} is more than PO quantity {po.order_qty}")
    total = _total_on_list(r.observed_text)
    if total is not None and po.order_qty and total > po.order_qty:
        flags.append(f"packing list total {total} is more than PO quantity {po.order_qty}")
    missing = [k for k, v in need.items() if not _contains(v, r.observed_text)]
    if missing:
        flags.insert(0, f"not found on packing list: {', '.join(missing)}")
    if flags:
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, r.observed_text,
                       _sentence("; ".join(flags)) + " - QC to reconcile.", extracted)
    return Outcome(_ai_status(r), r.confidence, expected, r.observed_text,
                   f"PO details and ASN quantity found on packing list. {r.reason}", extracted, ai_decided=True)


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _total_on_list(text: str) -> int | None:
    """The number after 'TOTAL' on the packing list text, if the AI found one."""
    m = re.search(r"\btotal\b[^0-9]{0,20}(\d[\d,]*)", text or "", flags=re.I)
    return int(m.group(1).replace(",", "")) if m else None


def _inner_pack(insp: Inspection, inp: CheckInputs, visual: Outcome) -> Outcome:
    """BRD check 15: the visual check plus the piece count against the PO packing norm."""
    norm = _reading((insp.po.packing_norms or {}).get("pcs_per_inner"))
    if norm is None:
        if visual.status == CheckStatus.FAIL:
            return visual
        visual.status = CheckStatus.MANUAL_REVIEW
        visual.reason = f"No pieces-per-inner norm on PO - QC to verify the quantity. {visual.reason}"
        return visual
    visual.expected = f"{visual.expected}, {norm:g} pcs per inner"
    if INNER_PACK_FIELD not in inp.measured:
        visual.status = CheckStatus.MANUAL_REVIEW
        visual.reason = f"Enter readings for: {INNER_PACK_FIELD}. {visual.reason}"
        return visual
    count = _reading(inp.measured[INNER_PACK_FIELD])
    if count is None:
        visual.status = CheckStatus.MANUAL_REVIEW
        visual.reason = f"Invalid reading for: {INNER_PACK_FIELD} - enter a number."
        return visual
    visual.extracted["measured"] = {INNER_PACK_FIELD: count}
    visual.observed = f"{count:g} pcs; {visual.observed}".rstrip("; ")
    if count != norm:  # a counted mismatch is a fact, not an AI judgement
        visual.status, visual.confidence, visual.ai_decided = CheckStatus.FAIL, 1.0, False
        visual.reason = f"Inner pack has {count:g} pcs, packing norm is {norm:g}."
        return visual
    visual.reason = f"Quantity {count:g} pcs as per norm. {visual.reason}"
    return visual


_VENDOR_TASKS = {
    "carton": "Read the carton markings (supplier name / code, PO number, article, quantity) and inspect the carton "
              "condition: damage, crushing, moisture marks and visible packing defects.",
    "pocketing": "Read the supplier name / code and batch on the pocketing tag and inspect the visible pocketing fabric.",
    "zip": "Read the zip puller / tape branding (supplier) and inspect zip type, color, length and whether it runs smoothly.",
    "polybag": "Read the poly bag supplier print and markings and inspect the bag specification and condition.",
}


def _nominated_vendor(db: Session, insp: Inspection, check: CheckDef, frame: bytes, inp: CheckInputs, q: dict) -> Outcome:
    po = insp.po
    nominated = db.scalars(select(NominatedVendor).where(NominatedVendor.category == check.vendor_category)).all()
    release_connection(db)
    allowed = {_norm(v.supplier_code): v.supplier_name for v in nominated}
    expected = ", ".join(f"{v.supplier_name} ({v.supplier_code})" for v in nominated) or "no nominated vendor configured"
    task = _VENDOR_TASKS.get(check.vendor_category or "", "Read the supplier name / code / batch printed on the item "
                                                           "and check visible quality and damage.")
    r = get_provider().analyze(VisionTask(check.title, task, frame))
    lot = po_data.expected_supplier(po, check.vendor_category)
    if lot is not None:
        return _supplier_from_db(check, po, lot, allowed, expected, r, q)
    # No supplier recorded for this PO yet: fall back to the code / batch the vendor typed.
    supplier = inp.supplier_code or r.observed_text
    batch = str(inp.batch_no or "").strip()[:64]
    extracted = {"ai": r.__dict__, "supplier": supplier, "batch_no": batch, **q}
    observed = supplier + (f", batch {batch}" if batch else "")
    if not nominated:
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, observed, "Nominated vendor master is empty.", extracted)
    if not supplier:
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, "", "Supplier not identified - enter supplier code.", extracted)
    if _norm(supplier) not in allowed:
        # a typed supplier code is a fact; a name only the AI read off the item is its judgement
        return Outcome(CheckStatus.FAIL, 1.0 if inp.supplier_code else r.confidence, expected, observed,
                       "Supplier is not a nominated vendor.", extracted, ai_decided=not inp.supplier_code)
    name = allowed[_norm(supplier)]
    status = _ai_status(r)

    if check.vendor_category == "carton":
        # BRD 4D: grade, dimensions and board strength cannot be established from video, so the carton never
        # passes automatically. A visible defect can still fail it.
        marks = {"PO": po.po_number, "article": po_data.codes_for(po, insp.size).article_number}
        missing = [k for k, v in marks.items() if not _contains(v, r.observed_text)]
        marks_note = f"Markings missing: {', '.join(missing)}." if missing else "PO and article markings found."
        if status == CheckStatus.FAIL:
            return Outcome(status, r.confidence, expected, observed, f"Nominated supplier {name}. {r.reason}",
                           extracted, ai_decided=True)
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, observed,
                       f"Nominated supplier {name}. {marks_note} Carton grade, dimensions and board strength need QC "
                       f"confirmation or an attached test report (supporting document). Visual: {r.reason}", extracted)

    if not batch:  # BRD 18-20: supplier *and batch* details are verified
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, observed,
                       f"Nominated supplier {name}, but batch number not recorded - enter the batch number.", extracted)
    return Outcome(status, r.confidence, expected, observed, f"Nominated supplier {name}, batch {batch}. Visual: {r.reason}",
                   extracted, ai_decided=True)


def _supplier_from_db(check: CheckDef, po, lot: po_data.SupplierLot, allowed: dict, nominated_list: str,
                      r: AIResult, q: dict) -> Outcome:
    """Senior's decision (checks 17-20): supplier code and batch come from the database by PO; the vendor shows
    the tag and the system compares it with the database value. Mismatch or unreadable tag -> Manual Review."""
    needs_batch = check.vendor_category != "carton" and bool(lot.batch_no)
    expected = f"supplier {lot.supplier_code}" + (f", batch {lot.batch_no}" if needs_batch else "")
    extracted = {"ai": r.__dict__, "db_supplier": lot.supplier_code, "db_batch": lot.batch_no, **q}
    if allowed and _norm(lot.supplier_code) not in allowed:   # data fact: the PO's recorded supplier is not nominated
        return Outcome(CheckStatus.FAIL, 1.0, expected, "",
                       f"Supplier {lot.supplier_code} recorded for this PO is not a nominated vendor ({nominated_list}).",
                       extracted)
    text = r.observed_text if r.verdict != "unsure" else ""
    if not text:
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, "",
                       "Unable to read the supplier tag - show it closer.", extracted)
    code_ok = _contains(lot.supplier_code, text)
    batch_ok = not needs_batch or _contains(lot.batch_no, text)
    if not (code_ok and batch_ok):
        wrong = ", ".join(x for x, ok in (("supplier code", code_ok), ("batch", batch_ok)) if not ok)
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, text,
                       f"Tag does not match the database ({wrong}) - QC to verify.", extracted)
    name = allowed.get(_norm(lot.supplier_code), lot.supplier_code)
    match_note = f"Tag matches database: {name} ({lot.supplier_code})" + (f", batch {lot.batch_no}" if needs_batch else "")
    status = _ai_status(r)
    if check.vendor_category == "carton" and status != CheckStatus.FAIL:   # BRD 4D: never auto-passes
        return Outcome(CheckStatus.MANUAL_REVIEW, r.confidence, expected, text,
                       f"{match_note}. Carton grade, dimensions and board strength need QC confirmation or an attached test "
                       f"report (supporting document). Visual: {r.reason}", extracted)
    return Outcome(status, r.confidence, expected, text, f"{match_note}. Visual: {r.reason}", extracted, ai_decided=True)


def _reading(value) -> float | None:
    """A finite number, or None for NaN / infinity / booleans / text."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def measurement_targets(check: CheckDef, insp: Inspection) -> dict[str, tuple[float, float]] | None:
    """{reading: (target, tolerance)} from the PO, or None when the PO has no usable target for this check."""
    po = insp.po
    if check.po_field == "weight":
        raw = {"weight_g": (po.weight_target_g, po.weight_tolerance_g)}
    elif check.po_field == "gsm":
        raw = {"gsm": (po.gsm_target, po.gsm_tolerance)}
    else:
        chart = po.size_chart.get(insp.size) if isinstance(po.size_chart, dict) else None
        if not isinstance(chart, dict) or not chart:
            return None
        raw = chart
    targets: dict[str, tuple[float, float]] = {}
    for k, pair in raw.items():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            return None
        t, tol = _reading(pair[0]), _reading(pair[1])
        if t is None or tol is None or tol < 0:
            return None
        targets[k] = (t, tol)
    return targets or None


def required_inputs(insp: Inspection, check_no: int) -> list[str]:
    """Readings to ask the vendor for. None for a measurement the PO has no target for:
    the reading could not be checked, so asking (and waiting for it) is pointless."""
    check = BY_NO[check_no]
    if check.method == Method.MEASUREMENT and measurement_targets(check, insp) is None:
        return []
    if check_no == 15:  # inner pack: count the pieces when the PO has a packing norm
        return [INNER_PACK_FIELD] if _reading((insp.po.packing_norms or {}).get("pcs_per_inner")) is not None else []
    if check.method == Method.VENDOR_MASTER and po_data.expected_supplier(insp.po, check.vendor_category):
        return []   # supplier + batch come from the database; the vendor only shows the tag

    chart = insp.po.size_chart.get(insp.size) if isinstance(insp.po.size_chart, dict) else None
    keys = list(chart.keys()) if isinstance(chart, dict) else []
    return input_fields(check_no, keys)


_DISPLAY_FIELDS = {"weight": "weight_g", "gsm": "gsm"}   # readings shown on a scale / tester display


def _display_check(check: CheckDef, frame: bytes | None, typed: float) -> tuple[bool, str, dict]:
    """Senior's decision (checks 8, 10): typed reading is allowed, with the display visible on camera.
    Returns (mismatch, note, extracted). The AI only reads the display; an unreadable display never
    changes the result, a clearly different number sends the check to QC."""
    if frame is None or check.po_field not in _DISPLAY_FIELDS:
        return False, "", {}
    r = get_provider().analyze(VisionTask(
        check.title, "Read the number shown on the weighing scale / GSM tester display exactly. "
                     "Put only that number in observed_text; leave it empty if the display is not visible." + READ_ONLY,
        frame))
    shown = _reading(re.sub(r"[^0-9.\-]", "", r.observed_text)) if r.verdict != "unsure" and r.observed_text else None
    extra = {"display_ai": r.__dict__, "display_value": shown}
    if shown is None:
        return False, " Display not confirmed on camera - QC can check the photo.", extra
    if abs(shown - typed) > max(0.5, abs(typed) * 0.01):
        return True, f"Typed {typed:g} but the display shows {shown:g} - QC to verify.", extra
    return False, f" Display reading {shown:g} confirmed.", extra


def _measurement(check: CheckDef, insp: Inspection, inp: CheckInputs, q: dict, frame: bytes | None = None) -> Outcome:
    targets = measurement_targets(check, insp)
    if targets is None:
        return _manual("", "No target / tolerance on PO for this check - QC to verify.", quality=q)
    expected = ", ".join(f"{k} {t}±{tol}" for k, (t, tol) in targets.items())
    missing = [k for k in targets if k not in inp.measured]
    if missing:
        return _manual(expected, f"Enter readings for: {', '.join(missing)}.", quality=q)

    values = {k: _reading(inp.measured[k]) for k in targets}
    invalid = [k for k, v in values.items() if v is None]
    if invalid:  # NaN / infinity / text must never be compared (NaN would slip through as "in tolerance")
        return _manual(expected, f"Invalid reading for: {', '.join(invalid)} - enter a number.", quality=q)

    out = [k for k, (t, tol) in targets.items() if abs(values[k] - t) > tol + 1e-9]
    observed = ", ".join(f"{k} {values[k]:g}" for k in targets)
    extracted = {"measured": {k: values[k] for k in targets}, **q}
    field = _DISPLAY_FIELDS.get(check.po_field or "")
    mismatch, note, extra = _display_check(check, frame, values[field]) if field in values else (False, "", {})
    extracted.update(extra)
    if mismatch:   # the typed value is not what the display shows: do not decide on it
        return Outcome(CheckStatus.MANUAL_REVIEW, None, expected, observed, note, extracted)
    if out:
        return Outcome(CheckStatus.FAIL, 1.0, expected, observed, f"Out of tolerance: {', '.join(out)}.{note}", extracted)
    return Outcome(CheckStatus.PASS, 1.0, expected, observed, f"All readings within tolerance.{note}", extracted)
