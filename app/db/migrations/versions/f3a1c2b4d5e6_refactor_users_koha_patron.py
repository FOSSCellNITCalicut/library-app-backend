"""refactor users around Koha patron ID and Google-only login

Revision ID: f3a1c2b4d5e6
Revises: b7e8f9a0c1d2
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "f3a1c2b4d5e6"
down_revision: Union[str, Sequence[str], None] = "b7e8f9a0c1d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("koha_patron_id", sa.Integer(), nullable=True))
    op.create_index("ix_users_koha_patron_id", "users", ["koha_patron_id"], unique=False)
    op.alter_column("users", "last_verified_at", new_column_name="last_login_at")
    op.drop_column("users", "is_google_verified")
    op.drop_column("users", "creds_enc")
    op.drop_column("users", "cgisessid")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("cgisessid", sa.Text(), nullable=False, server_default=""),
    )
    op.alter_column("users", "cgisessid", server_default=None)
    op.add_column("users", sa.Column("creds_enc", sa.LargeBinary(), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "is_google_verified",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.alter_column("users", "last_login_at", new_column_name="last_verified_at")
    op.drop_index("ix_users_koha_patron_id", table_name="users")
    op.drop_column("users", "koha_patron_id")
