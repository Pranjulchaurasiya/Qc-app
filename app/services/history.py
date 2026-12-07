"""QC's history of one inspection, built from what is saved (user request 2026-12-07).

The page's own Activity box only listed what that browser saw and was empty after a reload; the vendor's showed
the AI's full reasons. This history comes from the database, so it is the same for every QC user, survives a
reload, and doubles as the audit trail: each capture (including ones QC later reset), the AI result, the
anti-fraud flags (reused photo, other garment, location), QC's reviews and resets, and the inspection's
milestones. Newest first.
"""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.checklist import BY_NO
from app.models import Evidence, Inspection, User, VendorSite

_STATUS = {"pass": "Pass", "fail": "Fail", "manual_review": "Review", "pending": "Pending"}
_SOURCE = {"live_agent": "live call", "upload": "upload"}


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _short(text: str, n: int = 160) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _result(outcome: dict) -> tuple[str, str]:
    """('AI: Fail - QC to confirm', level) for one capture's outcome."""
    status, sugg = outcome.get("status"), outcome.get("suggestion")
    if status == "manual_review" and sugg in ("pass", "fail"):
        return f"AI: {_STATUS[sugg]} – QC to confirm", sugg
    if status == "manual_review" and str(outcome.get("reason", "")).startswith(("Reshow", "Unable to read")):
        return "Shown again (not clear)", "warn"
    return _STATUS.get(status, status or "?"), status or ""


def build(db: Session, insp: Inspection) -> list[dict]:
    names = {u.id: (u.full_name or u.username) for u in db.scalars(select(User))}
    events: list[dict] = []

    def add(at, kind, text, check_no=None, level="", detail=""):
        if at is not None:
            events.append({"at": _iso(at), "kind": kind, "check_no": check_no,
                           "check": BY_NO[check_no].title if check_no in BY_NO else "", "text": text,
                           "detail": _short(detail), "level": level})

    add(insp.created_at, "start", "Inspection started")
    for chk in insp.checks:
        for ev in chk.all_evidence:
            x = ev.extracted or {}
            o = x.get("outcome") or {}
            source = str(x.get("source") or "")
            src = _SOURCE.get(source, "photo of check " + source.rsplit(" ", 1)[-1] if "photo of check" in source else source)
            text, level = _result(o)
            flags = []
            if x.get("reused"):
                flags.append(f"possibly a reused photo (inspection #{x['reused'].get('inspection_id')})")
            integ = x.get("integrity") or {}
            if integ.get("same_garment") == "no":
                flags.append("may be a different garment")
            geo = x.get("geo") or {}
            if geo.get("state") in ("away", "not_shared", "stale"):
                flags.append(geo.get("message", "").rstrip("."))
            if flags:
                level = "alert"
            add(ev.captured_at, "capture", f"Photo ({src}) → {text}" + (f" · ⚠ {'; '.join(flags)}" if flags else ""),
                chk.check_no, level, o.get("reason", ""))
            review = x.get("replaced_review")
            if review:   # QC's earlier review, moved here when a new photo came in
                add(ev.captured_at, "review", f"QC's earlier decision ({_STATUS.get(review.get('status'), '')}"
                    f" by {names.get(review.get('reviewer_id'), 'QC')}) was replaced by this new photo",
                    chk.check_no, "", review.get("comment") or "")
            reset = x.get("reset")
            if reset:
                add(datetime.fromisoformat(reset["at"]) if reset.get("at") else None, "reset",
                    f"QC ({reset.get('by') or 'QC'}) asked for the photo again", chk.check_no, "warn",
                    reset.get("reason") or "")
        if chk.reviewer_id is not None:
            add(chk.updated_at, "review", f"QC ({names.get(chk.reviewer_id, 'QC')}) marked it {_STATUS.get(chk.status, chk.status)}",
                chk.check_no, chk.status, chk.reviewer_comment or chk.corrective_action or "")
    site = db.get(VendorSite, insp.po.vendor_code)
    if site is not None and site.from_inspection_id == insp.id:
        add(site.set_at, "location", f"Factory location saved by {names.get(site.set_by_id, 'QC')}", None, "")
    add(insp.submitted_at, "submit", "Vendor submitted the inspection")
    if insp.decided_at is not None:
        who = names.get(insp.decided_by_id, "system (autopilot)")
        add(insp.decided_at, "decision", f"Final decision: {insp.status.replace('_', ' ')} by {who}", None,
            "pass" if insp.status == "passed" else "fail" if insp.status == "failed" else "", insp.decision_note)
    events.sort(key=lambda e: e["at"], reverse=True)
    return events
