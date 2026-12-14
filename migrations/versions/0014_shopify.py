"""The shop moves from Shopware to Shopify: ``shop_listings`` (where each reference product is
sold, written by ``shop_export``) and the worker task ``shop_stock_update``.

The prices recorded in ``shop_prices`` were sent to the Shopware shop: they are deleted, the next
``shop_price_update`` sends every price to Shopify.

Backward compatible: a new table, the task check constraints gain a value.

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TASKS = (
    "'catalog_sync', 'price_refresh', 'matching', 'api_price_refresh', 'ai_review', 'shop_export', 'shop_price_update'"
)
TASKS = f"{OLD_TASKS}, 'shop_stock_update'"
CONSTRAINTS = (("ck_worker_jobs_task", "worker_jobs"), ("ck_job_schedules_task", "job_schedules"))


def _task_constraints(tasks: str) -> None:
    for name, table in CONSTRAINTS:
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"task IN ({tasks})")


def upgrade() -> None:
    _task_constraints(TASKS)
    op.execute("DELETE FROM shop_prices")
    op.create_table_comment("shop_prices", "Selling prices pushed to the shop by the shop_price_update task")
    op.create_table(
        "shop_listings",
        sa.Column("product_id", sa.BigInteger(), sa.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("shop_product_id", sa.Text(), nullable=False, comment="Shopify product GID"),
        sa.Column(
            "shop_variant_id", sa.Text(), nullable=False, comment="Shopify variant GID (one variant per product)"
        ),
        sa.Column("shop_inventory_item_id", sa.Text(), nullable=False, comment="Shopify inventory item GID"),
        sa.Column(
            "image_urls",
            JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
            comment="source URLs of the images last sent",
        ),
        sa.Column(
            "documents",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
            comment="source URL -> {file_id, url} of the hosted documents",
        ),
        sa.Column("exported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("job_id", sa.BigInteger(), sa.ForeignKey("worker_jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "stock_tracked",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
            comment="the shop tracks its inventory (set by shop_stock_update)",
        ),
        sa.Column("stock_quantity", sa.Integer(), nullable=True, comment="available quantity last sent"),
        sa.Column("stock_pushed_at", sa.DateTime(timezone=True), nullable=True),
        comment="Reference products listed in the shop (Shopify ids), with what was last sent",
    )


def downgrade() -> None:
    op.drop_table("shop_listings")
    op.create_table_comment("shop_prices", "Selling prices pushed to the shop (Shopware) by the shop_price_update task")
    op.execute("DELETE FROM worker_jobs WHERE task = 'shop_stock_update'")
    op.execute("DELETE FROM job_schedules WHERE task = 'shop_stock_update'")
    _task_constraints(OLD_TASKS)
