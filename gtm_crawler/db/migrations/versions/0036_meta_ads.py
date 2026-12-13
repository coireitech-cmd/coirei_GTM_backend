"""Meta ad accounts on social_connection (meta_ads.py)

* social_connection.account_kind: ``meta_ad_account`` (a Meta ad account read through
  the Marketing API with the connecting user's ``ads_read`` token).
* social_connection.conversion_event: the Meta action type the company chose to count
  as a conversion (none: conversions are not stored).
* social_connection.last_synced_at: when its ad results were last pulled (null: never,
  or a resync was asked for).

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-02 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KINDS = "'instagram', 'facebook_page', 'youtube', 'linkedin_page'"


def _kinds(values: str) -> None:
    op.drop_constraint(op.f("ck_social_connection_account_kind"), "social_connection",
                       type_="check")  # fmt: skip
    op.create_check_constraint(op.f("ck_social_connection_account_kind"), "social_connection",
                               f"account_kind IN ({values})")  # fmt: skip


def upgrade() -> None:
    _kinds(f"{_KINDS}, 'meta_ad_account'")
    op.add_column("social_connection", sa.Column("conversion_event", sa.Text(), nullable=True))
    op.add_column("social_connection",
                  sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM social_connection WHERE account_kind = 'meta_ad_account'")
    op.drop_column("social_connection", "last_synced_at")
    op.drop_column("social_connection", "conversion_event")
    _kinds(_KINDS)
