"""Jev review of matches: worker task ``ai_review`` and match event ``ai_reviewed`` (each answer of
the model, applied or not). Decisions made by the bot are ordinary validations/rejections with
``decided_by = 'bot:<model>'``.

Backward compatible: both check constraints only gain a value.

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TASKS = "'catalog_sync', 'price_refresh', 'matching', 'api_price_refresh'"
EVENTS = "'computed', 'recomputed', 'validated', 'rejected', 'deprecated', 'reset'"


def upgrade() -> None:
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({TASKS}, 'ai_review')")
    op.drop_constraint("ck_product_match_events_event", "product_match_events", type_="check")
    op.create_check_constraint(
        "ck_product_match_events_event", "product_match_events", f"event IN ({EVENTS}, 'ai_reviewed')"
    )


def downgrade() -> None:
    op.execute("DELETE FROM product_match_events WHERE event = 'ai_reviewed'")
    op.execute("DELETE FROM worker_jobs WHERE task = 'ai_review'")
    op.drop_constraint("ck_product_match_events_event", "product_match_events", type_="check")
    op.create_check_constraint("ck_product_match_events_event", "product_match_events", f"event IN ({EVENTS})")
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({TASKS})")
