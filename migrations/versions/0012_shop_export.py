"""Export of scraped products to the shop (Shopware): worker task ``shop_export``.

Backward compatible: the check constraint only gains a value.

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TASKS = "'catalog_sync', 'price_refresh', 'matching', 'api_price_refresh', 'ai_review'"


def upgrade() -> None:
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({TASKS}, 'shop_export')")


def downgrade() -> None:
    op.execute("DELETE FROM worker_jobs WHERE task = 'shop_export'")
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({TASKS})")
