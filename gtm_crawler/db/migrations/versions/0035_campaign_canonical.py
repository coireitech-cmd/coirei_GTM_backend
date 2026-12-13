"""One canonical campaign row per grain; optional metrics; creatives; learning status

* campaign_metric: ``superseded_by`` / ``superseded_at`` (a row a later import replaced
  stays, for provenance, and is no longer read) and a partial unique index allowing one
  unsuperseded row per company, platform, campaign, ad group, ad and day. Rows two
  imports already both hold for one grain (summed before this revision) are resolved
  first: the newest import's row stays canonical, the older ones are marked superseded
  by it.
* campaign_metric: optional exported metrics reach, frequency, link_clicks,
  landing_page_views, video_views (as exported; never derived).
* ad_creative: the text and metadata of the company's own creatives.
* experiment: learning_status (provisional, validated, deprecated), confounders and who
  decided the learning status.

Downgrade drops the new columns and table. Superseded rows then become visible again
next to their replacements (the old, summed behaviour).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-01 17:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OPTIONAL = (("reach", sa.BigInteger()), ("frequency", sa.Float()),
             ("link_clicks", sa.BigInteger()), ("landing_page_views", sa.BigInteger()),
             ("video_views", sa.BigInteger()))  # fmt: skip


def upgrade() -> None:
    op.add_column("campaign_metric", sa.Column("superseded_by", sa.Text(), nullable=True))
    op.add_column("campaign_metric",
                  sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True))
    for name, kind in _OPTIONAL:
        op.add_column("campaign_metric", sa.Column(name, kind, nullable=True))
    op.execute("""
        UPDATE campaign_metric m SET superseded_by = newest.import_id, superseded_at = now()
        FROM (SELECT DISTINCT ON (organization_id, platform, campaign_id, ad_group_id, ad_id,
                                  day)
                     id, import_id, organization_id, platform, campaign_id, ad_group_id,
                     ad_id, day
              FROM campaign_metric
              ORDER BY organization_id, platform, campaign_id, ad_group_id, ad_id, day,
                       created_at DESC, id DESC) newest
        WHERE (m.organization_id, m.platform, m.campaign_id, m.ad_group_id, m.ad_id, m.day)
              = (newest.organization_id, newest.platform, newest.campaign_id,
                 newest.ad_group_id, newest.ad_id, newest.day)
          AND m.id <> newest.id
    """)
    op.create_index("uq_campaign_metric_canonical", "campaign_metric",
                    ["organization_id", "platform", "campaign_id", "ad_group_id", "ad_id",
                     "day"], unique=True,
                    postgresql_where=sa.text("superseded_by IS NULL"))  # fmt: skip
    op.create_table(
        "ad_creative",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("organization_id", sa.BigInteger(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("creative_id", sa.Text(), nullable=False),
        sa.Column("ad_id", sa.Text(), server_default="", nullable=False),
        sa.Column("headline", sa.Text(), nullable=True),
        sa.Column("primary_text", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("cta", sa.Text(), nullable=True),
        sa.Column("destination_url", sa.Text(), nullable=True),
        sa.Column("format", sa.Text(), nullable=True),
        sa.Column("asset_ref", sa.Text(), nullable=True),
        sa.Column("import_id", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"],
                                name=op.f("fk_ad_creative_organization_id_organization")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ad_creative")),
        sa.UniqueConstraint("organization_id", "platform", "creative_id",
                            name=op.f("uq_ad_creative_organization_id_platform_creative_id")),
    )  # fmt: skip
    op.add_column("experiment", sa.Column("learning_status", sa.Text(), nullable=True))
    op.add_column("experiment", sa.Column(
        "confounders", postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
        nullable=True))  # fmt: skip
    op.add_column("experiment", sa.Column("learning_decided_by", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_experiment_learning_status"), "experiment",
        "learning_status IN ('provisional', 'validated', 'deprecated')")  # fmt: skip


def downgrade() -> None:
    op.drop_constraint(op.f("ck_experiment_learning_status"), "experiment", type_="check")
    for name in ("learning_decided_by", "confounders", "learning_status"):
        op.drop_column("experiment", name)
    op.drop_table("ad_creative")
    op.drop_index("uq_campaign_metric_canonical", table_name="campaign_metric")
    for name, _ in reversed(_OPTIONAL):
        op.drop_column("campaign_metric", name)
    op.drop_column("campaign_metric", "superseded_at")
    op.drop_column("campaign_metric", "superseded_by")
