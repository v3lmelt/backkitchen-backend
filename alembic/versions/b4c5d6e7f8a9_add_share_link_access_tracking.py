"""Add access_count and last_accessed_at tracking columns to track_share_links.

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
"""

from alembic import op
import sqlalchemy as sa

revision = "b4c5d6e7f8a9"
down_revision = "a3b4c5d6e7f8"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("track_share_links"):
        return

    cols = {c["name"] for c in inspector.get_columns("track_share_links")}
    with op.batch_alter_table("track_share_links") as batch:
        if "access_count" not in cols:
            batch.add_column(
                sa.Column("access_count", sa.Integer(), nullable=False, server_default="0")
            )
        if "last_accessed_at" not in cols:
            batch.add_column(sa.Column("last_accessed_at", sa.DateTime(), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("track_share_links"):
        return

    cols = {c["name"] for c in inspector.get_columns("track_share_links")}
    with op.batch_alter_table("track_share_links") as batch:
        if "last_accessed_at" in cols:
            batch.drop_column("last_accessed_at")
        if "access_count" in cols:
            batch.drop_column("access_count")
