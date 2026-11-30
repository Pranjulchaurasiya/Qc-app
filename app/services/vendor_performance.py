"""Vendor performance report (BRD section 9, Phase 4 "vendor performance reports").

Per vendor: inspections, decisions, pass rate, first-time-right rate (passed without needing a reinspection),
inspections with a critical failure, average failed checks, most-failed checks, and a 30-day trend.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.checklist import BY_NO
from app.models import CheckStatus, Inspection, InspectionStatus
from app.services.autopilot import is_auto_approved

DECIDED = (InspectionStatus.PASSED, InspectionStatus.FAILED, InspectionStatus.REINSPECTION)
TREND_POINTS = 0.05   # pass-rate change that counts as improving / declining


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _rate(passed: int, decided: int) -> float | None:
    return round(passed / decided, 3) if decided else None


def report(db: Session, days: int | None = None) -> list[dict]:
    now = datetime.now(timezone.utc)
    q = select(Inspection).options(selectinload(Inspection.checks), selectinload(Inspection.po))
    if days:
        q = q.where(Inspection.created_at >= now - timedelta(days=days))
    by_vendor: dict[str, list[Inspection]] = defaultdict(list)
    for insp in db.scalars(q).all():
        by_vendor[insp.po.vendor_code].append(insp)

    rows = []
    for vendor, inspections in by_vendor.items():
        decided = [i for i in inspections if i.status in DECIDED]
        passed = [i for i in decided if i.status == InspectionStatus.PASSED]
        first = [i for i in decided if i.parent_inspection_id is None]
        fails = Counter(c.check_no for i in decided for c in i.checks if c.status == CheckStatus.FAIL)
        critical = sum(any(c.status == CheckStatus.FAIL and BY_NO[c.check_no].critical for c in i.checks)
                       for i in inspections)

        def window(start: datetime, end: datetime) -> float | None:
            d = [i for i in decided if i.decided_at and start <= _aware(i.decided_at) < end]
            return _rate(sum(i.status == InspectionStatus.PASSED for i in d), len(d))
        recent, previous = window(now - timedelta(days=30), now), window(now - timedelta(days=60), now - timedelta(days=30))
        trend = None
        if recent is not None and previous is not None:
            trend = ("improving" if recent - previous >= TREND_POINTS else
                     "declining" if previous - recent >= TREND_POINTS else "stable")

        rows.append({
            "vendor_code": vendor,
            "inspections": len(inspections),
            "open": len(inspections) - len(decided),
            "decided": len(decided),
            "passed": len(passed),
            "failed": sum(i.status == InspectionStatus.FAILED for i in decided),
            "reinspection_required": sum(i.status == InspectionStatus.REINSPECTION for i in decided),
            "auto_approved": sum(is_auto_approved(i) for i in decided),
            "pass_rate": _rate(len(passed), len(decided)),
            "first_time_right": _rate(sum(i.status == InspectionStatus.PASSED for i in first), len(first)),
            "inspections_with_critical_failure": critical,
            "avg_failed_checks": round(sum(fails.values()) / len(decided), 2) if decided else None,
            "top_failing_checks": [{"check_no": n, "title": BY_NO[n].title, "fails": k} for n, k in fails.most_common(3)],
            "pass_rate_last_30_days": recent,
            "pass_rate_previous_30_days": previous,
            "trend": trend,
        })
    # weakest vendors first, so QC sees who needs attention
    rows.sort(key=lambda r: (r["pass_rate"] is None, r["pass_rate"] if r["pass_rate"] is not None else 0, r["vendor_code"]))
    return rows
