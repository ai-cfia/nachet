"""Remove conversion settings from release metadata.

Revision ID: 4d7f0f3a5e21
Revises: c83f26d5ea02
"""

import sqlalchemy as sa
from alembic import op

revision = "4d7f0f3a5e21"
down_revision = "c83f26d5ea02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop the unused conversion settings from release registrations."""
    schema = op.get_context().opts.get("version_table_schema")
    with op.batch_alter_table("dataset_release", schema=schema) as batch:
        batch.drop_column("conversion_settings")


def downgrade() -> None:
    """Restore the nullable conversion settings column."""
    schema = op.get_context().opts.get("version_table_schema")
    with op.batch_alter_table("dataset_release", schema=schema) as batch:
        batch.add_column(sa.Column("conversion_settings", sa.JSON(), nullable=True))
