"""Add album_invite_codes table for independent album invite links.

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c5d6e7f8a9b0"
down_revision: Union[str, Sequence[str], None] = "b4c5d6e7f8a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_index(inspector: sa.Inspector, table_name: str, index_name: str) -> bool:
    return any(index["name"] == index_name for index in inspector.get_indexes(table_name))


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    required_tables = {"albums", "users"}
    if not required_tables.issubset(set(inspector.get_table_names())):
        return

    if not inspector.has_table("album_invite_codes"):
        op.create_table(
            "album_invite_codes",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("album_id", sa.Integer(), nullable=False),
            sa.Column("code", sa.String(length=16), nullable=False),
            sa.Column("role", sa.String(length=30), nullable=False, server_default="member"),
            sa.Column("join_circle", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("created_by", sa.Integer(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["album_id"], ["albums.id"]),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
            sa.PrimaryKeyConstraint("id"),
        )

    inspector = sa.inspect(bind)
    if not _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_id"):
        op.create_index(op.f("ix_album_invite_codes_id"), "album_invite_codes", ["id"], unique=False)
    if not _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_album_id"):
        op.create_index(op.f("ix_album_invite_codes_album_id"), "album_invite_codes", ["album_id"], unique=False)
    if not _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_code"):
        op.create_index(op.f("ix_album_invite_codes_code"), "album_invite_codes", ["code"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("album_invite_codes"):
        return

    if _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_code"):
        op.drop_index(op.f("ix_album_invite_codes_code"), table_name="album_invite_codes")
    if _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_album_id"):
        op.drop_index(op.f("ix_album_invite_codes_album_id"), table_name="album_invite_codes")
    if _has_index(inspector, "album_invite_codes", "ix_album_invite_codes_id"):
        op.drop_index(op.f("ix_album_invite_codes_id"), table_name="album_invite_codes")
    op.drop_table("album_invite_codes")
