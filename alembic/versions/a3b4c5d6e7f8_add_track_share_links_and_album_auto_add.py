"""Add track_share_links table and albums.auto_add_circle_members column.

Revision ID: a3b4c5d6e7f8
Revises: a1b2c3d4e5f7
"""

from alembic import op
import sqlalchemy as sa

revision = "a3b4c5d6e7f8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("albums"):
        album_cols = {c["name"] for c in inspector.get_columns("albums")}
        if "auto_add_circle_members" not in album_cols:
            with op.batch_alter_table("albums") as batch:
                batch.add_column(
                    sa.Column(
                        "auto_add_circle_members",
                        sa.Boolean(),
                        nullable=False,
                        server_default="0",
                    )
                )

    if not inspector.has_table("track_share_links"):
        op.create_table(
            "track_share_links",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "track_id",
                sa.Integer(),
                sa.ForeignKey("tracks.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("token", sa.String(length=64), nullable=False),
            sa.Column(
                "created_by_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "allow_master",
                sa.Boolean(),
                nullable=False,
                server_default="1",
            ),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_track_share_links_id", "track_share_links", ["id"])
        op.create_index("ix_track_share_links_track_id", "track_share_links", ["track_id"])
        op.create_index("ix_track_share_links_token", "track_share_links", ["token"], unique=True)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("track_share_links"):
        op.drop_index("ix_track_share_links_token", table_name="track_share_links")
        op.drop_index("ix_track_share_links_track_id", table_name="track_share_links")
        op.drop_index("ix_track_share_links_id", table_name="track_share_links")
        op.drop_table("track_share_links")

    if inspector.has_table("albums"):
        album_cols = {c["name"] for c in inspector.get_columns("albums")}
        if "auto_add_circle_members" in album_cols:
            with op.batch_alter_table("albums") as batch:
                batch.drop_column("auto_add_circle_members")
