"""Durable archive jobs and atomic per-day checkpoints."""
import sqlalchemy as sa

from alembic import op

revision = "0004_archive_downloads"
down_revision = "0003_market_archive"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "market_archive_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("exchange", sa.String(10), nullable=False),
        sa.Column("market", sa.String(10), nullable=False),
        sa.Column("symbol", sa.String(128), nullable=False),
        sa.Column("timeframe", sa.String(4), nullable=False),
        sa.Column("start_day", sa.Date, nullable=False),
        sa.Column("end_day", sa.Date, nullable=False),
        sa.Column("next_day", sa.Date, nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("cancel_requested", sa.Boolean, nullable=False),
        sa.Column("owner", sa.String(32)),
        sa.Column("error", sa.String(500)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("start_day < end_day AND next_day >= start_day AND next_day <= end_day",
                           name="ck_archive_job_period"),
        sa.CheckConstraint("timeframe = '1m'", name="ck_archive_job_tf"),
        sa.CheckConstraint("mode IN ('missing','refresh')", name="ck_archive_job_mode"),
        sa.CheckConstraint("status IN ('queued','running','completed','cancelled','failed')",
                           name="ck_archive_job_status"),
    )
    op.create_index("ix_archive_jobs_status_created", "market_archive_jobs",
                    ["status", "created_at"])
    op.create_table(
        "market_archive_job_days",
        sa.Column("job_id", sa.String(32), sa.ForeignKey("market_archive_jobs.id"), primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("outcome", sa.String(10), nullable=False),
        sa.Column("block_id", sa.String(64), sa.ForeignKey("market_archive_blocks.id")),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.CheckConstraint(
            "(outcome = 'empty' AND block_id IS NULL AND row_count = 0) OR "
            "(outcome IN ('fetched','reused') AND block_id IS NOT NULL AND row_count BETWEEN 1 AND 1440)",
            name="ck_archive_job_day_outcome"),
    )


def downgrade():
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM market_archive_jobs) THEN
            RAISE EXCEPTION 'Cannot downgrade with archive download history';
        END IF;
    END $$""")
    op.drop_table("market_archive_job_days")
    op.drop_table("market_archive_jobs")
