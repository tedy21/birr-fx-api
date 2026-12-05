"""Create currencies and sources

Revision ID: 0001
Revises:
Create Date: 2026-12-05 18:36:07.093761

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The data is written out here, not imported from the app, so this migration
# still does the same thing after the app's code changes.
# Minor units follow ISO 4217. XDR has none officially, so the design uses 2.
CURRENCIES = [
    ("AED", "UAE Dirham", 2),
    ("AUD", "Australian Dollar", 2),
    ("CAD", "Canadian Dollar", 2),
    ("CHF", "Swiss Franc", 2),
    ("CNY", "Chinese Yuan", 2),
    ("DJF", "Djibouti Franc", 0),
    ("DKK", "Danish Krone", 2),
    ("ETB", "Ethiopian Birr", 2),
    ("EUR", "Euro", 2),
    ("GBP", "Pound Sterling", 2),
    ("INR", "Indian Rupee", 2),
    ("JPY", "Japanese Yen", 0),
    ("KES", "Kenyan Shilling", 2),
    ("KWD", "Kuwaiti Dinar", 3),
    ("NOK", "Norwegian Krone", 2),
    ("SAR", "Saudi Riyal", 2),
    ("SEK", "Swedish Krona", 2),
    ("USD", "US Dollar", 2),
    ("XDR", "Special Drawing Rights", 2),
    ("ZAR", "South African Rand", 2),
]

NBE_SOURCE = {
    "id": "nbe",
    "name": "National Bank of Ethiopia",
    "url": "https://nbe.gov.et/exchange/indicatives-rates/",
    "attribution": (
        "Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). "
        'NBE\'s website shows "Copyright © 2025 NBE". '
        "Birr FX API is independent and is not endorsed by NBE."
    ),
}


def upgrade() -> None:
    currencies = op.create_table(
        "currencies",
        sa.Column("code", sa.String(length=3), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("minor_units", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint(
            "code ~ '^[A-Z]{3}$'", name=op.f("ck_currencies_code_format")
        ),
        sa.CheckConstraint(
            "minor_units BETWEEN 0 AND 4",
            name=op.f("ck_currencies_minor_units_range"),
        ),
        sa.PrimaryKeyConstraint("code", name=op.f("pk_currencies")),
    )
    sources = op.create_table(
        "sources",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("attribution", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "id ~ '^[a-z][a-z0-9_]*$'", name=op.f("ck_sources_id_format")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sources")),
    )

    op.bulk_insert(
        currencies,
        [
            {"code": code, "name": name, "minor_units": minor_units}
            for code, name, minor_units in CURRENCIES
        ],
    )
    op.bulk_insert(sources, [NBE_SOURCE])


def downgrade() -> None:
    op.drop_table("sources")
    op.drop_table("currencies")
