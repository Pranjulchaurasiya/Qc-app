"""Capture integrity: is every photo of ONE inspection really of the same garment, and is it a new photo?

Loophole (user, 2026-12-04): each check is its own photo, so a vendor could show the taffeta label of one garment,
the barcode of another and the colour of a third - or a photo used before. Three guards. The first two are
automatic: the vendor does nothing extra (user, 2026-12-05 - a slip in every photo is not workable).

1. Photo memory - every capture gets a signature (`photo_signature`, a 256-bit difference hash) stored on the
   capture (`evidence.phash`). A new capture that is almost identical to a capture of ANOTHER inspection is a
   reused photo. Checked at once on our server, no AI call.
2. Same garment - the capture of check 1 (the whole garment) is the anchor. For every later check that shows the
   garment or something attached to it, the AI compares the fabric / colour / print visible around the label
   with the anchor. One AI call per capture, in the background.
3. Session code (off unless SESSION_CODE_REQUIRED=true, e.g. for a vendor that is not trusted) - the inspection's
   random code must be readable on a slip in every photo.

The result is shown on the check (`latest`). It never changes a check's Pass / Fail by itself: QC sees the flag
and decides. Autopilot never approves an inspection with an open flag (`blocks_autopilot`). A flag on a check QC
has reviewed is QC's decision and no longer blocks.

Limit: two pieces of the same style look the same to all of this. Which piece is inspected needs a random
carton / piece pick, not a fingerprint.
"""
import io
import logging
import re
import secrets
from datetime import datetime, timezone

import numpy as np
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.models import BackgroundJob, CheckResult, Evidence, Inspection
from app.services import jobs, storage
from app.services.ai_vision import MockProvider, NotConfiguredProvider, VisionTask, get_provider

log = logging.getLogger("qc.integrity")

ALPHABET = "ACEFHJKLMNPRTUVWXY3479"   # no look-alikes (0/O, 1/I, 5/S, 8/B, 2/Z, 6/G) - it is handwritten
CODE_LENGTH = 4
ANCHOR_CHECK = 1                      # the whole garment, flat
# Checks whose photo shows the garment itself or something attached to it. The GSM cut-out, packing list, inner
# pack, carton, pocketing and poly bag (10, 14, 15, 17, 18, 20) show no garment: nothing to compare.
GARMENT_CHECKS = frozenset({2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 16, 19})
# Label close-ups: a label alone can come from any garment, so "can't tell" here is a warning for QC, not silence
# (user request 2026-12-07). The vendor is asked to keep some of the garment around the label in the photo.
LABEL_CHECKS = frozenset({4, 5, 6})
HASH_SIDE = 16                        # 16 x 16 = 256 bits
# Two shots of the same scene (camera moved, garment touched) differ in far more bits; the same file re-encoded
# or resized differs in a handful.
REUSED_MAX_BITS = 10


# ---- 1. photo memory -------------------------------------------------------------------------------------------

def photo_signature(data: bytes) -> str | None:
    """Difference hash of the photo as 64 hex characters, or None for an unreadable / featureless image
    (a blank wall hashes to almost nothing and would "match" every other blank photo)."""
    try:
        img = Image.open(io.BytesIO(data)).convert("L").resize((HASH_SIDE + 1, HASH_SIDE), Image.LANCZOS)
    except Exception:
        return None
    px = np.asarray(img, dtype=np.int16)
    if float(px.std()) < 4.0:
        return None
    bits = (px[:, 1:] > px[:, :-1]).flatten()
    return f"{int(''.join('1' if b else '0' for b in bits), 2):0{HASH_SIDE * HASH_SIDE // 4}x}"


def _distance(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


def find_reused(db: Session, insp: Inspection, signature: str | None) -> dict | None:
    """The closest capture of another inspection that is almost the same picture, if any. Captures of this
    inspection are skipped: a retake of the same scene is normal."""
    if not signature or not settings.integrity_check_enabled:
        return None
    rows = db.execute(select(Evidence.id, Evidence.phash, CheckResult.check_no, CheckResult.inspection_id)
                      .join(CheckResult, CheckResult.id == Evidence.check_result_id)
                      .where(Evidence.phash.is_not(None), CheckResult.inspection_id != insp.id)).all()
    best = min(((_distance(signature, r.phash), r) for r in rows), key=lambda x: x[0], default=None)
    if best is None or best[0] > REUSED_MAX_BITS:
        return None
    return {"evidence_id": best[1].id, "inspection_id": best[1].inspection_id, "check_no": best[1].check_no,
            "bits_different": best[0]}


# ---- 2. same garment, 3. session code (one AI look) ------------------------------------------------------------

def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def code_for(insp: Inspection) -> str:
    """The session code the vendor must show, or "" when no slip is asked for."""
    return insp.session_code if settings.session_code_required else ""


def enabled() -> bool:
    return settings.integrity_check_enabled and not isinstance(get_provider(), (MockProvider, NotConfiguredProvider))


def _ai_checked(insp: Inspection, check_no: int) -> bool:
    return bool(code_for(insp)) or check_no in GARMENT_CHECKS


def queue(db: Session, insp: Inspection, check_no: int, evidence_id: int) -> BackgroundJob | None:
    """Queue the AI look at one capture in the caller's transaction. None when there is no AI or nothing to ask."""
    if not enabled() or not _ai_checked(insp, check_no):
        return None
    return jobs.enqueue(db, "integrity", {"evidence_id": evidence_id})


def _norm(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


def _field(text: str, name: str) -> str:
    m = re.search(rf"{name}\s*[:=]\s*([^|;\n]+)", text or "", re.IGNORECASE)
    return m.group(1).strip() if m else ""


def judge_code(expected: str, seen: str) -> str:
    """ok / missing / unclear / different. One wrong character is "unclear": handwriting is easily misread."""
    want, got = _norm(expected), _norm(seen)
    if not got or got in ("NONE", "NO", "NOTVISIBLE", "UNREADABLE"):
        return "missing"
    if want in got:
        return "ok"
    if len(got) == len(want) and sum(a != b for a, b in zip(want, got)) == 1:
        return "unclear"
    return "different"


def _same(answer: str) -> str:
    a = answer.strip().lower()
    return "yes" if a.startswith("yes") else "no" if a.startswith("no") else "unclear"


def _messages(code: str, same: str, expected: str, seen: str, label: bool = False) -> tuple[str, list[str]]:
    """(level, messages): alert = looks like another garment / session, warn = could not be confirmed."""
    level, msgs = "ok", []
    if code == "different":
        level = "alert"
        msgs.append(f"Session code on the photo is {seen}, not {expected} - photo of another inspection?")
    elif code == "missing":
        level = "warn"
        msgs.append(f"Session code {expected} is not visible in the photo.")
    elif code == "unclear":
        level = "warn"
        msgs.append(f"Session code not clearly readable (read {seen}, expected {expected}).")
    if same == "no":
        level = "alert"
        msgs.append("Does not look like the garment shown at check 1 - possibly a different garment.")
    elif same == "unclear" and label:
        level = "alert" if level == "alert" else "warn"
        msgs.append("Same garment not confirmed - no fabric visible around the label. QC to check it is on the "
                    "garment of check 1.")
    return level, msgs


def _anchor(insp: Inspection) -> Evidence | None:
    chk = next((c for c in insp.checks if c.check_no == ANCHOR_CHECK), None)
    return chk.evidence[-1] if chk is not None and chk.evidence else None


def assess(expected: str, frame: bytes, anchor_frame: bytes | None, label: bool = False) -> dict:
    """One AI look at a capture: is it the garment of the anchor photo and, when a code is asked for
    (`expected`), is the code on it? No AI call when there is neither an anchor nor a code."""
    now = datetime.now(timezone.utc).isoformat()
    if not expected and anchor_frame is None:
        return {"level": "ok", "code": "skipped", "code_seen": "", "same_garment": "skipped", "messages": [],
                "ai_reason": "", "checked_at": now}
    ask, form, good = "This is an anti-fraud check, not a quality check. ", [], []
    if anchor_frame is not None:
        ask += ("The first image is the same vendor's earlier photo of the whole garment. Is the garment (or the "
                "garment the label / trim is attached to) in the live frame the SAME garment - same fabric, colour, "
                "print and trims? Ignore lighting, angle and distance. Answer SAME_GARMENT: yes, no, or unclear "
                "when too little of the garment is visible to tell. "
                + ("The live frame is a close-up of a label: judge the fabric visible around the label; if there is "
                   "none, answer unclear. " if label else ""))
        form.append("SAME_GARMENT: <yes / no / unclear>")
        good.append("it is the same garment")
    if expected:
        ask += ("A paper slip with a handwritten or printed code of 4 letters / digits should be visible in the "
                "live frame. Read it exactly. Ignore barcodes, prices, sizes and article numbers on labels and "
                "tags - they are not the code. If no such slip is visible answer CODE: none. ")
        form.append("CODE: <code or none>")
        good.append("the code is readable")
    ask += (f"Put exactly this in observed_text: {' | '.join(form)}. verdict: pass when {' and '.join(good)}, "
            "fail when it clearly is not, unsure otherwise. Give the reason in one short sentence.")
    r = get_provider().analyze(VisionTask("Capture integrity (same garment)", ask, frame, reference=anchor_frame,
                                          reference_label="EARLIER PHOTO of the whole garment (check 1):"))

    seen = _field(r.observed_text, "CODE") if expected else ""
    code = judge_code(expected, seen) if expected else "skipped"
    same = _same(_field(r.observed_text, "SAME_GARMENT")) if anchor_frame is not None else "skipped"
    level, msgs = _messages(code, same, expected, _norm(seen) or "nothing", label)
    return {"level": level, "code": code, "code_seen": _norm(seen), "same_garment": same, "messages": msgs,
            "ai_reason": r.reason, "checked_at": now}


def check_now(session_factory, evidence_id: int) -> dict | None:
    """Run the AI look for one capture and store the result. Safe to call from a background thread."""
    with session_factory() as db:
        ev = db.get(Evidence, evidence_id)
        if ev is None or ev.discarded_at is not None:
            return None
        chk, insp = ev.check, ev.check.inspection
        check_no, insp_id, expected = chk.check_no, insp.id, code_for(insp)
        anchor = _anchor(insp) if check_no in GARMENT_CHECKS else None
        anchor_id = anchor.id if anchor is not None else None
        try:
            frame = storage.read_file(ev.file_path)
            anchor_frame = storage.read_file(anchor.file_path) if anchor is not None else None
        except (OSError, ValueError):
            return None
        db.rollback()   # hand the connection back: the AI call can take 5-40 s

        result = {**assess(expected, frame, anchor_frame, label=check_no in LABEL_CHECKS),
                  "anchor_evidence_id": anchor_id}
        ev = db.get(Evidence, evidence_id)
        if ev is None:
            return None
        ev.extracted = {**(ev.extracted or {}), "integrity": result}   # new dict, so the JSON change is saved
        db.commit()
        if result["level"] != "ok":
            log.warning("integrity %s on inspection %s check %s: %s", result["level"], insp_id, check_no,
                        "; ".join(result["messages"]))
        return result


@jobs.handler("integrity")
def _run_job(factory: sessionmaker, payload: dict) -> None:
    check_now(factory, payload["evidence_id"])   # an error (AI down, timeout) raises: the job is retried


# ---- what QC sees, and autopilot --------------------------------------------------------------------------------

def latest(chk: CheckResult) -> dict | None:
    """Photo memory + AI look of the check's newest capture, for the API. None when nothing was checked (yet)."""
    if not chk.evidence:
        return None
    extracted = chk.evidence[-1].extracted or {}
    ai, reused, geo = extracted.get("integrity"), extracted.get("reused"), extracted.get("geo")
    if ai is None and reused is None and geo is None:
        return None
    out = dict(ai or {"level": "ok", "code": "skipped", "same_garment": "pending", "messages": []})
    out["messages"] = list(out.get("messages") or [])
    if reused:
        out["level"] = "alert"
        out["reused"] = reused
        out["messages"] = [f"Almost the same picture as a photo of inspection #{reused['inspection_id']} "
                           f"(check {reused['check_no']}) - possibly a reused photo."] + out["messages"]
    if geo:   # where the phone was (services/geofence.py); "no factory point yet" is shown but not a flag
        out["geo"] = geo
        if geo.get("level") in ("warn", "alert"):
            out["messages"].append(geo["message"])
            if geo["level"] == "alert" or out["level"] == "ok":
                out["level"] = geo["level"]
    return out


def blocks_autopilot(insp: Inspection) -> str | None:
    """Why the system must not approve this inspection by itself, or None. A check QC has reviewed is QC's call."""
    for chk in insp.checks:   # geofence: away / not shared / no factory point confirmed yet
        geo = (chk.evidence[-1].extracted or {}).get("geo") if chk.reviewer_id is None and chk.evidence else None
        if geo and geo.get("state") != "at_factory":
            return f"location of check {chk.check_no}: {geo.get('message') or geo.get('state')} - QC must decide"
    if not settings.integrity_check_enabled:
        return None
    ai = enabled()
    for chk in insp.checks:
        if chk.reviewer_id is not None or not chk.evidence:
            continue
        extracted = chk.evidence[-1].extracted or {}
        if extracted.get("reused"):
            return f"photo of check {chk.check_no} looks reused - QC must decide"
        if not ai or not _ai_checked(insp, chk.check_no):
            continue
        result = extracted.get("integrity")
        if result is None:
            return f"capture integrity of check {chk.check_no} not checked yet"
        if result.get("level") != "ok":
            return f"capture integrity flag on check {chk.check_no} - QC must decide"
    return None
