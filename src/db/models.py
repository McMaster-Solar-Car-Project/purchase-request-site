"""Database metadata. Importing models does not load application settings."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

PNG_HEADER = b"\x89PNG\r\n\x1a\n"
PDF_HEADER = b"%PDF-"


def normalize_postgres_url(url: str) -> str:
    if url.startswith(("postgres://", "postgresql://", "postgresql+psycopg2://")):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    return url


class Base(DeclarativeBase):
    """Base class for all database models."""

    pass


class Member(Base):
    """Member model for storing member profiles."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Finance contact and e-transfer fields never identify an account.
    contact_email: Mapped[str] = mapped_column("email", String(255), nullable=False)
    etransfer_email: Mapped[str] = mapped_column(
        "personal_email", String(255), nullable=False
    )
    address: Mapped[str] = mapped_column(Text, nullable=False)
    team: Mapped[str] = mapped_column(String(100), nullable=False)
    # Only an explicit local admin assignment grants officer access.
    role: Mapped[str] = mapped_column(Text, server_default="member")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    login_email: Mapped[str | None] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    session_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    signature_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=True)
    void_cheque: Mapped[bytes] = mapped_column(LargeBinary, nullable=True)

    @property
    def has_valid_signature(self) -> bool:
        return bool(self.signature_data) and self.signature_data.startswith(PNG_HEADER)

    @property
    def has_valid_void_cheque(self) -> bool:
        return bool(self.void_cheque) and self.void_cheque.startswith(PDF_HEADER)

    def __repr__(self) -> str:
        return f"<Member(id={self.id}, name='{self.name}', contact_email='{self.contact_email}')>"


class MemberSession(Base):
    """Server-side authenticated session backed by a hashed cookie token."""

    __tablename__ = "user_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_id: Mapped[int] = mapped_column(
        "user_id",
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    skipped_invites: Mapped[list[list[str]] | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class AuthToken(Base):
    """Single-use hashed invite and password-reset tokens."""

    __tablename__ = "auth_tokens"
    __table_args__ = (
        CheckConstraint("purpose IN ('invite', 'reset')", name="auth_token_purpose"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_id: Mapped[int] = mapped_column(
        "user_id",
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        unique=True,
    )
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LegacySubmission(Base):
    """Preserve duplicate checks for claims submitted before the draft editor."""

    __tablename__ = "draft_submissions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('processing', 'succeeded', 'rejected', 'needs_review')",
            name="draft_submission_status",
        ),
    )

    member_id: Mapped[int] = mapped_column(
        "user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    draft_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class Claim(Base):
    """An accepted claim doubles as its delivery queue entry."""

    __tablename__ = "reimbursements"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_owner_submission"),
        CheckConstraint(
            "status IN ('received','delivering','delivered','needs_review')",
            name="delivery_status",
        ),
        Index("pending_reimbursements", "status", "available_at"),
    )

    reference: Mapped[str] = mapped_column(String(36), primary_key=True)
    member_id: Mapped[int] = mapped_column("user_id", ForeignKey("users.id"))
    idempotency_key: Mapped[str] = mapped_column(String(36))
    request_hash: Mapped[str] = mapped_column(String(64))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    profile: Mapped[dict[str, str]] = mapped_column(JSON)
    total_cad: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    drive_parent: Mapped[str]
    sheet_id: Mapped[str]
    sheet_tab: Mapped[str]

    status: Mapped[str] = mapped_column(default="received")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None]
    last_error: Mapped[str | None]


class ReceiptRecord(Base):
    __tablename__ = "invoices"

    reference: Mapped[str] = mapped_column(
        ForeignKey("reimbursements.reference"), primary_key=True
    )
    number: Mapped[int] = mapped_column(primary_key=True)
    report_number: Mapped[int] = mapped_column("form_number")
    vendor_name: Mapped[str]
    purchase_date: Mapped[date]
    is_usd: Mapped[bool]
    discount_amount: Mapped[Decimal] = mapped_column(Numeric(16, 8))
    hst_gst_amount: Mapped[Decimal] = mapped_column(Numeric(16, 8))
    shipping_amount: Mapped[Decimal] = mapped_column(Numeric(16, 8))
    us_additional_fees: Mapped[Decimal] = mapped_column(Numeric(16, 8))
    paid_cad: Mapped[Decimal] = mapped_column(Numeric(16, 8))
    total_cad: Mapped[Decimal] = mapped_column(Numeric(20, 8))


class LineItemRecord(Base):
    __tablename__ = "invoice_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["reference", "number"], ["invoices.reference", "invoices.number"]
        ),
    )

    reference: Mapped[str] = mapped_column(String(36), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    usage: Mapped[str]
    quantity: Mapped[Decimal] = mapped_column(Numeric())
    unit_price: Mapped[Decimal] = mapped_column(Numeric(16, 8))


class Document(Base):
    __tablename__ = "documents"

    reference: Mapped[str] = mapped_column(
        ForeignKey("reimbursements.reference"), primary_key=True
    )
    filename: Mapped[str] = mapped_column(primary_key=True)
    kind: Mapped[str]
    number: Mapped[int | None]
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int]


class DeliveryStep(Base):
    """An intent with no external ID must be reconciled before proceeding."""

    __tablename__ = "delivery_steps"

    reference: Mapped[str] = mapped_column(
        ForeignKey("reimbursements.reference"), primary_key=True
    )
    name: Mapped[str] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    external_id: Mapped[str | None]
    # Only one claim can be authorized to create a shared month folder.
    month_key: Mapped[str | None] = mapped_column(unique=True)


class DeliveryAudit(Base):
    __tablename__ = "delivery_audit"

    id: Mapped[int] = mapped_column(primary_key=True)
    reference: Mapped[str] = mapped_column(ForeignKey("reimbursements.reference"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str]
    action: Mapped[str]
    detail: Mapped[str]


class DraftRows(TypeDecorator[list[dict]]):
    """Keep the original draft JSON readable by both this release and a rollback."""

    impl = JSON
    cache_ok = True

    def __init__(self, stored: str, current: str):
        self.stored = stored
        self.current = current
        super().__init__()

    def process_bind_param(self, value, dialect):
        return [
            {self.stored if k == self.current else k: v for k, v in row.items()}
            for row in value
        ]

    def process_result_value(self, value, dialect):
        return [
            {self.current if k == self.stored else k: v for k, v in row.items()}
            for row in value
        ]


class ClaimDraft(Base):
    """The bounded editor document is one revision, including file pointers."""

    __tablename__ = "claim_drafts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('active','submitted','discarded')", name="claim_draft_state"
        ),
        Index(
            "one_active_draft_per_member",
            "user_id",
            unique=True,
            postgresql_where=text("state = 'active'"),
            sqlite_where=text("state = 'active'"),
        ),
    )

    member_id: Mapped[int] = mapped_column(
        "user_id", ForeignKey("users.id"), primary_key=True
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column()
    state: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    receipts: Mapped[list[dict]] = mapped_column(
        "invoices", DraftRows("items", "line_items")
    )
    attachments: Mapped[list[dict]] = mapped_column(
        DraftRows("invoice_id", "receipt_id")
    )
    review_hash: Mapped[str | None] = mapped_column(String(64))
    last_write: Mapped[dict[str, str] | None] = mapped_column(JSON(none_as_null=True))
    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}
