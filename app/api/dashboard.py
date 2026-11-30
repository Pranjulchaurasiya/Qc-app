"""Reports & dashboard: PO-wise, vendor-wise, article-wise, checklist-wise (BRD section 6)."""
from collections import Counter, defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import require
from app.checklist import BY_NO
from app.core.database import get_db
from app.services import alerts, autopilot, pilot
from app.services import vendor_performance as vendor_performance_report
from app.models import CheckStatus, Inspection, Role, User

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("/summary")
def summary(db: Session = Depends(get_db), _: User = Depends(require(Role.QC, Role.APPROVER, Role.ADMIN))):
    inspections = db.scalars(select(Inspection)).all()
    by_status = Counter(i.status for i in inspections)
    by_vendor: dict[str, Counter] = defaultdict(Counter)
    by_po: dict[str, Counter] = defaultdict(Counter)
    by_article: dict[str, Counter] = defaultdict(Counter)
    by_check: dict[int, Counter] = defaultdict(Counter)
    fails_by_check: Counter = Counter()
    for i in inspections:
        by_vendor[i.po.vendor_code][i.status] += 1
        by_po[i.po.po_number][i.status] += 1
        by_article[i.po.article_number][i.status] += 1
        for c in i.checks:
            by_check[c.check_no][c.status] += 1
            if c.status == CheckStatus.FAIL:
                fails_by_check[c.check_no] += 1
    return {
        "total_inspections": len(inspections),
        "auto_approved": sum(autopilot.is_auto_approved(i) for i in inspections),   # passed by autopilot, not a person
        "by_status": by_status,
        "by_vendor": by_vendor,
        "by_po": by_po,
        "by_article": by_article,
        "by_check": [{"check_no": n, "title": BY_NO[n].title, **by_check[n]} for n in sorted(by_check)],
        "top_failing_checks": [{"check_no": n, "title": BY_NO[n].title, "fails": k}
                               for n, k in fails_by_check.most_common(10)],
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
