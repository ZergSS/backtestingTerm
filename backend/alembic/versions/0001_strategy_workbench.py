"""Versioned strategies and durable runs."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision="0001_strategy_workbench"
down_revision=None
branch_labels=None
depends_on=None


def upgrade():
    op.create_table("strategies",
        sa.Column("id",sa.String(32),primary_key=True),
        sa.Column("name",sa.String(100),nullable=False),
        sa.Column("kind",sa.String(10),nullable=False),
        sa.Column("revision",sa.Integer,nullable=False),
        sa.Column("archived",sa.Boolean,nullable=False,server_default=sa.false()),
        sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
        sa.Column("updated_at",sa.DateTime(timezone=True),nullable=False))
    op.create_table("strategy_revisions",
        sa.Column("strategy_id",sa.String(32),sa.ForeignKey("strategies.id"),primary_key=True),
        sa.Column("revision",sa.Integer,primary_key=True),
        sa.Column("payload",JSONB,nullable=False),
        sa.Column("created_at",sa.DateTime(timezone=True),nullable=False))
    op.create_table("strategy_runs",
        sa.Column("id",sa.String(32),primary_key=True),
        sa.Column("strategy_id",sa.String(32),nullable=False),
        sa.Column("revision",sa.Integer,nullable=False),
        sa.Column("status",sa.String(16),nullable=False),
        sa.Column("request",JSONB,nullable=False),
        sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
        sa.Column("updated_at",sa.DateTime(timezone=True),nullable=False),
        sa.Column("cancel_requested",sa.Boolean,nullable=False,server_default=sa.false()),
        sa.Column("processed_bars",sa.Integer,nullable=False,server_default="0"),
        sa.Column("total_bars",sa.Integer),
        sa.Column("error",sa.String(2000)),
        sa.Column("summary",JSONB),
        sa.Column("input_gzip",sa.LargeBinary),
        sa.Column("report_gzip",sa.LargeBinary),
        sa.ForeignKeyConstraint(["strategy_id","revision"],["strategy_revisions.strategy_id","strategy_revisions.revision"]),
        sa.CheckConstraint("status IN ('queued','preparing','running','reporting','completed','failed','cancelled')",
                           name="ck_strategy_run_status"))
    op.create_table("strategy_run_exports",
        sa.Column("run_id",sa.String(32),sa.ForeignKey("strategy_runs.id"),primary_key=True),
        sa.Column("kind",sa.String(20),primary_key=True),
        sa.Column("payload_gzip",sa.LargeBinary,nullable=False))
    op.create_index("ix_strategy_runs_status_created","strategy_runs",["status","created_at"])
    op.create_index("ix_strategy_runs_strategy_created","strategy_runs",["strategy_id","created_at"])


def downgrade():
    op.drop_table("strategy_run_exports")
    op.drop_table("strategy_runs")
    op.drop_table("strategy_revisions")
    op.drop_table("strategies")
