"""Versioned operator calendars and raw source duplicate observations."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0005_archive_quality"
down_revision = "0004_archive_downloads"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "market_archive_calendars",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("exchange", sa.String(10), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("symbol", sa.String(128), nullable=False),
        sa.Column("timeframe", sa.String(4), nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("schedule", JSONB, nullable=False),
        sa.Column("source", sa.String(500), nullable=False),
        sa.Column("label", sa.String(100), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("timeframe = '1m'", name="ck_archive_calendar_tf"),
    )
    op.create_index("ix_archive_calendar_key", "market_archive_calendars",
                    ["exchange", "market", "symbol", "timeframe", "day", "published_at"])
    op.add_column("market_archive_job_days", sa.Column("duplicate_count", sa.Integer))
    op.add_column("market_archive_job_days", sa.Column("observed_at", sa.DateTime(timezone=True)))
    op.create_check_constraint("ck_archive_day_duplicates", "market_archive_job_days",
                               "duplicate_count IS NULL OR duplicate_count >= 0")


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM market_archive_calendars)
           OR EXISTS (SELECT 1 FROM market_archive_job_days
                      WHERE duplicate_count IS NOT NULL OR observed_at IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot downgrade with archive quality history';
        END IF;
    END $$""")
    op.drop_constraint("ck_archive_day_duplicates", "market_archive_job_days", type_="check")
    op.drop_column("market_archive_job_days", "observed_at")
    op.drop_column("market_archive_job_days", "duplicate_count")
    op.drop_table("market_archive_calendars")
