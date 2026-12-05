"""Create rate_observations and import_runs

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05 18:39:29.116345

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "import_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "status", sa.String(length=30), server_default="running", nullable=False
        ),
        sa.Column("inserted_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("conflict_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_code", sa.String(length=50), nullable=True),
        sa.CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name=op.f("ck_import_runs_error_code_when_failed"),
        ),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name=op.f("ck_import_runs_finished_when_done"),
        ),
        sa.CheckConstraint(
            "status IN ('running', 'success', 'success_with_conflicts', 'failed')",
            name=op.f("ck_import_runs_status_values"),
        ),
        sa.CheckConstraint(
            "conflict_count >= 0",
            name=op.f("ck_import_runs_conflict_count_not_negative"),
        ),
        sa.CheckConstraint(
            "finished_at >= started_at",
            name=op.f("ck_import_runs_finished_after_start"),
        ),
        sa.CheckConstraint(
            "inserted_count >= 0",
            name=op.f("ck_import_runs_inserted_count_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["sources.id"], name=op.f("fk_import_runs_source_id_sources")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_runs")),
    )
    op.create_table(
        "rate_observations",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("source_id", sa.String(length=32), nullable=False),
        sa.Column("base_currency", sa.String(length=3), nullable=False),
        sa.Column("quote_currency", sa.String(length=3), nullable=False),
        sa.Column("rate_type", sa.String(length=20), nullable=False),
        sa.Column("side", sa.String(length=10), nullable=False),
        sa.Column("rate", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(rate_type = 'REFERENCE' AND side = 'MID')"
            " OR (rate_type IN ('CASH', 'TRANSACTIONAL')"
            " AND side IN ('BUYING', 'SELLING'))",
            name=op.f("ck_rate_observations_rate_type_matches_side"),
        ),
        sa.CheckConstraint(
            "base_currency <> 'ETB'", name=op.f("ck_rate_observations_base_not_etb")
        ),
        sa.CheckConstraint(
            "quote_currency = 'ETB'", name=op.f("ck_rate_observations_quote_is_etb")
        ),
        sa.CheckConstraint("rate > 0", name=op.f("ck_rate_observations_rate_positive")),
        sa.ForeignKeyConstraint(
            ["base_currency"],
            ["currencies.code"],
            name=op.f("fk_rate_observations_base_currency_currencies"),
        ),
        sa.ForeignKeyConstraint(
            ["quote_currency"],
            ["currencies.code"],
            name=op.f("fk_rate_observations_quote_currency_currencies"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_rate_observations_source_id_sources"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_rate_observations")),
        sa.UniqueConstraint(
            "source_id",
            "base_currency",
            "quote_currency",
            "rate_type",
            "side",
            "effective_date",
            name="uq_rate_observations_one_per_day",
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("rate_observations")
    op.drop_table("import_runs")
