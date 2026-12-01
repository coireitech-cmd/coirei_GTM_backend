"""table social_connection (connect.py, spec F)

* social_connection: a social account a company connected (OAuth): Meta (Instagram,
  Facebook Pages), Google (YouTube), LinkedIn (company pages). Tokens are stored
  encrypted (Fernet, integrations.encryption_key).

Downgrade drops the table (every connection is lost: users reconnect).

Revision ID: 0030
Revises: 0029
Create Date: 2026-11-19 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "social_connection",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("organization_id", sa.BigInteger(),
                  sa.ForeignKey("organization.id",
                                name=op.f("fk_social_connection_organization_id_organization")),
                  nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("account_kind", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("account_name", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("token_enc", sa.LargeBinary(), nullable=False),
        sa.Column("refresh_enc", sa.LargeBinary(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.CheckConstraint("provider IN ('meta', 'google', 'linkedin')",
                           name=op.f("ck_social_connection_provider")),
        sa.CheckConstraint("account_kind IN ('instagram', 'facebook_page', 'youtube', "
                           "'linkedin_page')", name=op.f("ck_social_connection_account_kind")),
        sa.CheckConstraint("status IN ('connected', 'expired', 'revoked')",
                           name=op.f("ck_social_connection_status")),
        sa.UniqueConstraint("organization_id", "account_kind", "account_id",
                            name=op.f("uq_social_connection_organization_id_account_kind_"
                                      "account_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_social_connection")),
    )  # fmt: skip
    op.create_index(op.f("ix_social_connection_organization_id"), "social_connection",
                    ["organization_id"])  # fmt: skip


def downgrade() -> None:
    op.drop_table("social_connection")
