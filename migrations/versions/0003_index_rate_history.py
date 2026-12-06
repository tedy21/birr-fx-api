"""Index rate_observations for history pages

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06 18:30:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # The table is small, so a normal CREATE INDEX is fine. A large, busy table
    # would need CREATE INDEX CONCURRENTLY, which does not block writes.
    op.create_index(
        "ix_rate_observations_pair_date",
        "rate_observations",
        ["base_currency", "quote_currency", "effective_date", "id"],
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_rate_observations_pair_date", table_name="rate_observations")
