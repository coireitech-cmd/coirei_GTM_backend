"""crawl_job kind 'reasoning' and the reasoning engine's tables

* crawl_job.kind may be 'reasoning': the marketing reasoning job, chained after
  'strategy' (reasoning.py).
* inference_call: one row per model call (inference.py): company, job, workflow,
  model and digest, prompt hash, status, latency, tokens and when it held the gate;
  a reasoning workflow's validated output (its cache).
* conversion_definition: how one campaign import's conversions were counted and
  attributed.
* campaign_metric: one day of one of the company's own campaigns, ad groups or ads,
  from an operator's export; private to the company.
* recommendation: a workflow's ranked recommendation, proposed until a person decides.
* experiment, experiment_variant (one control, one treatment), variant_mapping (the
  campaign, ad group or ad ids of each; an id in one variant only) and outcome.

Downgrade drops the tables (the call log and imported campaign rows are lost) and
restores the old kind check as NOT VALID: reasoning jobs already written stay; new
ones are refused.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-01 13:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.create_check_constraint(
        op.f("ck_crawl_job_kind"), "crawl_job",
        "kind IN ('crawl', 'refresh', 'discovery', 'analysis', 'voc', 'strategy', "
        "'reasoning')",
    )  # fmt: skip
    op.create_table(
        "inference_call",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("organization_id", sa.BigInteger(), nullable=True),
        sa.Column("job_id", sa.BigInteger(), nullable=True),
        sa.Column("workflow", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("model_digest", sa.Text(), server_default="", nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("input_sha256", sa.Text(), nullable=False),
        sa.Column("context_refs", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("output", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("dropped", sa.Integer(), server_default="0", nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("completion_tokens", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("status IN ('answered', 'valid', 'invalid', 'busy', 'timeout', "
                           "'too_long', 'error')", name=op.f("ck_inference_call_status")),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"],
                                name=op.f("fk_inference_call_organization_id_organization")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inference_call")),
    )  # fmt: skip
    op.create_index(op.f("ix_inference_call_organization_id"), "inference_call",
                    ["organization_id"])  # fmt: skip
    op.create_index(op.f("ix_inference_call_job_id"), "inference_call", ["job_id"])
    op.create_index(op.f("ix_inference_call_input_sha256"), "inference_call", ["input_sha256"])
    op.create_table(
        "conversion_definition",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("organization_id", sa.BigInteger(), nullable=False),
        sa.Column("import_id", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("event_name", sa.Text(), nullable=False),
        sa.Column("counting", sa.Text(), nullable=False),
        sa.Column("attribution_model", sa.Text(), nullable=False),
        sa.Column("attribution_label", sa.Text(), nullable=True),
        sa.Column("click_window_days", sa.Integer(), nullable=False),
        sa.Column("view_window_days", sa.Integer(), server_default="0", nullable=False),
        sa.Column("includes_view_through", sa.Boolean(), server_default=sa.text("false"),
                  nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("counting IN ('one_per_click', 'every')",
                           name=op.f("ck_conversion_definition_counting")),
        sa.CheckConstraint("attribution_model IN ('last_click', 'first_click', 'linear', "
                           "'data_driven', 'other')",
                           name=op.f("ck_conversion_definition_attribution_model")),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"],
                                name=op.f("fk_conversion_definition_organization_id_organization")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversion_definition")),
        sa.UniqueConstraint("organization_id", "import_id",
                            name=op.f("uq_conversion_definition_organization_id_import_id")),
    )  # fmt: skip
    op.create_table(
        "campaign_metric",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("organization_id", sa.BigInteger(), nullable=False),
        sa.Column("import_id", sa.Text(), nullable=False),
        sa.Column("conversion_definition_id", sa.BigInteger(), nullable=True),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("raw_sha256", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("campaign_id", sa.Text(), nullable=False),
        sa.Column("ad_group_id", sa.Text(), server_default="", nullable=False),
        sa.Column("ad_id", sa.Text(), server_default="", nullable=False),
        sa.Column("creative_id", sa.Text(), nullable=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("impressions", sa.BigInteger(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False),
        sa.Column("spend", sa.Numeric(18, 4), nullable=False),
        sa.Column("conversions", sa.Numeric(18, 4), nullable=True),
        sa.Column("revenue", sa.Numeric(18, 4), nullable=True),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organization.id"],
                                name=op.f("fk_campaign_metric_organization_id_organization")),
        sa.ForeignKeyConstraint(
            ["conversion_definition_id"], ["conversion_definition.id"],
            name=op.f("fk_campaign_metric_conversion_definition_id_conversion_definition")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_campaign_metric")),
        sa.UniqueConstraint("organization_id", "platform", "campaign_id", "ad_group_id",
                            "ad_id", "day", "import_id", name="uq_campaign_metric_key"),
    )  # fmt: skip
    op.create_index("ix_campaign_metric_organization_id_day", "campaign_metric",
                    ["organization_id", "day"])  # fmt: skip
    op.create_table('recommendation',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('organization_id', sa.BigInteger(), nullable=False),
    sa.Column('job_id', sa.BigInteger(), nullable=False),
    sa.Column('workflow', sa.Text(), nullable=False),
    sa.Column('rank', sa.Integer(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('facts', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('score', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.Text(), server_default='proposed', nullable=False),
    sa.Column('decided_by', sa.Text(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('proposed', 'accepted', 'rejected', 'done')", name=op.f('ck_recommendation_status')),
    sa.ForeignKeyConstraint(['organization_id'], ['organization.id'], name=op.f('fk_recommendation_organization_id_organization')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_recommendation'))
    )
    op.create_index(op.f('ix_recommendation_job_id'), 'recommendation', ['job_id'], unique=False)
    op.create_index(op.f('ix_recommendation_organization_id'), 'recommendation', ['organization_id'], unique=False)
    op.create_table('experiment',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('organization_id', sa.BigInteger(), nullable=False),
    sa.Column('recommendation_id', sa.BigInteger(), nullable=False),
    sa.Column('hypothesis', sa.Text(), nullable=False),
    sa.Column('primary_metric', sa.Text(), nullable=False),
    sa.Column('metric_kind', sa.Text(), nullable=False),
    sa.Column('conversion_definition_id', sa.BigInteger(), nullable=True),
    sa.Column('alpha', sa.Float(), nullable=False),
    sa.Column('power', sa.Float(), nullable=False),
    sa.Column('mde', sa.Float(), nullable=False),
    sa.Column('baseline', sa.Float(), nullable=True),
    sa.Column('min_sample_per_variant', sa.BigInteger(), nullable=True),
    sa.Column('measure_start', sa.Date(), nullable=False),
    sa.Column('measure_end', sa.Date(), nullable=False),
    sa.Column('attribution_lag_days', sa.Integer(), nullable=False),
    sa.Column('max_days', sa.Integer(), nullable=False),
    sa.Column('stop_rule', sa.Text(), nullable=False),
    sa.Column('design', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('verdict', sa.Text(), server_default='pending', nullable=False),
    sa.Column('diff', sa.Float(), nullable=True),
    sa.Column('ci_low', sa.Float(), nullable=True),
    sa.Column('ci_high', sa.Float(), nullable=True),
    sa.Column('p_value', sa.Float(), nullable=True),
    sa.Column('evaluation', postgresql.JSONB(none_as_null=True, astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('designed', 'underpowered', 'evaluated')", name=op.f('ck_experiment_status')),
    sa.CheckConstraint("verdict IN ('pending', 'win', 'loss', 'inconclusive', 'invalid_comparison')", name=op.f('ck_experiment_verdict')),
    sa.ForeignKeyConstraint(['conversion_definition_id'], ['conversion_definition.id'], name=op.f('fk_experiment_conversion_definition_id_conversion_definition')),
    sa.ForeignKeyConstraint(['organization_id'], ['organization.id'], name=op.f('fk_experiment_organization_id_organization')),
    sa.ForeignKeyConstraint(['recommendation_id'], ['recommendation.id'], name=op.f('fk_experiment_recommendation_id_recommendation')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_experiment'))
    )
    op.create_index(op.f('ix_experiment_organization_id'), 'experiment', ['organization_id'], unique=False)
    op.create_table('experiment_variant',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('experiment_id', sa.BigInteger(), nullable=False),
    sa.Column('role', sa.Text(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('allocation_share', sa.Float(), nullable=False),
    sa.CheckConstraint("role IN ('control', 'treatment')", name=op.f('ck_experiment_variant_role')),
    sa.ForeignKeyConstraint(['experiment_id'], ['experiment.id'], name=op.f('fk_experiment_variant_experiment_id_experiment')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_experiment_variant')),
    sa.UniqueConstraint('experiment_id', 'role', name=op.f('uq_experiment_variant_experiment_id_role'))
    )
    op.create_table('outcome',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('experiment_id', sa.BigInteger(), nullable=False),
    sa.Column('variant_id', sa.BigInteger(), nullable=False),
    sa.Column('metric', sa.Text(), nullable=False),
    sa.Column('numerator', sa.Float(), nullable=False),
    sa.Column('denominator', sa.Float(), nullable=False),
    sa.Column('value', sa.Float(), nullable=True),
    sa.Column('window_start', sa.Date(), nullable=False),
    sa.Column('window_end', sa.Date(), nullable=False),
    sa.Column('conversion_definition_id', sa.BigInteger(), nullable=True),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['conversion_definition_id'], ['conversion_definition.id'], name=op.f('fk_outcome_conversion_definition_id_conversion_definition')),
    sa.ForeignKeyConstraint(['experiment_id'], ['experiment.id'], name=op.f('fk_outcome_experiment_id_experiment')),
    sa.ForeignKeyConstraint(['variant_id'], ['experiment_variant.id'], name=op.f('fk_outcome_variant_id_experiment_variant')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_outcome'))
    )
    op.create_index(op.f('ix_outcome_experiment_id'), 'outcome', ['experiment_id'], unique=False)
    op.create_table('variant_mapping',
    sa.Column('id', sa.BigInteger(), nullable=False),
    sa.Column('variant_id', sa.BigInteger(), nullable=False),
    sa.Column('experiment_id', sa.BigInteger(), nullable=False),
    sa.Column('platform', sa.Text(), nullable=False),
    sa.Column('campaign_id', sa.Text(), nullable=False),
    sa.Column('ad_group_id', sa.Text(), server_default='', nullable=False),
    sa.Column('ad_id', sa.Text(), server_default='', nullable=False),
    sa.Column('creative_id', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['experiment_id'], ['experiment.id'], name=op.f('fk_variant_mapping_experiment_id_experiment')),
    sa.ForeignKeyConstraint(['variant_id'], ['experiment_variant.id'], name=op.f('fk_variant_mapping_variant_id_experiment_variant')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_variant_mapping')),
    sa.UniqueConstraint('experiment_id', 'platform', 'campaign_id', 'ad_group_id', 'ad_id', name='uq_variant_mapping_key')
    )
    op.create_index(op.f('ix_variant_mapping_variant_id'), 'variant_mapping', ['variant_id'], unique=False)


def downgrade() -> None:
    for table in ("outcome", "variant_mapping", "experiment_variant", "experiment",
                  "recommendation"):
        op.drop_table(table)
    op.drop_table("campaign_metric")
    op.drop_table("conversion_definition")
    op.drop_table("inference_call")
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.execute(
        "ALTER TABLE crawl_job ADD CONSTRAINT ck_crawl_job_kind CHECK (kind IN ('crawl', "
        "'refresh', 'discovery', 'analysis', 'voc', 'strategy')) NOT VALID"
    )
