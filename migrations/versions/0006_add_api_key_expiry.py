"""Add an optional expiry date to API keys

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing keys get NULL, which means they never expire.
    op.add_column(
        "api_keys", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_api_keys_expires_after_creation"),
        "api_keys",
        "expires_at > created_at",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_api_keys_expires_after_creation"), "api_keys", type_="check"
    )
    op.drop_column("api_keys", "expires_at")
