"""convert users.user_type to enum

Revision ID: a9b8c7d6e5f4
Revises: f3a1c2b4d5e6
Create Date: 2026-12-23 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a9b8c7d6e5f4"
down_revision: Union[str, Sequence[str], None] = "f3a1c2b4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("ck_users_institutional_identity", "users", type_="check")
    op.execute("ALTER TABLE users ALTER COLUMN user_type DROP DEFAULT")

    user_type = sa.Enum("student", "faculty", name="usertype")
    user_type.create(op.get_bind())
    op.alter_column(
        "users",
        "user_type",
        existing_type=sa.Text(),
        type_=user_type,
        existing_nullable=False,
        postgresql_using="user_type::usertype",
    )
    op.execute(
        "ALTER TABLE users ALTER COLUMN user_type SET DEFAULT 'student'::usertype"
    )

    op.create_check_constraint(
        "ck_users_institutional_identity",
        "users",
        "(user_type = 'student' AND emp_id IS NULL) "
        "OR (user_type = 'faculty' AND emp_id = roll_no)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_institutional_identity", "users", type_="check")
    op.execute("ALTER TABLE users ALTER COLUMN user_type DROP DEFAULT")

    op.alter_column(
        "users",
        "user_type",
        existing_type=sa.Enum("student", "faculty", name="usertype"),
        type_=sa.Text(),
        existing_nullable=False,
        postgresql_using="user_type::text",
    )
    op.execute("ALTER TABLE users ALTER COLUMN user_type SET DEFAULT 'student'")
    sa.Enum("student", "faculty", name="usertype").drop(op.get_bind())

    op.create_check_constraint(
        "ck_users_institutional_identity",
        "users",
        "(user_type = 'student' AND emp_id IS NULL) "
        "OR (user_type = 'faculty' AND emp_id = roll_no)",
    )
