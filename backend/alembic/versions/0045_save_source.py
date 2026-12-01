"""where a save came from (a port or recompilation) and which games are ports

Revision ID: 0045_save_source
Revises: 0044_controller_support_manual
Create Date: 2026-12-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0045_save_source"
down_revision: str | None = "0044_controller_support_manual"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("save_versions", sa.Column("source", sa.JSON(), nullable=True))
    op.add_column("games", sa.Column("port", sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column("games", "port")
    op.drop_column("save_versions", "source")
