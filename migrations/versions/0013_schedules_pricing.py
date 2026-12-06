"""Recurring jobs (``job_schedules``, Planning page), console settings (``app_settings``: the
pricing rule) and the selling prices pushed to the shop (``shop_prices``, worker task
``shop_price_update``).

Backward compatible: new tables, a nullable column, and the task check constraint gains a value.

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_TASKS = "'catalog_sync', 'price_refresh', 'matching', 'api_price_refresh', 'ai_review', 'shop_export'"
TASKS = f"{OLD_TASKS}, 'shop_price_update'"


def upgrade() -> None:
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({TASKS})")

    op.create_table(
        "job_schedules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("competitor_id", sa.Integer(), sa.ForeignKey("competitors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task", sa.Text(), nullable=False),
        sa.Column("options", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("every", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("at_time", sa.Text(), nullable=True, comment="HH:MM local time (days, weeks, months)"),
        sa.Column(
            "weekdays",
            JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
            comment="0 = Monday ... 6 = Sunday (weeks)",
        ),
        sa.Column("day_of_month", sa.Integer(), nullable=True, comment="1-31, the last day when shorter (months)"),
        sa.Column("timezone", sa.Text(), server_default=sa.text("'Europe/Paris'"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False, comment="first possible occurrence"),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True, comment="last enqueue attempt"),
        sa.Column(
            "last_job_id",
            sa.BigInteger(),
            sa.ForeignKey("worker_jobs.id", ondelete="SET NULL", name="fk_job_schedules_last_job"),
            nullable=True,
        ),
        sa.Column("last_outcome", sa.Text(), nullable=True, comment="enqueued, waiting, skipped or refused"),
        sa.Column("last_message", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(f"task IN ({TASKS})", name="ck_job_schedules_task"),
        sa.CheckConstraint("unit IN ('hours', 'days', 'weeks', 'months')", name="ck_job_schedules_unit"),
        sa.CheckConstraint("every >= 1", name="ck_job_schedules_every"),
        comment="Recurring worker jobs set up in the console (Planning page)",
    )
    op.create_index("ix_job_schedules_due", "job_schedules", ["next_run_at"], postgresql_where=sa.text("enabled"))
    op.add_column(
        "worker_jobs",
        sa.Column(
            "schedule_id",
            sa.Integer(),
            sa.ForeignKey("job_schedules.id", ondelete="SET NULL", name="fk_worker_jobs_schedule"),
            nullable=True,
            comment="The recurring schedule that enqueued this job",
        ),
    )

    op.create_table(
        "app_settings",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("value", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=True),
        comment="Settings edited in the console (e.g. the pricing rule), one JSON value per key",
    )

    op.create_table(
        "shop_prices",
        sa.Column("product_id", sa.BigInteger(), sa.ForeignKey("products.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("net_price", sa.Numeric(), nullable=False, comment="price excl. VAT of one sales unit"),
        sa.Column("gross_price", sa.Numeric(), nullable=False),
        sa.Column(
            "rule",
            sa.Text(),
            nullable=False,
            comment="rule that decided: competitor, formula, min_margin, max_margin, list_cap, fallback",
        ),
        sa.Column("details", JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("pushed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("job_id", sa.BigInteger(), sa.ForeignKey("worker_jobs.id", ondelete="SET NULL"), nullable=True),
        comment="Selling prices pushed to the shop (Shopware) by the shop_price_update task",
    )


def downgrade() -> None:
    op.drop_table("shop_prices")
    op.drop_table("app_settings")
    op.drop_column("worker_jobs", "schedule_id")
    op.drop_index("ix_job_schedules_due", table_name="job_schedules")
    op.drop_table("job_schedules")
    op.execute("DELETE FROM worker_jobs WHERE task = 'shop_price_update'")
    op.drop_constraint("ck_worker_jobs_task", "worker_jobs", type_="check")
    op.create_check_constraint("ck_worker_jobs_task", "worker_jobs", f"task IN ({OLD_TASKS})")
