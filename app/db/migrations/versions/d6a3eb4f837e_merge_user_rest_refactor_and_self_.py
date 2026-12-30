"""merge user REST refactor and self-checkout heads

Revision ID: d6a3eb4f837e
Revises: a9b8c7d6e5f4, c8d9e0f1a2b3
Create Date: 2026-12-24 16:30:52.785222

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd6a3eb4f837e'
down_revision: Union[str, Sequence[str], None] = ('a9b8c7d6e5f4', 'c8d9e0f1a2b3')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
