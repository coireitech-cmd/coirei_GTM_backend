"""Meta detailed targeting (meta_publish.py): per ad account, what a person picked that
every ad set must match (``include``) or must not (``exclude``), Meta ids with their
type (interests, behaviors, work_positions, ...).

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-03 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("meta_ads_settings", sa.Column("detailed_targeting", JSONB(), nullable=False,
                                                 server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("meta_ads_settings", "detailed_targeting")
