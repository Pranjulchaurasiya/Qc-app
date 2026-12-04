"""Capture integrity: is every photo of ONE inspection really of the same garment? (user request 2026-12-04)

Loophole: each check is its own photo, so a vendor could show the taffeta label of one garment, the barcode of
another and the colour of a third. Two guards, both checked by the AI on every capture, in the background:

1. Session code - each inspection gets a random code (e.g. "K7P4"). The vendor writes it on a slip and keeps it
   next to the garment; it must be readable in every photo. An old photo or a photo of another session has no
   code or another one.
2. Same garment - the capture of check 1 (the whole garment) is the anchor. For every later check that shows the
   garment or something attached to it, the AI compares the fabric / colour / print visible around the label
   with the anchor.

The result is stored on the capture (`evidence.extracted["integrity"]`) and shown on the check. It never changes
a check's Pass / Fail by itself: QC sees the flag and decides. Autopilot never approves an inspection with an
open flag (`blocks_autopilot`). A flag on a check QC has reviewed is QC's decision and no longer blocks.
"""
import logging
import re
import secrets
from datetime import datetime, timezone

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
# pack, carton, pocketing and poly bag (10, 14, 15, 17, 18, 20) show no garment: only the session code is checked.
GARMENT_CHECKS = frozenset({2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 16, 19})


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def enabled() -> bool:
    return settings.integrity_check_enabled and not isinstance(get_provider(), (MockProvider, NotConfiguredProvider))


def queue(db: Session, insp: Inspection, evidence_id: int) -> BackgroundJob | None:
    """Queue the integrity check of one capture in the caller's transaction. None when there is nothing to check
    with (no AI) or nothing to check against (inspection started before session codes existed)."""
    if not insp.session_code or not enabled():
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


def _messages(code: str, same: str, expected: str, seen: str) -> tuple[str, list[str]]:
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
    return level, msgs


def _anchor(insp: Inspection) -> Evidence | None:
    chk = next((c for c in insp.checks if c.check_no == ANCHOR_CHECK), None)
    return chk.evidence[-1] if chk is not None and chk.evidence else None


def assess(expected: str, frame: bytes, anchor_frame: bytes | None) -> dict:
    """One AI look at a capture: is the session code on it, and is it the garment of the anchor photo?"""
    ask = ("This is an anti-fraud check, not a quality check. "
           "1) A paper slip with a handwritten or printed code of 4 letters / digits should be visible in the "
           "live frame. Read it exactly. Ignore barcodes, prices, sizes and article numbers on labels and tags - "
           "they are not the code. If no such slip is visible answer CODE: none. ")
    if anchor_frame is not None:
        ask += ("2) The first image is the same vendor's earlier photo of the whole garment. Is the garment (or "
                "the garment the label / trim is attached to) in the live frame the SAME garment - same fabric, "
                "colour, print and trims? Ignore lighting, angle and distance. Answer SAME_GARMENT: yes, no, or "
                "unclear when too little of the garment is visible to tell. ")
    ask += ("Put exactly this in observed_text: CODE: <code or none>"
            + (" | SAME_GARMENT: <yes / no / unclear>" if anchor_frame is not None else "")
            + ". verdict: pass when the code is readable"
            + (" and it is the same garment" if anchor_frame is not None else "")
            + ", fail when it clearly is not, unsure otherwise. Give the reason in one short sentence.")
    r = get_provider().analyze(VisionTask("Capture integrity (same garment, session code)", ask, frame,
                                          reference=anchor_frame,
                                          reference_label="EARLIER PHOTO of the whole garment (check 1):"))

    seen = _field(r.observed_text, "CODE")
    code = judge_code(expected, seen)
    same = _same(_field(r.observed_text, "SAME_GARMENT")) if anchor_frame is not None else "skipped"
    level, msgs = _messages(code, same, expected, _norm(seen) or "nothing")
    return {"level": level, "code": code, "code_seen": _norm(seen), "same_garment": same, "messages": msgs,
            "ai_reason": r.reason, "checked_at": datetime.now(timezone.utc).isoformat()}


def check_now(session_factory, evidence_id: int) -> dict | None:
    """Run the integrity check for one capture and store the result. Safe to call from a background thread."""
    with session_factory() as db:
        ev = db.get(Evidence, evidence_id)
        if ev is None or ev.discarded_at is not None:
            return None
        chk, insp = ev.check, ev.check.inspection
        expected = insp.session_code
        if not expected:
            return None
        anchor = _anchor(insp) if chk.check_no in GARMENT_CHECKS else None
        try:
            frame = storage.read_file(ev.file_path)
            anchor_frame = storage.read_file(anchor.file_path) if anchor is not None else None
        except (OSError, ValueError):
            return None
        db.rollback()   # hand the connection back: the AI call can take 5-40 s

        result = {**assess(expected, frame, anchor_frame),
                  "anchor_evidence_id": anchor.id if anchor is not None else None}
        ev = db.get(Evidence, evidence_id)
        if ev is None:
            return None
        ev.extracted = {**(ev.extracted or {}), "integrity": result}   # new dict, so the JSON change is saved
        db.commit()
        if result["level"] != "ok":
            log.warning("integrity %s on inspection %s check %s: %s", result["level"], insp.id, chk.check_no,
                        "; ".join(result["messages"]))
        return result


@jobs.handler("integrity")
def _run_job(factory: sessionmaker, payload: dict) -> None:
    check_now(factory, payload["evidence_id"])   # an error (AI down, timeout) raises: the job is retried


def latest(chk: CheckResult) -> dict | None:
    """The integrity result of the check's newest capture, for the API. None while it is still being checked."""
    if not chk.evidence:
        return None
    return (chk.evidence[-1].extracted or {}).get("integrity")


def blocks_autopilot(insp: Inspection) -> str | None:
    """Why the system must not approve this inspection by itself, or None. A check QC has reviewed is QC's call."""
    if not insp.session_code or not enabled():
        return None
    for chk in insp.checks:
        if chk.reviewer_id is not None or not chk.evidence:
            continue
        result = latest(chk)
        if result is None:
            return f"capture integrity of check {chk.check_no} not checked yet"
        if result.get("level") != "ok":
            return f"capture integrity flag on check {chk.check_no} - QC must decide"
    return None
