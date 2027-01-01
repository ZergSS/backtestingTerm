"""Catalog for immutable daily archive blocks (not the disposable cache)."""
from alembic import op
import sqlalchemy as sa

revision = "0003_market_archive"
down_revision = "0002_strategy_optimization"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "market_archive_blocks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("schema_version", sa.Integer, nullable=False),
        sa.Column("exchange", sa.String(10), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("symbol", sa.String(128), nullable=False),
        sa.Column("timeframe", sa.String(4), nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.Column("file_bytes", sa.BigInteger, nullable=False),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("source", sa.String(128), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("schema_version = 1", name="ck_archive_schema"),
        sa.CheckConstraint("timeframe = '1m'", name="ck_archive_timeframe"),
        sa.CheckConstraint("row_count BETWEEN 1 AND 1440", name="ck_archive_rows"),
        sa.CheckConstraint("file_bytes > 0", name="ck_archive_size"),
    )
    op.create_index("ix_archive_instrument_day", "market_archive_blocks",
                    ["exchange", "market", "symbol", "timeframe", "day", "published_at"])


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM market_archive_blocks) THEN
            RAISE EXCEPTION 'Cannot downgrade with published market archive data';
        END IF;
    END $$""")
    op.drop_table("market_archive_blocks")
