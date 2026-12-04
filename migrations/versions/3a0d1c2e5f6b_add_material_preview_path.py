"""add material preview path

Revision ID: 3a0d1c2e5f6b
Revises: 4f7ac12d89e1
Create Date: 2026-12-04

"""
from alembic import op
import sqlalchemy as sa


revision = "3a0d1c2e5f6b"
down_revision = "4f7ac12d89e1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("materials", sa.Column("preview_path", sa.String(length=255), nullable=True))


def downgrade():
    op.drop_column("materials", "preview_path")
