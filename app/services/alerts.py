"""Escalation to the QC authority (BRD 4C "escalate critical mismatches", section 6 "escalation").

- `open_alerts()`: what QC / approvers must act on now - open inspections with a failed critical check, and
  submitted inspections waiting for a decision. Served by GET /api/dashboard/alerts.
- `notify_critical()`: when a critical check becomes Fail, POST a short message to ALERT_WEBHOOK_URL
  (a Teams / Slack incoming webhook or an email gateway). Off when the URL is empty. Sent in the background
  with a short timeout, so a slow or broken webhook never delays or breaks the inspection.
"""
import json
import logging
import threading
import urllib.request
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.checklist import BY_NO
from app.core.config import settings
from app.models import CheckStatus, Inspection, InspectionStatus

log = logging.getLogger("qc.alerts")
OPEN = (InspectionStatus.IN_PROGRESS, InspectionStatus.SUBMITTED)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def open_alerts(db: Session) -> dict:
    now = datetime.now(timezone.utc)
    rows = db.scalars(select(Inspection).where(Inspection.status.in_(OPEN))
                      .options(selectinload(Inspection.checks), selectinload(Inspection.po))).all()
    critical, waiting = [], []
    for insp in rows:
        head = {"inspection_id": insp.id, "po_number": insp.po.po_number, "vendor_code": insp.po.vendor_code,
                "color": insp.color_name, "size": insp.size, "status": insp.status}
        failed = [c for c in insp.checks if c.status == CheckStatus.FAIL and BY_NO[c.check_no].critical]
        if failed:
            critical.append({**head, "critical_checks": [
                {"check_no": c.check_no, "title": BY_NO[c.check_no].title, "reason": c.reason} for c in failed]})
        if insp.status == InspectionStatus.SUBMITTED:
            submitted = _aware(insp.submitted_at)
            waiting.append({**head, "open_reviews": sum(c.status == CheckStatus.MANUAL_REVIEW for c in insp.checks),
                            "waiting_hours": round((now - submitted).total_seconds() / 3600, 1) if submitted else None})
    waiting.sort(key=lambda w: -(w["waiting_hours"] or 0))
    return {"critical_failures": critical, "waiting_for_decision": waiting,
            "counts": {"critical_failures": len(critical), "waiting_for_decision": len(waiting)}}


def _post(url: str, payload: dict) -> None:
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception as e:   # never let an alert problem affect the inspection
        log.warning("alert webhook failed: %s", e)


def notify_critical(insp: Inspection, check_no: int, reason: str, by: str = "system") -> bool:
    """Send the critical-failure alert. Returns True if a message was sent (queued)."""
    url = settings.alert_webhook_url.strip()
    if not url:
        return False
    title = BY_NO[check_no].title
    payload = {
        "text": (f"QC ALERT - critical check failed: inspection {insp.id}, PO {insp.po.po_number}, vendor "
                 f"{insp.po.vendor_code}, {insp.color_name} / {insp.size} - check {check_no} '{title}': {reason} "
                 f"(by {by}). Approval is blocked unless an authorized exception is recorded."),
        "inspection_id": insp.id, "po_number": insp.po.po_number, "vendor_code": insp.po.vendor_code,
        "check_no": check_no, "check": title, "reason": reason, "by": by,
    }
    threading.Thread(target=_post, args=(url, payload), daemon=True).start()
    return True
