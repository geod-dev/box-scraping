"""Prices from a competitor's own pricing API (Antalis customer prices): ``api_price_observations``,
kept apart from the scraped web prices, and the worker task ``api_price_refresh``.

Backward compatible with the previous release during a deploy (new table; the task check
constraint only gains a value).

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint(
        "ck_worker_jobs_task",
        "worker_jobs",
        "task IN ('catalog_sync', 'price_refresh', 'matching', 'api_price_refresh')",
    )
    op.create_table(
        "api_price_observations",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("job_id", sa.BigInteger(), nullable=True),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, comment="the API, e.g. 'antalis_stock_price'"),
        sa.Column("requested_unit", sa.Text(), nullable=True, comment="order unit sent (empty = the sales unit)"),
        sa.Column("requested_quantity", sa.Numeric(), nullable=True),
        sa.Column("unit_price", sa.Numeric(), nullable=True, comment="price of price_quantity price_unit, excl. VAT"),
        sa.Column("price_quantity", sa.Numeric(), nullable=True, comment="e.g. 1000 for a price per 1000 sheets"),
        sa.Column("price_unit", sa.Text(), nullable=True, comment="Antalis unit code (ST, ZSH, ROL, KAR...)"),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("line_amount", sa.Numeric(), nullable=True, comment="total excl. VAT of the requested quantity"),
        sa.Column("line_vat", sa.Numeric(), nullable=True),
        sa.Column("line_total", sa.Numeric(), nullable=True, comment="total incl. VAT of the requested quantity"),
        sa.Column("discount_percent", sa.Numeric(), nullable=True, comment="discount applied to the list price"),
        sa.Column("available", sa.Text(), nullable=True, comment="Y, N or P (partial)"),
        sa.Column("price_valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True, comment="null = priced; else the API error code"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="availability lines, additional pricing...",
        ),
        sa.CheckConstraint("unit_price IS NULL OR unit_price >= 0", name="ck_api_obs_price_non_negative"),
        sa.CheckConstraint("currency IS NULL OR currency ~ '^[A-Z]{3}$'", name="ck_api_obs_currency"),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_id"], ["worker_jobs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        comment="Append-only history of prices returned by a competitor pricing API (Antalis customer prices)",
    )
    op.create_index("ix_api_obs_product_observed", "api_price_observations", ["product_id", "observed_at"])
    op.create_index("ix_api_obs_job", "api_price_observations", ["job_id"])


def downgrade() -> None:
    op.drop_table("api_price_observations")
    op.execute("DELETE FROM worker_jobs WHERE task = 'api_price_refresh'")
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint(
        "ck_worker_jobs_task", "worker_jobs", "task IN ('catalog_sync', 'price_refresh', 'matching')"
    )
