"""Durable per-candidate results and pausing for local research."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007_research_checkpoints"
down_revision = "0006_archive_datasets"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("strategy_runs",sa.Column("resumable",sa.Boolean(),nullable=False,server_default=sa.false()))
    op.add_column("strategy_runs",sa.Column("pause_requested",sa.Boolean(),nullable=False,server_default=sa.false()))
    op.add_column("strategy_runs",sa.Column("research_elapsed_ms",sa.BigInteger(),nullable=False,server_default="0"))
    op.add_column("strategy_runs",sa.Column("checkpoint_identity",JSONB()))
    op.drop_constraint("ck_strategy_run_status","strategy_runs",type_="check")
    op.create_check_constraint("ck_strategy_run_status","strategy_runs",
        "status IN ('queued','preparing','running','reporting','completed','failed','cancelled','paused')")
    op.create_table("strategy_trial_checkpoints",
        sa.Column("run_id",sa.String(32),sa.ForeignKey("strategy_runs.id"),primary_key=True),
        sa.Column("ordinal",sa.Integer(),primary_key=True),
        sa.Column("candidate_index",sa.BigInteger(),nullable=False),
        sa.Column("payload",JSONB(),nullable=False),
        sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
        sa.UniqueConstraint("run_id","candidate_index",name="uq_strategy_checkpoint_candidate"))


def downgrade():
    raise RuntimeError("Research checkpoints must not be discarded by migration downgrade")
