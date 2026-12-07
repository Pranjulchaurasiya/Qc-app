"""Geofence: was the vendor's phone at the factory while the photos were taken? (user request 2026-12-07)

- The vendor's page shares the phone's location (one "Allow" in the browser) and keeps sending it while the
  inspection is open: POST /api/inspections/{id}/location -> `inspection.vendor_geo` (the latest fix).
- Every capture stores that latest fix with its distance to the vendor's factory (`evidence.extracted["geo"]`),
  live call or upload alike.
- The factory point is kept in our app (`VendorSite`, one per vendor code): QC confirms it from an inspection
  ("Confirm as factory location"), or an admin sets it. SRM has no usable factory list (1 of ~10,000 vendors).

States: at_factory (ok) / away (alert) / not_shared or stale (warn) / no_site (not set yet: QC confirms it).
Like the other integrity checks it is a flag for QC, never a Fail, and autopilot waits while one is open.
Phone GPS can be off by tens of metres indoors, so the fix's own accuracy is added to the allowed radius.
"""
import math
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Inspection, VendorSite


def distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in metres (haversine)."""
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _when(text: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    return at if at is None or at.tzinfo else at.replace(tzinfo=timezone.utc)


def _km(m: float) -> str:
    return f"{m / 1000:.1f} km" if m >= 1000 else f"{round(m)} m"


def site_for(db: Session, vendor_code: str) -> VendorSite | None:
    return db.get(VendorSite, vendor_code)


def evaluate(fix: dict | None, site: VendorSite | None, now: datetime | None = None) -> dict:
    """The location state of one fix against the factory point."""
    now = now or datetime.now(timezone.utc)
    fix = fix or {}
    out = {"state": "", "level": "ok", "message": "", "lat": fix.get("lat"), "lng": fix.get("lng"),
           "accuracy_m": fix.get("accuracy"), "at": fix.get("at"), "distance_m": None,
           "site": ({"lat": site.lat, "lng": site.lng, "radius_m": site.radius_m} if site else None)}
    at = _when(fix.get("at"))
    if fix.get("lat") is None or fix.get("lng") is None:
        why = fix.get("reason")
        return {**out, "state": "not_shared", "level": "warn",
                "message": f"Location not shared ({why})." if why else "Location not shared by the vendor's phone yet."}
    if at is None or (now - at).total_seconds() > settings.geofence_stale_seconds:
        return {**out, "state": "stale", "level": "warn",
                "message": "Location not updated recently - the vendor's phone stopped sharing it."}
    if site is None:
        return {**out, "state": "no_site", "level": "ok",
                "message": "No factory location saved for this vendor yet - QC can confirm this one."}
    d = distance_m(fix["lat"], fix["lng"], site.lat, site.lng)
    allowed = site.radius_m + min(float(fix.get("accuracy") or 0), 200.0)   # GPS error, capped
    out["distance_m"] = round(d)
    if d <= allowed:
        return {**out, "state": "at_factory", "message": f"At the factory (within {_km(d)})."}
    return {**out, "state": "away", "level": "alert", "message": f"Taken {_km(d)} from the factory."}


def latest_fix(db: Session, insp: Inspection) -> dict:
    """The newest fix from the database - the live agent holds its Inspection for the whole call."""
    return db.scalar(select(Inspection.vendor_geo).where(Inspection.id == insp.id)) or {}


def snapshot(db: Session, insp: Inspection) -> dict | None:
    """What a new capture stores: the latest fix and its state. None when the geofence is off."""
    if not settings.geofence_enabled:
        return None
    return evaluate(latest_fix(db, insp), site_for(db, insp.po.vendor_code))


def for_inspection(db: Session, insp: Inspection) -> dict | None:
    """The current state for the inspection page (QC sees it above the checks)."""
    if not settings.geofence_enabled:
        return None
    return evaluate(insp.vendor_geo, site_for(db, insp.po.vendor_code))


def set_site(db: Session, vendor_code: str, lat: float, lng: float, radius_m: float | None, user_id: int,
             source: str, inspection_id: int | None = None) -> VendorSite:
    site = db.get(VendorSite, vendor_code) or VendorSite(vendor_code=vendor_code)
    site.lat, site.lng = lat, lng
    site.radius_m = radius_m or site.radius_m or settings.geofence_radius_m
    site.source, site.set_by_id, site.from_inspection_id = source, user_id, inspection_id
    site.set_at = datetime.now(timezone.utc)
    db.add(site)
    return site
