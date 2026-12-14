"""Convert a stored JSON null plaintext credential into SQL NULL.

Revision ID: b9d4e2a7c150
Revises: f5a3c9d8e271
Create Date: 2026-12-14
"""
from typing import Sequence, Union

from alembic import op


revision: str = "b9d4e2a7c150"
down_revision: Union[str, None] = "f5a3c9d8e271"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Clearing the column used to store the JSON value null; make those rows SQL NULL.

    token_json::jsonb works whether the column is json or jsonb. Rows that hold a
    real credential, or are already SQL NULL, are not touched.
    """
    op.execute("UPDATE onebox_tokens SET token_json = NULL WHERE token_json::jsonb = 'null'::jsonb")


def downgrade() -> None:
    """Nothing to undo: JSON null and SQL NULL both mean there is no plaintext credential."""
