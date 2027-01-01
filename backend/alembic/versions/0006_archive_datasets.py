"""Immutable archive selection and pinned daily versions."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0006_archive_datasets"
down_revision = "0005_archive_quality"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("market_archive_datasets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("manifest", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_table("market_archive_dataset_days",
        sa.Column("dataset_id", sa.String(64), sa.ForeignKey("market_archive_datasets.id"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("block_id", sa.String(64), sa.ForeignKey("market_archive_blocks.id"), nullable=True),
        sa.Column("calendar_id", sa.String(64), sa.ForeignKey("market_archive_calendars.id"), nullable=True),
        sa.CheckConstraint("block_id IS NOT NULL OR calendar_id IS NOT NULL", name="ck_dataset_day_evidence"))
    op.create_index("ix_dataset_day_block", "market_archive_dataset_days", ["block_id"])


def downgrade():
    raise RuntimeError("Frozen archive datasets must not be discarded by migration downgrade")
