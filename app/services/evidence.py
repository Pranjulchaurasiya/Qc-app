"""Save one captured frame as evidence and run the checklist verification on it.
Shared by the REST endpoint (browser capture) and the live video agent.

Every capture is kept as an attempt: its Evidence row stores the result that capture produced
("outcome"), so a re-capture never erases what an earlier attempt showed. The CheckResult row
holds the latest result. If QC had already reviewed the check, that review is moved into the new
attempt's record ("replaced_review") and cleared, so the check shows the new result, not an old
reviewer's name next to it. A check QC failed cannot turn into a Pass by re-capturing: it goes to
Manual Review for QC to confirm.
"""
import dataclasses
from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.checklist import BY_NO
from app.models import CheckResult, CheckStatus, Evidence, Inspection, InspectionStatus, User
from app.services import alerts, geofence, integrity, jobs, rca, storage
from app.services.verification import CheckInputs, Outcome, release_connection, run_check


class EvidenceError(ValueError):
    pass


# One tag photo, several checks (user request 2026-12-03): the barcode / price tag captured for check 2 also shows
# the PRODUCT (MC, check 3), so check 3 gets the same photo while still pending. A shared result is kept only when
# it is clear; otherwise the check stays pending and the vendor is asked for it as usual.
# Check 6 is NOT filled from the price tag (BRD 4B, 2026-12-04): the vendor shows the taffeta label itself, and
# check 6 compares it with the PO and with the price tag read at check 2.
SHARED_PHOTO = {2: (3,)}
PRICE_TAG_CHECK, TAFFETA_CHECK = 2, 6


def _price_tag_read(insp: Inspection) -> dict | None:
    """What check 2 read on the price tag (EAN, article ...), from its newest capture - for check 6."""
    chk = next((c for c in insp.checks if c.check_no == PRICE_TAG_CHECK), None)
    for ev in reversed(chk.evidence if chk is not None else []):
        read = (ev.extracted or {}).get("tag_read")
        if read:
            return dict(read)
    return None


def _clear(outcome: Outcome) -> bool:
    return outcome.status in (CheckStatus.PASS, CheckStatus.FAIL) or outcome.suggestion is not None


def _take_review(chk: CheckResult) -> dict | None:
    """Remove QC's review from the check and return it for the attempt history."""
    if chk.reviewer_id is None:
        return None
    review = {"status": chk.status, "reviewer_id": chk.reviewer_id, "comment": chk.reviewer_comment,
              "corrective_action": chk.corrective_action, "ai_status": chk.ai_status}
    chk.reviewer_id = None
    chk.reviewer_comment = chk.corrective_action = ""
    return review


def _prior_qc_failed(chk: CheckResult, taken_review: dict | None) -> bool:
    """True if QC's most recent review on this check was Fail (persists across multiple re-captures)."""
    if taken_review is not None:
        return taken_review["status"] == CheckStatus.FAIL
    latest = max((e for e in chk.evidence if (e.extracted or {}).get("replaced_review")),
                 key=lambda e: e.id or 0, default=None)
    return bool(latest and latest.extracted["replaced_review"]["status"] == CheckStatus.FAIL)


def record_evidence(db: Session, insp: Inspection, check_no: int, frame: bytes, inputs: CheckInputs,
                    source: str = "upload") -> CheckResult:
    chk = _record(db, insp, check_no, frame, inputs, source)
    for other in SHARED_PHOTO.get(check_no, ()):
        target = next((c for c in insp.checks if c.check_no == other), None)
        if target is None:
            continue
        db.refresh(target)
        if target.status != CheckStatus.PENDING or target.evidence:
            continue   # already captured / reviewed: never overwritten by a shared photo
        newest = chk.evidence[-1] if chk.evidence else None
        tag = ((newest.extracted or {}).get("tag_read") or {}) if newest is not None else {}
        conf = ((newest.extracted or {}).get("ai") or {}).get("confidence") if newest is not None else None
        shared_inputs = CheckInputs(tag_read={**tag, "confidence": conf} if tag.get("product") else None)
        try:
            _record(db, insp, other, frame, shared_inputs, f"{source}:photo of check {check_no}", only_if_clear=True)
        except EvidenceError:
            pass
    return chk


def _record(db: Session, insp: Inspection, check_no: int, frame: bytes, inputs: CheckInputs, source: str,
            only_if_clear: bool = False) -> CheckResult:
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise EvidenceError("Inspection is not in progress")
    chk = next((c for c in insp.checks if c.check_no == check_no), None)
    if chk is None or check_no not in BY_NO:
        raise EvidenceError("Checklist point not found")
    if not frame:
        raise EvidenceError("Empty frame")

    # Load what the checks read from the PO, then hand the connection back: the AI call can take 5-40 s.
    po = insp.po
    _ = (po.suppliers, po.shipments)
    if check_no == TAFFETA_CHECK and inputs.tag_read is None:
        inputs = dataclasses.replace(inputs, tag_read=_price_tag_read(insp))   # compare the two labels
    geo = geofence.snapshot(db, insp)   # where the vendor's phone was when this photo was taken
    release_connection(db)
    try:
        outcome = run_check(db, insp, BY_NO[check_no], frame, inputs)
        extracted = dict(outcome.extracted)
    except Exception as e:  # a bad image or AI failure must never silently pass
        outcome = Outcome(CheckStatus.MANUAL_REVIEW, None, chk.expected_value, "",
                          f"Automatic check failed ({type(e).__name__}) - QC to verify.")
        extracted = {"error": str(e)}
    if only_if_clear and not _clear(outcome):
        db.refresh(chk)
        return chk   # not clear on the shared photo: stays pending, the vendor shows it for this check
    path = storage.save_file(frame, f"evidence/{insp.id}/{check_no}")

    db.refresh(chk)
    previous_status = chk.status
    review = _take_review(chk)
    rca.clear_ai_suggestion(chk)
    status = outcome.status
    reason = outcome.reason
    if _prior_qc_failed(chk, review) and status == CheckStatus.PASS:
        status = CheckStatus.MANUAL_REVIEW
        reason = f"QC failed this check earlier - QC to confirm the new capture. System: {outcome.reason}"
    if only_if_clear:
        reason = f"From the tag photo of check {source.rsplit(' ', 1)[-1]}. {reason}"

    chk.ai_status = outcome.status
    chk.status = status
    chk.confidence = outcome.confidence
    chk.expected_value = outcome.expected
    chk.observed_value = outcome.observed
    chk.reason = reason
    extracted.update(source=source, outcome={
        "status": status, "ai_status": outcome.status, "confidence": outcome.confidence,
        "suggestion": outcome.suggestion, "ai_decided": outcome.ai_decided,
        "expected": outcome.expected, "observed": outcome.observed, "reason": reason})
    if review:
        extracted["replaced_review"] = review
    failed = rca.is_failure(status, outcome.suggestion)
    same_call = rca.from_same_call(extracted.get("ai")) if failed else None
    if same_call:                        # AI-judged check: cause + suggestion came with the verdict
        extracted["rca"] = same_call
        rca.apply(chk, same_call)
    signature = integrity.photo_signature(frame)
    reused = integrity.find_reused(db, insp, signature)   # almost the same picture as in another inspection?
    if reused:
        extracted["reused"] = reused
    if geo is not None:
        extracted["geo"] = geo
    ev = Evidence(file_path=path, extracted=extracted, phash=signature)
    chk.evidence.append(ev)
    db.flush()                           # ev.id for the job
    # Jobs are saved with the capture (one commit), so a restart cannot lose them - services/jobs.py
    rca_job = rca.queue(db, ev.id) if failed and not same_call else None   # rule-based failure: AI explains it
    alert_job = None
    if BY_NO[check_no].critical and status == CheckStatus.FAIL and previous_status != CheckStatus.FAIL:
        alert_job = alerts.notify_critical(db, insp, check_no, reason)   # BRD 4C: escalate to the QC authority
    integrity_job = integrity.queue(db, insp, check_no, ev.id)   # same garment as check 1? (background)
    db.commit()
    jobs.kick(db, rca_job, alert_job, integrity_job)
    return chk


def reset_check(db: Session, insp: Inspection, check_no: int, user: User, reason: str = "") -> CheckResult:
    """QC resets a check: its captures stop counting and it goes back to Pending, so the vendor captures it again.
    Nothing is deleted - the earlier captures stay in the audit trail with who reset them, when and why, and the
    check's state before the reset is stored on the newest of them. Only while the inspection is in progress."""
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise EvidenceError("Only an inspection in progress can have a check reset")
    chk = next((c for c in insp.checks if c.check_no == check_no), None)
    if chk is None or check_no not in BY_NO:
        raise EvidenceError("Checklist point not found")
    if not chk.evidence and chk.status == CheckStatus.PENDING:
        raise EvidenceError("Nothing to reset - the check is still pending")
    now = datetime.now(timezone.utc)
    by = user.full_name or user.username
    if chk.evidence:
        newest = chk.evidence[-1]
        newest.extracted = {**(newest.extracted or {}), "reset": {   # new dict, so the JSON change is saved
            "by": by, "user_id": user.id, "at": now.isoformat(), "reason": reason,
            "status_before": chk.status, "ai_status_before": chk.ai_status, "reason_before": chk.reason,
            "reviewer_id_before": chk.reviewer_id, "reviewer_comment_before": chk.reviewer_comment,
            "corrective_action_before": chk.corrective_action}}
        db.flush()
    db.execute(update(Evidence).where(Evidence.check_result_id == chk.id, Evidence.discarded_at.is_(None))
               .values(discarded_at=now, discarded_by_id=user.id, discard_reason=reason))
    chk.status = CheckStatus.PENDING
    chk.ai_status = chk.confidence = chk.reviewer_id = None
    chk.observed_value = chk.reason = chk.reviewer_comment = chk.corrective_action = ""
    db.commit()
    db.refresh(chk)          # reload the list of captures that count (now empty)
    return chk
