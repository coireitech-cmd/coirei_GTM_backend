"""voice_item.organization_id: an imported review is private to the company it was
imported for (user decision 2026-11-28)

* organization_id: the company an operator import was made for; its reviews show in
  that company's voice of customer only, never in a report of a company that has the
  reviewed domain as a competitor. Null for what was collected in public (search,
  pages robots.txt allows, official feeds): shared by every company.

Downgrade drops the column: imported reviews become shared again.

Revision ID: 0032
Revises: 0031
Create Date: 2026-11-28 01:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("voice_item", sa.Column(
        "organization_id", sa.BigInteger(),
        sa.ForeignKey("organization.id", name=op.f("fk_voice_item_organization_id_organization")),
        nullable=True))  # fmt: skip
    op.create_index(op.f("ix_voice_item_organization_id"), "voice_item", ["organization_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_voice_item_organization_id"), table_name="voice_item")
    op.drop_column("voice_item", "organization_id")
