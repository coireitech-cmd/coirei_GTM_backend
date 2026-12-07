"""Meta autopilot (meta_autopilot.py): per ad account, whether briefs are published and
turned on without a person, the folder the posters are taken from, and the monthly
budget the daily one is cut from.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-03 00:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("meta_ads_settings", sa.Column("autopilot", sa.Boolean(), nullable=False,
                                                 server_default=sa.text("false")))
    op.add_column("meta_ads_settings", sa.Column("poster_dir", sa.Text(), nullable=True))
    op.add_column("meta_ads_settings", sa.Column("monthly_budget", sa.BigInteger(),
                                                 nullable=False, server_default=sa.text("0")))


def downgrade() -> None:
    for c in ("monthly_budget", "poster_dir", "autopilot"):
        op.drop_column("meta_ads_settings", c)
