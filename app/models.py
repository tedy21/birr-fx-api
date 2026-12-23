import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Give every constraint a predictable name, so later migrations can find it.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Currency(Base):
    __tablename__ = "currencies"
    __table_args__ = (
        CheckConstraint("code ~ '^[A-Z]{3}$'", name="code_format"),
        CheckConstraint("minor_units BETWEEN 0 AND 4", name="minor_units_range"),
    )

    code: Mapped[str] = mapped_column(String(3), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # Decimal places used for amounts, such as 2 for USD and 0 for JPY.
    minor_units: Mapped[int] = mapped_column(SmallInteger)


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = (CheckConstraint("id ~ '^[a-z][a-z0-9_]*$'", name="id_format"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(String(500))
    attribution: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RateObservation(Base):
    """One rate from one source for one day. Saved rates never change."""

    __tablename__ = "rate_observations"
    __table_args__ = (
        # The database refuses a second rate for the same thing on the same day.
        UniqueConstraint(
            "source_id",
            "base_currency",
            "quote_currency",
            "rate_type",
            "side",
            "effective_date",
            name="uq_rate_observations_one_per_day",
        ),
        # For /rates/historical: find one pair's rates already in date order.
        # PostgreSQL can read it backwards for newest first.
        Index(
            "ix_rate_observations_pair_date",
            "base_currency",
            "quote_currency",
            "effective_date",
            "id",
        ),
        CheckConstraint("rate > 0", name="rate_positive"),
        CheckConstraint("base_currency <> 'ETB'", name="base_not_etb"),
        CheckConstraint("quote_currency = 'ETB'", name="quote_is_etb"),
        CheckConstraint(
            "(rate_type = 'REFERENCE' AND side = 'MID')"
            " OR (rate_type IN ('CASH', 'TRANSACTIONAL')"
            " AND side IN ('BUYING', 'SELLING'))",
            name="rate_type_matches_side",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"))
    base_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    quote_currency: Mapped[str] = mapped_column(ForeignKey("currencies.code"))
    rate_type: Mapped[str] = mapped_column(String(20))
    side: Mapped[str] = mapped_column(String(10))
    # Birr for one unit of the base currency. Never a float.
    rate: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    effective_date: Mapped[date] = mapped_column(Date)
    # When the importer first fetched this rate. Set by the importer.
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ImportRun(Base):
    """One attempt to import rates, whether it worked or not."""

    __tablename__ = "import_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'success', 'success_with_conflicts', 'failed')",
            name="status_values",
        ),
        # A run has a finish time once it is no longer running.
        CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name="finished_when_done"
        ),
        CheckConstraint("finished_at >= started_at", name="finished_after_start"),
        # Only a failed run has an error code.
        CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="error_code_when_failed",
        ),
        CheckConstraint("inserted_count >= 0", name="inserted_count_not_negative"),
        CheckConstraint("conflict_count >= 0", name="conflict_count_not_negative"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(30), server_default="running")
    inserted_count: Mapped[int] = mapped_column(Integer, server_default="0")
    conflict_count: Mapped[int] = mapped_column(Integer, server_default="0")
    # A short, safe code such as "feed_timeout". Never an error message.
    error_code: Mapped[str | None] = mapped_column(String(50))


class User(Base):
    """An API account that can log in and manage API keys."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint(
            "email = btrim(email) AND length(email) > 0", name="email_not_blank"
        ),
        CheckConstraint("length(password_hash) > 0", name="password_hash_not_empty"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    # Stored in lowercase so duplicate checks are always case-insensitive.
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RefreshToken(Base):
    """A hashed refresh token belonging to one rotation family."""

    __tablename__ = "refresh_tokens"
    __table_args__ = (
        Index("ix_refresh_tokens_user_id", "user_id"),
        Index("ix_refresh_tokens_family_id", "family_id"),
        CheckConstraint("length(token_hash) > 0", name="token_hash_not_empty"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    # Tokens issued from one login share a family_id, so reuse revokes them all.
    family_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiKey(Base):
    """A user's revocable API credential; only its digest is stored."""

    __tablename__ = "api_keys"
    __table_args__ = (
        Index("ix_api_keys_user_id", "user_id"),
        CheckConstraint("length(name) BETWEEN 1 AND 100", name="name_length"),
        CheckConstraint("length(key_hash) = 64", name="key_hash_length"),
        # A key without an expiry date passes this check.
        CheckConstraint("expires_at > created_at", name="expires_after_creation"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    key_prefix: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # NULL means the key never expires.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
