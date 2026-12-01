"""table social_capture (social.py, spec F)

* social_capture: a competitor's social posts and profiles as an operator imported
  them (gtm-market --import-posts), one row per competitor per import file.

Downgrade drops the table (imported posts are lost).

Revision ID: 0029
Revises: 0028
Create Date: 2026-11-19 18:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "social_capture",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("import_id", sa.Text(), nullable=False),
        sa.Column("operator", sa.Text(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("profiles", postgresql.JSONB(), nullable=False),
        sa.Column("posts", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("domain", "import_id",
                            name=op.f("uq_social_capture_domain_import_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_social_capture")),
    )  # fmt: skip
    op.create_index(op.f("ix_social_capture_domain"), "social_capture", ["domain"])


def downgrade() -> None:
    op.drop_table("social_capture")
