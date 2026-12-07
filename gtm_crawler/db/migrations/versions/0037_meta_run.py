"""Running a company's Meta ads (meta_run.py, meta_apply.py)

* meta_ads_settings: per connected ad account, the Page / Pixel / Instant Form the ads
  use, where they show, and the executor's guardrails (budget cap, step, kill switch).
* meta_write: every change asked of Meta, append only (audit).
* creative_asset: images the company gave for its ads (raw store digest, Meta hashes).
* meta_ad_state: each ad's delivery / review state and its ad set's learning stage.
* meta_lead: Instant Form leads, answers encrypted.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-02 19:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOW = sa.func.now()
_JSON = postgresql.JSONB()


def _org(table: str) -> sa.Column:
    return sa.Column("organization_id", sa.BigInteger(),
                     sa.ForeignKey("organization.id",
                                   name=op.f(f"fk_{table}_organization_id_organization")),
                     nullable=False)  # fmt: skip


def _conn(table: str, **kw: bool) -> sa.Column:
    return sa.Column("connection_id", sa.BigInteger(),
                     sa.ForeignKey("social_connection.id", ondelete="CASCADE",
                                   name=op.f(f"fk_{table}_connection_id_social_connection")),
                     nullable=False, **kw)  # fmt: skip


def _created() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW,
                     nullable=False)  # fmt: skip


def upgrade() -> None:
    t = "meta_ads_settings"
    op.create_table(
        t, _conn(t), _org(t),
        sa.Column("page_id", sa.Text()), sa.Column("pixel_id", sa.Text()),
        sa.Column("custom_event_type", sa.Text()),
        sa.Column("lead_mode", sa.Text(), server_default="traffic", nullable=False),
        sa.Column("lead_form", _JSON, server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("countries", postgresql.ARRAY(sa.Text()),
                  server_default=sa.text("'{}'::text[]"), nullable=False),
        sa.Column("custom_locations", _JSON, server_default=sa.text("'[]'::jsonb"),
                  nullable=False),
        sa.Column("age_min", sa.Integer(), server_default=sa.text("18"), nullable=False),
        sa.Column("age_max", sa.Integer(), server_default=sa.text("65"), nullable=False),
        sa.Column("special_ad_categories", postgresql.ARRAY(sa.Text()),
                  server_default=sa.text("'{}'::text[]"), nullable=False),
        sa.Column("daily_cap", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("budget_step_pct", sa.Integer(), server_default=sa.text("20"),
                  nullable=False),
        sa.Column("min_spend_to_pause", sa.BigInteger(), server_default=sa.text("0"),
                  nullable=False),
        sa.Column("target_cpa", sa.BigInteger()),
        sa.Column("max_writes_per_day", sa.Integer(), server_default=sa.text("20"),
                  nullable=False),
        sa.Column("auto_apply", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("kill", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW,
                  nullable=False),
        sa.CheckConstraint("lead_mode IN ('traffic', 'pixel', 'instant_form')",
                           name=op.f("ck_meta_ads_settings_lead_mode")),
        sa.PrimaryKeyConstraint("connection_id", name=op.f("pk_meta_ads_settings")),
    )  # fmt: skip
    op.create_index(op.f("ix_meta_ads_settings_organization_id"), t, ["organization_id"])

    t = "meta_write"
    op.create_table(
        t, sa.Column("id", sa.BigInteger(), nullable=False), _org(t),
        sa.Column("connection_id", sa.BigInteger(), nullable=False),
        sa.Column("recommendation_id", sa.BigInteger()),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("object_path", sa.Text(), nullable=False),
        sa.Column("before", _JSON), sa.Column("request", _JSON, nullable=False),
        sa.Column("response", _JSON), sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("error", sa.Text()), _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_meta_write")),
    )  # fmt: skip
    op.create_index(op.f("ix_meta_write_organization_id"), t, ["organization_id"])
    op.create_index(op.f("ix_meta_write_connection_id"), t, ["connection_id"])

    t = "creative_asset"
    op.create_table(
        t, sa.Column("id", sa.BigInteger(), nullable=False), _org(t),
        sa.Column("digest", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("bytes", sa.Integer(), nullable=False),
        sa.Column("image_hashes", _JSON, server_default=sa.text("'{}'::jsonb"), nullable=False),
        _created(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_creative_asset")),
    )  # fmt: skip
    op.create_index(op.f("ix_creative_asset_organization_id"), t, ["organization_id"])

    t = "meta_ad_state"
    op.create_table(
        t, _conn(t), sa.Column("ad_id", sa.Text(), nullable=False),
        sa.Column("adset_id", sa.Text()), sa.Column("campaign_id", sa.Text()),
        sa.Column("effective_status", sa.Text()), sa.Column("review_feedback", _JSON),
        sa.Column("learning", sa.Text()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW,
                  nullable=False),
        sa.PrimaryKeyConstraint("connection_id", "ad_id", name=op.f("pk_meta_ad_state")),
    )  # fmt: skip

    t = "meta_lead"
    op.create_table(
        t, sa.Column("id", sa.BigInteger(), nullable=False), _org(t), _conn(t),
        sa.Column("form_id", sa.Text(), nullable=False),
        sa.Column("lead_id", sa.Text(), nullable=False),
        sa.Column("ad_id", sa.Text()), sa.Column("adset_id", sa.Text()),
        sa.Column("campaign_id", sa.Text()),
        sa.Column("created_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fields_enc", sa.LargeBinary(), nullable=False), _created(),
        sa.UniqueConstraint("lead_id", name=op.f("uq_meta_lead_lead_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_meta_lead")),
    )  # fmt: skip
    op.create_index(op.f("ix_meta_lead_organization_id"), t, ["organization_id"])
    op.create_index(op.f("ix_meta_lead_connection_id"), t, ["connection_id"])


def downgrade() -> None:
    for t in ("meta_lead", "meta_ad_state", "creative_asset", "meta_write",
              "meta_ads_settings"):  # fmt: skip
        op.drop_table(t)
