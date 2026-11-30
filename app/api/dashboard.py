"""Reports & dashboard: PO-wise, vendor-wise, article-wise, checklist-wise (BRD section 6)."""
from collections import Counter, defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import require
from app.checklist import BY_NO
from app.core.database import get_db
from app.services import alerts, autopilot, pilot
from app.services import vendor_performance as vendor_performance_report
from app.models import CheckResult, CheckStatus, Inspection, InspectionStatus, PurchaseOrder, Role, User

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/summary")
def summary(db: Session = Depends(get_db), _: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """Counts are done by the database (GROUP BY), so the cost does not grow with the number of inspections
    loaded into memory: a handful of queries whether there are 10 or 100,000 inspections."""
    def grouped(column) -> dict[str, Counter]:
        out: dict[str, Counter] = defaultdict(Counter)
        rows = db.execute(select(column, Inspection.status, func.count()).join(PurchaseOrder)
                          .group_by(column, Inspection.status))
        for key, status, n in rows:
            out[key][status] = n
        return out

    by_status = Counter({status: n for status, n in db.execute(
        select(Inspection.status, func.count()).group_by(Inspection.status))})
    by_check: dict[int, Counter] = defaultdict(Counter)
    for no, status, n in db.execute(select(CheckResult.check_no, CheckResult.status, func.count())
                                    .group_by(CheckResult.check_no, CheckResult.status)):
        by_check[no][status] = n
    fails = Counter({no: c[CheckStatus.FAIL] for no, c in by_check.items() if c[CheckStatus.FAIL]})
    auto_approved = db.scalar(select(func.count()).select_from(Inspection).where(
        Inspection.status == InspectionStatus.PASSED, Inspection.decided_by_id.is_(None),
        Inspection.decision_note.like(f"{autopilot.AUTO_NOTE}%")))
    return {
        "total_inspections": sum(by_status.values()),
        "auto_approved": auto_approved,   # passed by autopilot, not a person
        "by_status": by_status,
        "by_vendor": grouped(PurchaseOrder.vendor_code),
        "by_po": grouped(PurchaseOrder.po_number),
        "by_article": grouped(PurchaseOrder.article_number),
        "by_check": [{"check_no": n, "title": BY_NO[n].title, **by_check[n]} for n in sorted(by_check)],
        "top_failing_checks": [{"check_no": n, "title": BY_NO[n].title, "fails": k} for n, k in fails.most_common(10)],
    }


@router.get("/ai-agreement")
def ai_agreement(days: int | None = None, db: Session = Depends(get_db),
                 _: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """Pilot report (BRD section 10): system result vs QC's final decision per check, and which checks are ready
    for automatic decisions. Optional ?days=N limits it to recent inspections."""
    return pilot.agreement(db, days)


@router.get("/alerts")
def open_alerts(db: Session = Depends(get_db), _: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """What QC / approvers must act on now (BRD 4C escalation): open inspections with a failed critical check,
    and submitted inspections waiting for a decision (longest waiting first)."""
    return alerts.open_alerts(db)


@router.get("/vendor-performance")
def vendor_performance(days: int | None = None, db: Session = Depends(get_db),
                       _: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    """Vendor performance (BRD Phase 4): pass rate, first-time-right, critical failures, most-failed checks and a
    30-day trend per vendor, weakest first. Optional ?days=N limits it to recent inspections."""
    return vendor_performance_report.report(db, days)
