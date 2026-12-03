"""AI root-cause analysis (RCA) + suggestion on the FIRST failure (senior's decision, 2026-11-27).

- AI-judged checks: the cause and suggestion come back in the same AI call that judged the photo (no extra cost).
- Rule-based checks (weight, GSM, measurements, barcode, Delta-E, counts, supplier, packing quantity): one extra
  AI call when the check fails, in the background so the inspection is not delayed.
- Repeat failures: the call gets every capture attempt, so the cause gets sharper.

The result is stored on the capture (`evidence.extracted["rca"]`) and, while QC has not written anything, pre-fills
the check's corrective action as "AI suggestion: ...". It is always a suggestion: QC confirms or edits it.
"""
import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.checklist import BY_NO
from app.core.config import settings
from app.models import BackgroundJob, CheckResult, CheckStatus, Evidence, Inspection
from app.services import jobs, po_data, storage
from app.services.ai_vision import FailureContext, MockProvider, NotConfiguredProvider, RCAResult, get_provider

log = logging.getLogger("qc.rca")
PREFIX = "AI suggestion: "


def is_failure(status, suggestion) -> bool:
    """A Fail, or a Fail the system suggested that waits for QC's confirmation."""
    return status == CheckStatus.FAIL or suggestion == CheckStatus.FAIL


def from_same_call(ai: dict | None) -> dict | None:
    """RCA the judging AI call already returned for an AI-judged check, if any."""
    if not ai or ai.get("verdict") != "fail" or not (ai.get("likely_cause") or ai.get("suggestion")):
        return None
    return {"source": "same_call", "cause_category": ai.get("cause_category") or "other",
            "likely_cause": ai.get("likely_cause", ""), "evidence": "; ".join(ai.get("defects") or []),
            "vendor_action": ai.get("suggestion", ""), "qc_action": "Confirm the defect on the photo before deciding.",
            "confidence": ai.get("confidence")}


def apply(chk: CheckResult, rca: dict) -> None:
    """Pre-fill the corrective action - only while QC has not reviewed or written one."""
    if rca.get("vendor_action") and chk.reviewer_id is None and not (chk.corrective_action or "").strip():
        chk.corrective_action = PREFIX + rca["vendor_action"]


def clear_ai_suggestion(chk: CheckResult) -> None:
    """A new capture replaces the AI's earlier suggestion (QC's own text is kept)."""
    if (chk.corrective_action or "").startswith(PREFIX):
        chk.corrective_action = ""


def _context(chk: CheckResult, insp: Inspection, latest: Evidence) -> FailureContext:
    attempts = [{"status": (e.extracted or {}).get("outcome", {}).get("status"),
                 "observed": (e.extracted or {}).get("outcome", {}).get("observed"),
                 "reason": (e.extracted or {}).get("outcome", {}).get("reason")}
                for e in sorted(chk.evidence, key=lambda e: e.id or 0)]
    po = insp.po
    try:
        frame = storage.read_file(latest.file_path)
    except (OSError, ValueError):
        frame = None
    return FailureContext(
        check_title=BY_NO[chk.check_no].title, check_method=BY_NO[chk.check_no].method,
        expected=chk.expected_value, observed=chk.observed_value, reason=chk.reason, attempts=attempts,
        po={"po_number": po.po_number, "article": po_data.codes_for(po, insp.size).article_number, "color": po.color_name, "size": insp.size,
            "weight": [po.weight_target_g, po.weight_tolerance_g], "gsm": [po.gsm_target, po.gsm_tolerance],
            "size_chart": (po.size_chart or {}).get(insp.size), "packing_norms": po.packing_norms,
            "order_qty": po.order_qty},
        frame=frame)


def _to_dict(r: RCAResult) -> dict:
    return {"source": "rca_call", "cause_category": r.cause_category, "likely_cause": r.likely_cause,
            "evidence": r.evidence, "vendor_action": r.vendor_action, "qc_action": r.qc_action,
            "confidence": r.confidence}


def explain_now(session_factory, evidence_id: int) -> dict | None:
    """Run the RCA call for one capture and store the result. Safe to call from a background thread."""
    with session_factory() as db:
        ev = db.get(Evidence, evidence_id)
        if ev is None or ev.discarded_at is not None:   # QC reset the check meanwhile: nothing to explain
            return None
        chk, insp = ev.check, ev.check.inspection
        result = get_provider().explain(_context(chk, insp, ev))
        if result is None:
            return None
        rca = _to_dict(result)
        ev.extracted = {**(ev.extracted or {}), "rca": rca}   # new dict, so the JSON change is saved
        newest = db.scalar(select(func.max(Evidence.id)).where(Evidence.check_result_id == chk.id,
                                                              Evidence.discarded_at.is_(None)))
        if newest == ev.id:   # a newer capture (e.g. a pass) came in meanwhile: keep the cause as history only
            apply(chk, rca)
        db.commit()
        log.info("RCA for inspection %s check %s: %s", insp.id, chk.check_no, rca["cause_category"])
        return rca


def queue(db: Session, evidence_id: int) -> BackgroundJob | None:
    """Queue the RCA call for a rule-based failure in the caller's transaction, so it survives a restart
    (services/jobs.py). None when no AI is configured (nothing to do)."""
    if not settings.ai_rca_enabled or isinstance(get_provider(), (MockProvider, NotConfiguredProvider)):
        return None
    return jobs.enqueue(db, "rca", {"evidence_id": evidence_id})


@jobs.handler("rca")
def _run_job(factory: sessionmaker, payload: dict) -> None:
    explain_now(factory, payload["evidence_id"])   # an error (AI down, timeout) raises: the job is retried


def latest(chk: CheckResult) -> dict | None:
    """The RCA of the latest capture, for the API."""
    if not chk.evidence:
        return None
    ev = max(chk.evidence, key=lambda e: e.id or 0)
    return (ev.extracted or {}).get("rca")
