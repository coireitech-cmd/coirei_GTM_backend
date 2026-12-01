"""crawl_job kind 'strategy' (strategy.py, the GTM strategy engine)

* crawl_job.kind may be 'strategy': a job that turns the company's profile, competitor
  analysis and voice of customer into a cited GTM strategy, kept in crawl_job.result.

Downgrade restores the old kind check as NOT VALID: strategy jobs already written
stay; new ones are refused.

Revision ID: 0033
Revises: 0032
Create Date: 2026-11-28 03:40:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.create_check_constraint(
        op.f("ck_crawl_job_kind"), "crawl_job",
        "kind IN ('crawl', 'refresh', 'discovery', 'analysis', 'voc', 'strategy')",
    )  # fmt: skip


def downgrade() -> None:
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.execute(
        "ALTER TABLE crawl_job ADD CONSTRAINT ck_crawl_job_kind CHECK (kind IN ('crawl', "
        "'refresh', 'discovery', 'analysis', 'voc')) NOT VALID"
    )
