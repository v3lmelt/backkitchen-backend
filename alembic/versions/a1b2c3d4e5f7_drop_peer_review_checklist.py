"""Drop peer review checklist table and album/circle checklist columns.

Revision ID: a1b2c3d4e5f7
Revises: merge20260919
Create Date: 2026-11-27 12:40:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "a1b2c3d4e5f7"
down_revision = "merge20260919"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("checklist_items"):
        op.drop_table("checklist_items")

    if inspector.has_table("albums"):
        album_cols = {col["name"] for col in inspector.get_columns("albums")}
        drop_album_cols = [c for c in ("checklist_enabled", "checklist_template") if c in album_cols]
        if drop_album_cols:
            with op.batch_alter_table("albums") as batch_op:
                for col in drop_album_cols:
                    batch_op.drop_column(col)

    if inspector.has_table("circles"):
        circle_cols = {col["name"] for col in inspector.get_columns("circles")}
        if "default_checklist_enabled" in circle_cols:
            with op.batch_alter_table("circles") as batch_op:
                batch_op.drop_column("default_checklist_enabled")


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table("circles"):
        circle_cols = {col["name"] for col in inspector.get_columns("circles")}
        if "default_checklist_enabled" not in circle_cols:
            with op.batch_alter_table("circles") as batch_op:
                batch_op.add_column(
                    sa.Column(
                        "default_checklist_enabled",
                        sa.Boolean(),
                        nullable=False,
                        server_default="0",
                    )
                )

    if inspector.has_table("albums"):
        album_cols = {col["name"] for col in inspector.get_columns("albums")}
        with op.batch_alter_table("albums") as batch_op:
            if "checklist_template" not in album_cols:
                batch_op.add_column(sa.Column("checklist_template", sa.Text(), nullable=True))
            if "checklist_enabled" not in album_cols:
                batch_op.add_column(
                    sa.Column(
                        "checklist_enabled",
                        sa.Boolean(),
                        nullable=False,
                        server_default="0",
                    )
                )

    if not inspector.has_table("checklist_items"):
        op.create_table(
            "checklist_items",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("track_id", sa.Integer(), sa.ForeignKey("tracks.id"), nullable=False, index=True),
            sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("workflow_cycle", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("source_version_id", sa.Integer(), sa.ForeignKey("track_source_versions.id"), nullable=True, index=True),
            sa.Column("label", sa.String(length=100), nullable=False),
            sa.Column("passed", sa.Boolean(), nullable=False),
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
        )

    inspector = sa.inspect(bind)
    if inspector.has_table("checklist_items"):
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("checklist_items")}
        if "ix_checklist_items_id" not in existing_indexes:
            op.create_index("ix_checklist_items_id", "checklist_items", ["id"])
