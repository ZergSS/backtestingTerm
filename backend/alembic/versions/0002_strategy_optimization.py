"""Share the durable strategy queue with visual optimization jobs."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002_strategy_optimization"
down_revision = "0001_strategy_workbench"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("strategy_runs", sa.Column("job_kind", sa.String(16),
                                            nullable=False, server_default="backtest"))
    op.add_column("strategy_runs", sa.Column("optimization_spec", JSONB))
    op.add_column("strategy_runs", sa.Column("selection", JSONB))
    op.create_check_constraint("ck_strategy_run_kind", "strategy_runs",
                               "job_kind IN ('backtest','optimization')")


def downgrade():
    # Do not silently reinterpret optimization rows or selected candidates as
    # ordinary backtests, or delete historical user results.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM strategy_runs WHERE job_kind='optimization'
                   OR selection IS NOT NULL AND selection <> 'null'::jsonb) THEN
            RAISE EXCEPTION 'Cannot downgrade with optimization history present';
        END IF;
    END $$""")
    op.drop_constraint("ck_strategy_run_kind", "strategy_runs", type_="check")
    op.drop_column("strategy_runs", "selection")
    op.drop_column("strategy_runs", "optimization_spec")
    op.drop_column("strategy_runs", "job_kind")
