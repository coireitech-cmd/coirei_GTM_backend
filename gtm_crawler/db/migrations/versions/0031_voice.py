"""crawl_job kind 'voc' and table voice_item (voice.py, Voice of Customer)

* crawl_job.kind may be 'voc': a job that collects and reads what customers say
  about the company and each approved competitor.
* voice_item: one review or forum post, per company domain (shared by every company
  that has it as a competitor), stored once per text; who wrote it is never stored.

Downgrade drops the table (collected and imported reviews are lost) and restores the
old kind check as NOT VALID: voc jobs already written stay; new ones are refused.

Revision ID: 0031
Revises: 0030
Create Date: 2026-11-27 19:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.create_check_constraint(
        op.f("ck_crawl_job_kind"), "crawl_job",
        "kind IN ('crawl', 'refresh', 'discovery', 'analysis', 'voc')",
    )  # fmt: skip
    op.create_table(
        "voice_item",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("party_domain", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rating", sa.Float(), nullable=True),
        sa.Column("scale", sa.Float(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("snippet", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("text_hash", sa.Text(), nullable=False),
        sa.Column("import_id", sa.Text(), nullable=True),
        sa.Column("operator", sa.Text(), nullable=True),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("origin IN ('search', 'fetch', 'feed', 'import')",
                           name=op.f("ck_voice_item_origin")),
        sa.UniqueConstraint("party_domain", "text_hash",
                            name=op.f("uq_voice_item_party_domain_text_hash")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_voice_item")),
    )  # fmt: skip
    op.create_index(op.f("ix_voice_item_party_domain"), "voice_item", ["party_domain"])


def downgrade() -> None:
    op.drop_table("voice_item")
    op.drop_constraint(op.f("ck_crawl_job_kind"), "crawl_job", type_="check")
    op.execute(
        "ALTER TABLE crawl_job ADD CONSTRAINT ck_crawl_job_kind CHECK (kind IN ('crawl', "
        "'refresh', 'discovery', 'analysis')) NOT VALID"
    )
