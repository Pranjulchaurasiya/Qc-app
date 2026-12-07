"""Database tables. Mirrors BRD section 6 (modules) and section 8 (report fields)."""
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Role(StrEnum):
    VENDOR = "vendor"
    QC = "qc"
    APPROVER = "approver"
    ADMIN = "admin"


class CheckStatus(StrEnum):
    PENDING = "pending"
    PASS = "pass"
    FAIL = "fail"
    MANUAL_REVIEW = "manual_review"


class InspectionStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"          # waiting for QC / approver
    PASSED = "passed"
    FAILED = "failed"
    REINSPECTION = "reinspection_required"


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16))
    vendor_code: Mapped[str | None] = mapped_column(String(32), nullable=True)  # set for vendor users
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class NominatedVendor(Base):
    """Approved suppliers for carton / pocketing / zip / poly bag (checks 17-20)."""
    __tablename__ = "nominated_vendors"
    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(String(32), index=True)  # carton | pocketing | zip | polybag
    supplier_code: Mapped[str] = mapped_column(String(64))
    supplier_name: Mapped[str] = mapped_column(String(128))


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_number: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    asn_number: Mapped[str | None] = mapped_column(String(64), nullable=True)
    vendor_code: Mapped[str] = mapped_column(String(32), index=True)
    article_number: Mapped[str] = mapped_column(String(64))
    style_number: Mapped[str] = mapped_column(String(64))
    color_name: Mapped[str] = mapped_column(String(64))
    mc: Mapped[str] = mapped_column(String(64))   # MC = merchandise category: PRODUCT on the barcode label
    barcode_number: Mapped[str] = mapped_column(String(64))
    taffeta_number: Mapped[str] = mapped_column(String(64))
    sizes: Mapped[list] = mapped_column(JSON, default=list)           # ["S","M","L"]
    weight_target_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_tolerance_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    gsm_target: Mapped[float | None] = mapped_column(Float, nullable=True)
    gsm_tolerance: Mapped[float | None] = mapped_column(Float, nullable=True)
    # {"M": {"chest_cm": [52, 1.0], "length_cm": [70, 1.5]}}  -> [target, +/- tolerance]
    size_chart: Mapped[dict] = mapped_column(JSON, default=dict)
    packing_norms: Mapped[dict] = mapped_column(JSON, default=dict)  # {"pcs_per_inner": 5, ...}
    # Per-size identifiers when each size has its own (real PO 5100192172: S 1122111417001 / 84693766 ...
    # XXL 1122111417005 / 84693770): {"S": {"article_number": "...", "barcode_number": "...",
    # "taffeta_number": "..."}}. A size or field not listed uses the PO-level value (po_data.codes_for).
    size_codes: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    order_qty: Mapped[int] = mapped_column(Integer, default=0)

    references: Mapped[list["ReferenceAsset"]] = relationship(back_populates="po", cascade="all, delete-orphan")
    suppliers: Mapped[list["PoSupplier"]] = relationship(cascade="all, delete-orphan")
    shipments: Mapped[list["AsnShipment"]] = relationship(cascade="all, delete-orphan")


class PoSupplier(Base):
    """Supplier code + batch recorded for a PO per category (checks 17-20). Senior's decision: these come
    from the database, not from vendor typing. Local table until the SRM / Supabase table is confirmed."""
    __tablename__ = "po_suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    category: Mapped[str] = mapped_column(String(32))          # carton | pocketing | zip | polybag
    supplier_code: Mapped[str] = mapped_column(String(64))
    batch_no: Mapped[str] = mapped_column(String(64), default="")


class AsnShipment(Base):
    """Shipped quantity per ASN (check 14 compares the packing list with it). Local table until SRM data is linked."""
    __tablename__ = "asn_shipments"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    asn_number: Mapped[str] = mapped_column(String(64))
    shipped_qty: Mapped[int] = mapped_column(Integer)


class ReferenceAsset(Base):
    """Approved PPS / sealer images, label artwork etc. stored against the PO."""
    __tablename__ = "reference_assets"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))   # pps | sealer | main_label | size_label | print | packing ...
    color_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size: Mapped[str | None] = mapped_column(String(16), nullable=True)
    file_path: Mapped[str] = mapped_column(String(512))
    note: Mapped[str] = mapped_column(Text, default="")
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # Features of a sample photo read once by the AI (services/sample_features.py):
    # {"status": "pending" | "done" | "no_ai", "items": {"NECK": "round", "POCKETS": "none", ...}, "read_at": ...}
    features: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")

    po: Mapped[PurchaseOrder] = relationship(back_populates="references")


class Inspection(Base):
    __tablename__ = "inspections"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    vendor_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    color_name: Mapped[str] = mapped_column(String(64))
    size: Mapped[str] = mapped_column(String(16))
    inspection_type: Mapped[str] = mapped_column(String(32), default="bulk_final")
    status: Mapped[str] = mapped_column(String(32), default=InspectionStatus.IN_PROGRESS)
    parent_inspection_id: Mapped[int | None] = mapped_column(ForeignKey("inspections.id"), nullable=True)
    video_room: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    decision_note: Mapped[str] = mapped_column(Text, default="")
    exception_recorded: Mapped[bool] = mapped_column(Boolean, default=False)
    # Random code for a slip in every photo - only asked for when SESSION_CODE_REQUIRED=true
    # (services/integrity.py). "" = inspection started before session codes existed.
    session_code: Mapped[str] = mapped_column(String(8), default="", server_default="")
    # Latest location from the vendor's phone (services/geofence.py): {lat, lng, accuracy, at} or {reason, at}
    vendor_geo: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")

    po: Mapped[PurchaseOrder] = relationship()
    checks: Mapped[list["CheckResult"]] = relationship(
        back_populates="inspection", cascade="all, delete-orphan", order_by="CheckResult.check_no"
    )


class VendorSite(Base):
    """The factory point of a vendor for the geofence (services/geofence.py). Confirmed by QC from an inspection,
    or set by an admin."""
    __tablename__ = "vendor_sites"
    vendor_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    radius_m: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(32), default="", server_default="")   # qc_confirmed | admin
    set_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    from_inspection_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CheckResult(Base):
    __tablename__ = "check_results"
    id: Mapped[int] = mapped_column(primary_key=True)
    inspection_id: Mapped[int] = mapped_column(ForeignKey("inspections.id"), index=True)
    check_no: Mapped[int] = mapped_column(Integer)
    # Garment number within the inspection. One garment per call for now (senior, 2026-11-27); the QC team may
    # add several random garments later, then each garment gets its own 20 checks with sample_no 1, 2, 3 ...
    sample_no: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    status: Mapped[str] = mapped_column(String(16), default=CheckStatus.PENDING)
    ai_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # what the system decided before review
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    expected_value: Mapped[str] = mapped_column(Text, default="")
    observed_value: Mapped[str] = mapped_column(Text, default="")
    reason: Mapped[str] = mapped_column(Text, default="")
    reviewer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    reviewer_comment: Mapped[str] = mapped_column(Text, default="")
    corrective_action: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    inspection: Mapped[Inspection] = relationship(back_populates="checks")
    # Captures that count. A QC reset moves the earlier captures out of this list (discarded_at set) but keeps
    # them, with who / when / why, in `all_evidence` for the audit trail.
    evidence: Mapped[list["Evidence"]] = relationship(
        primaryjoin="and_(CheckResult.id == Evidence.check_result_id, Evidence.discarded_at.is_(None))",
        cascade="all, delete-orphan", order_by="Evidence.id", overlaps="check,all_evidence")
    all_evidence: Mapped[list["Evidence"]] = relationship(viewonly=True, order_by="Evidence.id")
    documents: Mapped[list["CheckDocument"]] = relationship(cascade="all, delete-orphan", order_by="CheckDocument.id")


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[int] = mapped_column(primary_key=True)
    check_result_id: Mapped[int] = mapped_column(ForeignKey("check_results.id"), index=True)
    file_path: Mapped[str] = mapped_column(String(512))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    extracted: Mapped[dict] = mapped_column(JSON, default=dict)  # barcode values, OCR text, delta-E, AI raw result
    # Signature of the picture (services/integrity.py): finds a photo already used in another inspection
    phash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Set when QC resets the check: the capture no longer counts, but it is kept (never deleted) for the audit trail
    discarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    discarded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    discard_reason: Mapped[str] = mapped_column(Text, default="", server_default="")

    check: Mapped[CheckResult] = relationship(overlaps="evidence,all_evidence")


class CheckDocument(Base):
    """Supporting document for a check (BRD 4D: carton grade / dimensions / board strength test report, or any
    certificate). Kept apart from Evidence: it is not a camera capture and is never judged by the system."""
    __tablename__ = "check_documents"
    id: Mapped[int] = mapped_column(primary_key=True)
    check_result_id: Mapped[int] = mapped_column(ForeignKey("check_results.id"), index=True)
    file_path: Mapped[str] = mapped_column(String(512))
    filename: Mapped[str] = mapped_column(String(128))
    content_type: Mapped[str] = mapped_column(String(64))
    note: Mapped[str] = mapped_column(Text, default="")
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentJobStatus(StrEnum):
    REQUESTED = "requested"   # waiting for a runner to pick it up
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AgentJob(Base):
    """One live QC agent run for an inspection. Kept in the database (not in an API process's memory), so:
    - only one agent runs per inspection, even if vendor and QC press start at the same time
      (`active_slot` = inspection id while the job is active, NULL afterwards, unique);
    - a runner that restarts or dies does not lose the agent: its jobs are picked up again."""
    __tablename__ = "agent_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    inspection_id: Mapped[int] = mapped_column(ForeignKey("inspections.id"), index=True)
    active_slot: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=AgentJobStatus.REQUESTED)
    requested_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    worker: Mapped[str] = mapped_column(String(128), default="")        # host:pid of the runner that owns it
    pid: Mapped[int | None] = mapped_column(Integer, nullable=True)     # agent process id
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")


class JobStatus(StrEnum):
    PENDING = "pending"     # waiting to run (new, or retry after an error)
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"       # gave up after JOB_MAX_ATTEMPTS


class BackgroundJob(Base):
    """Short background work after a capture or review: the AI root-cause call (kind "rca") and the Teams / Slack
    critical alert (kind "alert"). Saved in the same transaction as the capture / review, so a restart or crash
    never loses it: any API process picks up jobs that are due or whose runner went silent."""
    __tablename__ = "background_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default=JobStatus.PENDING, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    worker: Mapped[str] = mapped_column(String(128), default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    error: Mapped[str] = mapped_column(Text, default="")
