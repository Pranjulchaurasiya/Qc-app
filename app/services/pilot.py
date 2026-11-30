"""Pilot report: how often the system's own result agrees with QC's final decision, per check (BRD section 10).

During the pilot QC reviews every check. For each QC-reviewed check we compare:
- the system's Pass / Fail for the latest capture (`outcome.suggestion`, stored even when QC had to confirm it)
- QC's final Pass / Fail on the check

A check is "ready" for automatic decisions when it has at least PILOT_MIN_SAMPLES comparisons, agreement of at
least PILOT_MIN_AGREEMENT, and not a single case where the system said Pass but QC said Fail (a missed defect).
Ready checks can then be listed in AI_AUTO_DECIDE_CHECKS; autopilot only helps once enough checks decide alone.
"""
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.checklist import BY_NO, CHECKLIST
from app.core.config import settings
from app.models import CheckResult, CheckStatus, Inspection
from app.services.verification import auto_decide_allowed

DECIDED = (CheckStatus.PASS, CheckStatus.FAIL)


def _latest_outcome(chk: CheckResult) -> dict | None:
    """The stored result of the capture QC reviewed (the latest one); None for captures made before this report existed."""
    if not chk.evidence:
        return None
    latest = max(chk.evidence, key=lambda e: (e.captured_at, e.id or 0))
    outcome = (latest.extracted or {}).get("outcome") or {}
    return outcome if "suggestion" in outcome else None


def agreement(db: Session, days: int | None = None) -> dict:
    q = (select(CheckResult).where(CheckResult.reviewer_id.is_not(None), CheckResult.status.in_(DECIDED))
         .options(selectinload(CheckResult.evidence)))
    if days:
        q = q.join(Inspection).where(Inspection.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    stats: dict[int, dict] = defaultdict(lambda: {"compared": 0, "agreed": 0, "system_pass_qc_fail": 0,
                                                  "system_fail_qc_pass": 0, "system_unsure": 0, "ai_judged": 0})
    for chk in db.scalars(q).all():
        outcome = _latest_outcome(chk)
        if outcome is None:
            continue
        s = stats[chk.check_no]
        suggestion = outcome.get("suggestion")
        if suggestion not in DECIDED:
            s["system_unsure"] += 1          # system gave no Pass / Fail (unreadable, missing reference ...)
            continue
        s["compared"] += 1
        s["ai_judged"] += bool(outcome.get("ai_decided"))
        if suggestion == chk.status:
            s["agreed"] += 1
        elif suggestion == CheckStatus.PASS:
            s["system_pass_qc_fail"] += 1    # the dangerous one: a defect the system would have passed
        else:
            s["system_fail_qc_pass"] += 1

    rows, total_compared, total_agreed = [], 0, 0
    for d in CHECKLIST:
        s = stats.get(d.no, stats.default_factory())
        pct = s["agreed"] / s["compared"] if s["compared"] else None
        ready = (s["compared"] >= settings.pilot_min_samples and pct is not None
                 and pct >= settings.pilot_min_agreement and s["system_pass_qc_fail"] == 0)
        rows.append({"check_no": d.no, "title": d.title, "critical": d.critical, "method": d.method, **s,
                     "agreement": round(pct, 3) if pct is not None else None,
                     "ready_for_auto_decide": ready, "auto_decide_on": auto_decide_allowed(d.no)})
        total_compared += s["compared"]
        total_agreed += s["agreed"]
    return {
        "rules": {"min_samples": settings.pilot_min_samples, "min_agreement": settings.pilot_min_agreement,
                  "no_missed_defects": True},
        "overall": {"compared": total_compared, "agreed": total_agreed,
                    "agreement": round(total_agreed / total_compared, 3) if total_compared else None},
        "ready_checks": [r["check_no"] for r in rows if r["ready_for_auto_decide"]],
        "checks": rows,
    }
