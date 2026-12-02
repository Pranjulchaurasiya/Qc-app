"""Save one captured frame as evidence and run the checklist verification on it.
Shared by the REST endpoint (browser capture) and the live video agent.

Every capture is kept as an attempt: its Evidence row stores the result that capture produced
("outcome"), so a re-capture never erases what an earlier attempt showed. The CheckResult row
holds the latest result. If QC had already reviewed the check, that review is moved into the new
attempt's record ("replaced_review") and cleared, so the check shows the new result, not an old
reviewer's name next to it. A check QC failed cannot turn into a Pass by re-capturing: it goes to
Manual Review for QC to confirm.
"""
from sqlalchemy.orm import Session

from app.checklist import BY_NO
from app.models import CheckResult, CheckStatus, Evidence, Inspection, InspectionStatus
from app.services import alerts, jobs, rca, storage
from app.services.verification import CheckInputs, Outcome, release_connection, run_check


class EvidenceError(ValueError):
    pass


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
    if insp.status != InspectionStatus.IN_PROGRESS:
        raise EvidenceError("Inspection is not in progress")
    chk = next((c for c in insp.checks if c.check_no == check_no), None)
    if chk is None or check_no not in BY_NO:
        raise EvidenceError("Checklist point not found")
    if not frame:
        raise EvidenceError("Empty frame")

    path = storage.save_file(frame, f"evidence/{insp.id}/{check_no}")
    # Load what the checks read from the PO, then hand the connection back: the AI call can take 5-40 s.
    po = insp.po
    _ = (po.suppliers, po.shipments)
    release_connection(db)
    try:
        outcome = run_check(db, insp, BY_NO[check_no], frame, inputs)
        extracted = dict(outcome.extracted)
    except Exception as e:  # a bad image or AI failure must never silently pass
        outcome = Outcome(CheckStatus.MANUAL_REVIEW, None, chk.expected_value, "",
                          f"Automatic check failed ({type(e).__name__}) - QC to verify.")
        extracted = {"error": str(e)}

    db.refresh(chk)
    previous_status = chk.status
    review = _take_review(chk)
    rca.clear_ai_suggestion(chk)
    status = outcome.status
    reason = outcome.reason
    if _prior_qc_failed(chk, review) and status == CheckStatus.PASS:
        status = CheckStatus.MANUAL_REVIEW
        reason = f"QC failed this check earlier - QC to confirm the new capture. System: {outcome.reason}"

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
    ev = Evidence(file_path=path, extracted=extracted)
    chk.evidence.append(ev)
    db.flush()                           # ev.id for the job
    # Jobs are saved with the capture (one commit), so a restart cannot lose them - services/jobs.py
    rca_job = rca.queue(db, ev.id) if failed and not same_call else None   # rule-based failure: AI explains it
    alert_job = None
    if BY_NO[check_no].critical and status == CheckStatus.FAIL and previous_status != CheckStatus.FAIL:
        alert_job = alerts.notify_critical(db, insp, check_no, reason)   # BRD 4C: escalate to the QC authority
    db.commit()
    jobs.kick(db, rca_job, alert_job)
    return chk
