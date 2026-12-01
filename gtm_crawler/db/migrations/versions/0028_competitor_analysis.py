"""crawl_job kind 'analysis', table competitor_pack, crawl_url.lastmod (analysis.py)

* crawl_job.kind may be 'analysis': a job that reads the company's approved
  competitors (their sites crawled and profiled) into one pack each.
* competitor_pack: what one analysis job found per competitor.
* crawl_url.lastmod: the sitemap's <lastmod> for a URL (how often a site publishes).

Downgrade drops the table and the column and restores the old kind check as NOT
VALID: analysis jobs already written stay; new ones are refused.

Revision ID: 0028
Revises: 0027
Create Date: 2026-11-14 17:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.create_check_constraint(
        op.f("ck_crawl_job_kind"), "crawl_job",
        "kind IN ('crawl', 'refresh', 'discovery', 'analysis')",
    )  # fmt: skip
    op.add_column("crawl_url", sa.Column("lastmod", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "competitor_pack",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("job_id", sa.BigInteger(),
                  sa.ForeignKey("crawl_job.id", name=op.f("fk_competitor_pack_job_id_crawl_job")),
                  nullable=False),
        sa.Column("organization_id", sa.BigInteger(),
                  sa.ForeignKey("organization.id",
                                name=op.f("fk_competitor_pack_organization_id_organization")),
                  nullable=False),
        sa.Column("rival_organization_id", sa.BigInteger(),
                  sa.ForeignKey("organization.id",
                                name=op.f("fk_competitor_pack_rival_organization_id_organization")),
                  nullable=True),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("class", sa.Text(), nullable=False),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("pack", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("class IN ('direct', 'indirect', 'substitute', 'emerging')",
                           name=op.f("ck_competitor_pack_class")),
        sa.CheckConstraint("tier IN ('full', 'light')", name=op.f("ck_competitor_pack_tier")),
        sa.UniqueConstraint("job_id", "domain", name=op.f("uq_competitor_pack_job_id_domain")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_competitor_pack")),
    )  # fmt: skip
    op.create_index(op.f("ix_competitor_pack_organization_id"), "competitor_pack",
                    ["organization_id"])  # fmt: skip


def downgrade() -> None:
    op.drop_table("competitor_pack")
    op.drop_column("crawl_url", "lastmod")
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.execute(
        "ALTER TABLE crawl_job ADD CONSTRAINT ck_crawl_job_kind CHECK (kind IN ('crawl', "
        "'refresh', 'discovery')) NOT VALID"
    )
