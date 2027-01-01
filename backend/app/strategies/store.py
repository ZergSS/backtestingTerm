"""PostgreSQL strategy revisions and durable backtest jobs.

All public operations use short transactions. A run references an immutable
revision. Large frozen input/report bytes are separate from list projections.
"""
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from app.backtest.runner import BacktestCancelled
from app.strategies.models import RunRequest, StrategyDraft
from app.strategies.parameter_hints import revision_summary
from app.strategies.optimization import candidate_timeframe
from app.strategies.optimization import OptimizationSpec, PythonOptimizationSpec, validate_targets, validate_scenario_plan

metadata=sa.MetaData()
json_type=sa.JSON().with_variant(JSONB(),"postgresql")
strategies=sa.Table("strategies",metadata,
    sa.Column("id",sa.String(32),primary_key=True),
    sa.Column("name",sa.String(100),nullable=False),
    sa.Column("kind",sa.String(10),nullable=False),
    sa.Column("revision",sa.Integer,nullable=False),
    sa.Column("archived",sa.Boolean,nullable=False,server_default=sa.false()),
    sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
    sa.Column("updated_at",sa.DateTime(timezone=True),nullable=False))
revisions=sa.Table("strategy_revisions",metadata,
    sa.Column("strategy_id",sa.String(32),sa.ForeignKey("strategies.id"),primary_key=True),
    sa.Column("revision",sa.Integer,primary_key=True),
    sa.Column("payload",json_type,nullable=False),
    sa.Column("created_at",sa.DateTime(timezone=True),nullable=False))
runs=sa.Table("strategy_runs",metadata,
    sa.Column("id",sa.String(32),primary_key=True),
    sa.Column("strategy_id",sa.String(32),nullable=False),
    sa.Column("revision",sa.Integer,nullable=False),
    sa.Column("status",sa.String(16),nullable=False),
    sa.Column("job_kind",sa.String(16),nullable=False,server_default="backtest"),
    sa.Column("optimization_spec",json_type),
    sa.Column("selection",json_type),
    sa.Column("request",json_type,nullable=False),
    sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
    sa.Column("updated_at",sa.DateTime(timezone=True),nullable=False),
    sa.Column("cancel_requested",sa.Boolean,nullable=False,server_default=sa.false()),
    sa.Column("resumable",sa.Boolean,nullable=False,server_default=sa.false()),
    sa.Column("pause_requested",sa.Boolean,nullable=False,server_default=sa.false()),
    sa.Column("research_elapsed_ms",sa.BigInteger,nullable=False,server_default="0"),
    sa.Column("checkpoint_identity",json_type),
    sa.Column("processed_bars",sa.Integer,nullable=False,server_default="0"),
    sa.Column("total_bars",sa.Integer,nullable=True),
    sa.Column("error",sa.String(2000),nullable=True),
    sa.Column("summary",json_type,nullable=True),
    sa.Column("input_gzip",sa.LargeBinary,nullable=True),
    sa.Column("report_gzip",sa.LargeBinary,nullable=True),
    sa.ForeignKeyConstraint(["strategy_id","revision"],["strategy_revisions.strategy_id","strategy_revisions.revision"]),
    sa.CheckConstraint("status IN ('queued','preparing','running','reporting','completed','failed','cancelled','paused')",
                       name="ck_strategy_run_status"),
    sa.CheckConstraint("job_kind IN ('backtest','optimization')",name="ck_strategy_run_kind"))
exports=sa.Table("strategy_run_exports",metadata,
    sa.Column("run_id",sa.String(32),sa.ForeignKey("strategy_runs.id"),primary_key=True),
    sa.Column("kind",sa.String(20),primary_key=True),
    sa.Column("payload_gzip",sa.LargeBinary,nullable=False))
checkpoints=sa.Table("strategy_trial_checkpoints",metadata,
    sa.Column("run_id",sa.String(32),sa.ForeignKey("strategy_runs.id"),primary_key=True),
    sa.Column("ordinal",sa.Integer,primary_key=True),
    sa.Column("candidate_index",sa.BigInteger,nullable=False),
    sa.Column("payload",json_type,nullable=False),
    sa.Column("created_at",sa.DateTime(timezone=True),nullable=False),
    sa.UniqueConstraint("run_id","candidate_index",name="uq_strategy_checkpoint_candidate"))
sa.Index("ix_strategy_runs_status_created",runs.c.status,runs.c.created_at)
sa.Index("ix_strategy_runs_strategy_created",runs.c.strategy_id,runs.c.created_at)

ACTIVE=("queued","preparing","running","reporting")
WORKING=ACTIVE[1:]
UNFINISHED=(*ACTIVE,"paused")
RUN_FIELDS=tuple(c for c in runs.c if c.name not in ("input_gzip","report_gzip"))


class NotFound(Exception): pass
class Conflict(Exception): pass
class QueueFull(Exception): pass


def now():
    return datetime.now(UTC)


def dumped(draft:StrategyDraft):
    return draft.model_dump(mode="json")


class StrategyStore:
    def __init__(self,engine):
        self.engine=engine

    async def create(self,draft:StrategyDraft):
        key=uuid4().hex; stamp=now()
        row=dict(id=key,name=draft.title,kind=draft.kind,revision=1,archived=False,
                 created_at=stamp,updated_at=stamp)
        async with self.engine.begin() as conn:
            await conn.execute(strategies.insert().values(**row))
            await conn.execute(revisions.insert().values(strategy_id=key,revision=1,
                                                         payload=dumped(draft),created_at=stamp))
        return {**row,"draft":dumped(draft)}

    async def list_strategies(self,limit=100,offset=0,*,archived=False):
        async with self.engine.connect() as conn:
            query=sa.select(strategies).where(strategies.c.archived==archived).order_by(
                strategies.c.updated_at.desc(),strategies.c.id).limit(limit).offset(offset)
            return [dict(row) for row in (await conn.execute(query)).mappings()]

    async def get(self,key,version=None):
        async with self.engine.connect() as conn:
            row=(await conn.execute(sa.select(strategies).where(strategies.c.id==key))).mappings().one_or_none()
            if row is None: raise NotFound("Strategy not found")
            selected=row["revision"] if version is None else version
            rev=(await conn.execute(sa.select(revisions).where(revisions.c.strategy_id==key,
                revisions.c.revision==selected))).mappings().one_or_none()
            if rev is None: raise NotFound("Revision not found")
            return {**dict(row),"selected_revision":selected,"draft":rev["payload"],
                    "revision_created_at":rev["created_at"]}

    async def list_revisions(self,key,limit=100,offset=0):
        await self.get(key)
        async with self.engine.connect() as conn:
            query=sa.select(revisions.c.revision,revisions.c.created_at,revisions.c.payload).where(
                revisions.c.strategy_id==key).order_by(revisions.c.revision.desc()).limit(limit).offset(offset)
            return [{"revision":row["revision"],"created_at":row["created_at"],**revision_summary(row["payload"])}
                    for row in (await conn.execute(query)).mappings()]

    async def revise(self,key,expected,draft):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(strategies).where(strategies.c.id==key)
                                    .with_for_update())).mappings().one_or_none()
            if row is None: raise NotFound("Strategy not found")
            if row["archived"] or row["revision"]!=expected:
                raise Conflict("Strategy changed or archived; reload it")
            version=expected+1; stamp=now()
            await conn.execute(revisions.insert().values(strategy_id=key,revision=version,
                                                         payload=dumped(draft),created_at=stamp))
            await conn.execute(strategies.update().where(strategies.c.id==key).values(
                revision=version,name=draft.title,kind=draft.kind,updated_at=stamp))
        return await self.get(key,version)

    async def archive(self,key):
        async with self.engine.begin() as conn:
            result=await conn.execute(strategies.update().where(strategies.c.id==key)
                                      .values(archived=True,updated_at=now()))
            if result.rowcount!=1: raise NotFound("Strategy not found")

    async def restore(self,key):
        async with self.engine.begin() as conn:
            result=await conn.execute(strategies.update().where(strategies.c.id==key)
                                      .values(archived=False,updated_at=now()))
            if result.rowcount!=1: raise NotFound("Strategy not found")

    async def purge(self,key):
        """Explicit irreversible deletion. Archive first and never delete active jobs."""
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(strategies.c.archived).where(strategies.c.id==key)
                                    .with_for_update())).one_or_none()
            if row is None: raise NotFound("Strategy not found")
            if not row[0]: raise Conflict("Archive the strategy before permanent deletion")
            active=(await conn.execute(sa.select(sa.func.count()).select_from(runs)
                .where(runs.c.strategy_id==key,runs.c.status.in_(UNFINISHED)))).scalar_one()
            if active: raise Conflict("Cancel or finish active backtests or optimizations before deletion")
            await conn.execute(checkpoints.delete().where(checkpoints.c.run_id.in_(
                sa.select(runs.c.id).where(runs.c.strategy_id==key))))
            await conn.execute(exports.delete().where(exports.c.run_id.in_(
                sa.select(runs.c.id).where(runs.c.strategy_id==key))))
            await conn.execute(runs.delete().where(runs.c.strategy_id==key))
            await conn.execute(revisions.delete().where(revisions.c.strategy_id==key))
            await conn.execute(strategies.delete().where(strategies.c.id==key))

    async def enqueue(self,request:RunRequest,capacity=4,*,allow_python=False,approved_images=(),
                      optimization:OptimizationSpec|None=None,selection=None):
        async with self.engine.begin() as conn:
            # Serialize queue-capacity checks in PostgreSQL, even with concurrent requests.
            if conn.dialect.name=="postgresql":
                await conn.execute(sa.text("SELECT pg_advisory_xact_lock(68130271)"))
            row=(await conn.execute(sa.select(strategies.c.archived,revisions.c.payload)
                .join(revisions,strategies.c.id==revisions.c.strategy_id)
                .where(strategies.c.id==request.strategy_id,revisions.c.revision==request.revision)
                .with_for_update())).mappings().one_or_none()
            if row is None: raise NotFound("Strategy revision not found")
            if row["archived"]: raise Conflict("Strategy is archived")
            if row["payload"]["kind"]=="python":
                if optimization is not None and not isinstance(optimization,PythonOptimizationSpec):
                    raise Conflict("Python strategies require a Python optimization specification")
                if not allow_python:
                    raise Conflict("Python execution requires the isolated runner broker (not available)")
                from app.strategies.models import PythonDraft
                draft=PythonDraft.model_validate(row["payload"])
                if draft.environment_image and draft.environment_image not in approved_images:
                    raise Conflict("Python environment not approved or unavailable")
                if isinstance(optimization, PythonOptimizationSpec):
                    try:
                        draft.validate_sweep(optimization)
                        validate_scenario_plan(optimization,request.instrument,request.config,native_engine=draft.engine=="backtesting")
                    except ValueError as exc:
                        raise Conflict(str(exc)) from exc
                if isinstance(optimization, PythonOptimizationSpec) and optimization.optimizer == "native" and draft.engine != "backtesting":
                    raise Conflict("Backtest.optimize requires a Backtesting.py project")
                if draft.engine=="backtesting":
                    from app.strategies.isolated.native_host import validate_native_scenario
                    try:
                        validate_native_scenario(request.instrument,request.config)
                    except ValueError as exc:
                        raise Conflict(str(exc)) from exc
                if draft.signal_timeframe.value=="30s":
                    raise Conflict("30s signals require 30s base history")
            else:
                if isinstance(optimization,PythonOptimizationSpec):
                    raise Conflict("Visual strategies require a visual optimization specification")
                from app.strategies.visual import VisualStrategyDefinition
                definition=VisualStrategyDefinition.model_validate(row["payload"]["definition"])
                if definition.signal_timeframe.value=="30s":
                    raise Conflict("30s signals require 30s base history")
                if optimization is not None:
                    try:
                        validate_targets(definition,optimization)
                        validate_scenario_plan(optimization,request.instrument,request.config)
                    except ValueError as exc:
                        raise Conflict(str(exc)) from exc
                    if request.instrument.market=="spot" and definition.short_entry:
                        raise Conflict("Spot strategies must be long-only")
                # Candidate-specific risk is validated by the optimization engine.
                elif selection is None and request.instrument.market=="spot" and (definition.short_entry or definition.risk.leverage!=1):
                    raise Conflict("Spot strategies must be long-only with leverage 1")
                if optimization is None and selection is None and request.instrument.market=="futures" and definition.risk.leverage!=1:
                    raise Conflict("MOEX futures use contract guarantee margin, not leverage")
                if optimization is None and selection is None and definition.risk.leverage>request.config.max_leverage:
                    raise Conflict("Strategy leverage exceeds account limit")
            count=(await conn.execute(sa.select(sa.func.count()).select_from(runs)
                .where(runs.c.status.in_(ACTIVE)))).scalar_one()
            if count>=capacity: raise QueueFull("Backtest/optimization queue is full")
            key=uuid4().hex; stamp=now()
            await conn.execute(runs.insert().values(id=key,strategy_id=request.strategy_id,
                revision=request.revision,status="queued",request=request.model_dump(mode="json"),
                job_kind="optimization" if optimization is not None else "backtest",
                optimization_spec=optimization.model_dump(mode="json") if optimization is not None else None,
                selection=selection,
                resumable=(isinstance(optimization,PythonOptimizationSpec) and optimization.optimizer=="platform"
                           and optimization.walk_forward is None and optimization.holdout_start is None),
                created_at=stamp,updated_at=stamp,cancel_requested=False,processed_bars=0,
                total_bars=optimization.trial_count if optimization is not None else None))
        return await self.get_run(key,kind="optimization" if optimization is not None else "backtest")

    @staticmethod
    def _history_query():
        source=runs.alias("optimization_source")
        return sa.select(*RUN_FIELDS,revisions.c.payload.label("_revision_payload"),
                         source.c.optimization_spec.label("_candidate_spec")).join(revisions,
            sa.and_(runs.c.strategy_id==revisions.c.strategy_id,runs.c.revision==revisions.c.revision)
            ).outerjoin(source,runs.c.selection["optimization_id"].as_string()==source.c.id)

    @staticmethod
    def _history_row(row):
        data=dict(row)
        payload=data.pop("_revision_payload")
        candidate_spec=data.pop("_candidate_spec")
        context=revision_summary(payload)
        if candidate_spec and data.get("selection"):
            spec=(PythonOptimizationSpec if payload["kind"]=="python" else OptimizationSpec).model_validate(candidate_spec)
            index=data["selection"]["candidate_index"]
            frame=candidate_timeframe(context["signal_timeframe"],spec,index)
            context["signal_timeframe"]=getattr(frame,"value",frame)
            if payload["kind"]=="python":
                context["parameters"]={**context["parameters"],**{
                    axis.field:{"value":str(value),"value_type":axis.value_type}
                    for axis,value in zip(spec.axes,spec.values_at(index),strict=True) if axis.scope=="strategy"}}
        data["strategy_context"]=context
        return data

    async def list_runs(self,strategy_id=None,limit=50,offset=0,*,kind="backtest"):
        query=self._history_query().where(runs.c.job_kind==kind)
        if strategy_id: query=query.where(runs.c.strategy_id==strategy_id)
        async with self.engine.connect() as conn:
            return [self._history_row(row) for row in (await conn.execute(query.order_by(
                runs.c.created_at.desc(),runs.c.id).limit(limit).offset(offset))).mappings()]

    async def get_run(self,key,*,kind="backtest"):
        query=(self._history_query() if kind is not None else sa.select(*RUN_FIELDS)).where(runs.c.id==key)
        if kind is not None: query=query.where(runs.c.job_kind==kind)
        async with self.engine.connect() as conn:
            row=(await conn.execute(query)).mappings().one_or_none()
            if row is None: raise NotFound("Run not found")
            return self._history_row(row) if kind is not None else dict(row)

    async def claim(self):
        async with self.engine.begin() as conn:
            query=sa.select(*RUN_FIELDS,revisions.c.payload.label("draft")).join(revisions,
                sa.and_(runs.c.strategy_id==revisions.c.strategy_id,runs.c.revision==revisions.c.revision)
                ).where(runs.c.status=="queued",runs.c.cancel_requested==False).order_by(
                runs.c.created_at,runs.c.id).limit(1).with_for_update(skip_locked=True)
            row=(await conn.execute(query)).mappings().one_or_none()
            if row is None: return None
            result=await conn.execute(runs.update().where(runs.c.id==row["id"],runs.c.status=="queued")
                .values(status="preparing",updated_at=now()))
            if result.rowcount!=1: return None
            return {**dict(row),"status":"preparing"}

    async def recover(self):
        """One worker per local deployment; queued jobs survive restart."""
        async with self.engine.begin() as conn:
            await conn.execute(runs.update().where(runs.c.status.in_(WORKING),
                runs.c.cancel_requested==True).values(status="cancelled",pause_requested=False,updated_at=now()))
            # Keep completed trials and the frozen input. An in-flight trial may be retried.
            await conn.execute(runs.update().where(runs.c.status.in_(WORKING),
                runs.c.resumable==True).values(status="paused",pause_requested=False,error=None,updated_at=now()))
            await conn.execute(runs.update().where(runs.c.status.in_(WORKING)).values(
                status="failed",error="Worker restarted before run completed; submit a new run",updated_at=now()))

    async def transition(self,key,expected,status,**values):
        async with self.engine.begin() as conn:
            query=runs.update().where(runs.c.id==key,runs.c.status==expected,runs.c.cancel_requested==False)
            if status=="reporting":
                query=query.where(runs.c.pause_requested==False)
            result=await conn.execute(query.values(status=status,updated_at=now(),**values))
            return result.rowcount==1

    async def complete(self,key,summary,report_gzip,csv_gzip,processed):
        async with self.engine.begin() as conn:
            result=await conn.execute(runs.update().where(runs.c.id==key,
                runs.c.status=="reporting",runs.c.cancel_requested==False).values(
                status="completed",summary=summary,report_gzip=report_gzip,
                processed_bars=processed,updated_at=now()))
            if result.rowcount!=1: return False
            if csv_gzip:
                await conn.execute(exports.insert(),[
                    dict(run_id=key,kind=kind,payload_gzip=payload) for kind,payload in csv_gzip.items()])
            return True

    async def progress(self,key,processed):
        async with self.engine.begin() as conn:
            await conn.execute(runs.update().where(runs.c.id==key,runs.c.status=="running")
                               .values(processed_bars=processed,updated_at=now()))

    async def finish_error(self,key,error,cancelled=False):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(runs.c.status,runs.c.cancel_requested)
                .where(runs.c.id==key).with_for_update())).mappings().one_or_none()
            if not row or row["status"] not in WORKING: return
            cancelled=cancelled or row["cancel_requested"]
            await conn.execute(runs.update().where(runs.c.id==key).values(
                status="cancelled" if cancelled else "failed",pause_requested=False,error=None if cancelled else error[:2000],
                updated_at=now()))

    async def request_cancel(self,key,*,kind="backtest"):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(runs.c.status).where(runs.c.id==key,runs.c.job_kind==kind)
                                    .with_for_update())).scalar_one_or_none()
            if row is None: raise NotFound("Run not found")
            if row not in UNFINISHED: raise Conflict("Run already finished")
            values=dict(cancel_requested=True,pause_requested=False,updated_at=now())
            if row in ("queued","paused"): values["status"]="cancelled"
            await conn.execute(runs.update().where(runs.c.id==key).values(**values))
        return await self.get_run(key,kind=kind)

    async def request_pause(self,key):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(runs.c.status,runs.c.resumable,runs.c.cancel_requested)
                .where(runs.c.id==key,runs.c.job_kind=="optimization").with_for_update())).mappings().one_or_none()
            if row is None: raise NotFound("Run not found")
            if not row["resumable"]: raise Conflict("This optimization does not support checkpoints")
            if row["cancel_requested"] or row["status"] not in ("queued","preparing","running","paused"):
                raise Conflict("Optimization cannot be paused in this state")
            if row["status"]!="paused":
                values=dict(pause_requested=True,updated_at=now())
                if row["status"]=="queued": values.update(status="paused",pause_requested=False)
                await conn.execute(runs.update().where(runs.c.id==key).values(**values))
        return await self.get_run(key,kind="optimization")

    async def resume(self,key,capacity):
        async with self.engine.begin() as conn:
            if conn.dialect.name=="postgresql":
                await conn.execute(sa.text("SELECT pg_advisory_xact_lock(68130271)"))
            row=(await conn.execute(sa.select(runs.c.status,runs.c.resumable,runs.c.cancel_requested)
                .where(runs.c.id==key,runs.c.job_kind=="optimization").with_for_update())).mappings().one_or_none()
            if row is None: raise NotFound("Run not found")
            if not row["resumable"] or row["status"]!="paused" or row["cancel_requested"]:
                raise Conflict("Only paused optimization can be resumed")
            count=(await conn.execute(sa.select(sa.func.count()).select_from(runs)
                .where(runs.c.status.in_(ACTIVE)))).scalar_one()
            if count>=capacity: raise QueueFull("Backtest/optimization queue is full")
            await conn.execute(runs.update().where(runs.c.id==key).values(
                status="queued",pause_requested=False,error=None,updated_at=now()))
        return await self.get_run(key,kind="optimization")

    async def finish_paused(self,key):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(runs.c.status,runs.c.resumable,runs.c.cancel_requested)
                .where(runs.c.id==key).with_for_update())).mappings().one_or_none()
            if not row or not row["resumable"] or row["status"] not in WORKING: return
            await conn.execute(runs.update().where(runs.c.id==key).values(
                status="cancelled" if row["cancel_requested"] else "paused",
                pause_requested=False,error=None,updated_at=now()))

    async def checkpoint_state(self,key):
        # Only the single claimed worker uses the full snapshot.
        async with self.engine.connect() as conn:
            row=(await conn.execute(sa.select(runs.c.input_gzip,runs.c.checkpoint_identity,
                runs.c.research_elapsed_ms,runs.c.processed_bars).where(runs.c.id==key,runs.c.resumable==True)
                )).mappings().one_or_none()
            if row is None: raise Conflict("Checkpoint unavailable")
            trials=(await conn.execute(sa.select(checkpoints.c.payload).where(checkpoints.c.run_id==key)
                .order_by(checkpoints.c.ordinal))).scalars().all()
            if len(trials)!=row["processed_bars"] or (trials and (row["input_gzip"] is None or row["checkpoint_identity"] is None)):
                raise ValueError("Incomplete optimization checkpoint")
            return dict(row),tuple(trials)

    async def save_trial(self,key,ordinal,trial,identity,elapsed_ms):
        async with self.engine.begin() as conn:
            row=(await conn.execute(sa.select(runs.c.status,runs.c.resumable,runs.c.processed_bars,
                runs.c.total_bars,runs.c.cancel_requested,runs.c.pause_requested,runs.c.checkpoint_identity,
                runs.c.research_elapsed_ms).where(runs.c.id==key).with_for_update())).mappings().one_or_none()
            if row and row["cancel_requested"]: raise BacktestCancelled()
            if not row or not row["resumable"] or row["status"]!="running" or ordinal!=row["processed_bars"] or ordinal>=row["total_bars"]:
                raise ValueError("Unexpected optimization checkpoint position")
            if row["checkpoint_identity"] is not None and row["checkpoint_identity"]!=identity:
                raise ValueError("Research runner or frozen input changed; cannot combine trials")
            if elapsed_ms<row["research_elapsed_ms"]: raise ValueError("Research time went backwards")
            await conn.execute(checkpoints.insert().values(run_id=key,ordinal=ordinal,
                candidate_index=trial.index,payload=trial.model_dump(mode="json"),created_at=now()))
            await conn.execute(runs.update().where(runs.c.id==key).values(processed_bars=ordinal+1,
                checkpoint_identity=identity,research_elapsed_ms=elapsed_ms,updated_at=now()))
            return row["pause_requested"]

    async def recent_trials(self,key,limit=20,offset=0):
        job=await self.get_run(key,kind="optimization")
        if not job["resumable"]: raise Conflict("This optimization does not support checkpoints")
        async with self.engine.connect() as conn:
            rows=(await conn.execute(sa.select(checkpoints.c.payload).where(checkpoints.c.run_id==key)
                .order_by(checkpoints.c.ordinal.desc()).limit(limit).offset(offset))).scalars().all()
        return list(rows)

    async def artifact(self,key,kind,*,job_kind="backtest"):
        if kind.startswith("csv:") or kind=="preview":
            export_kind=kind[4:] if kind.startswith("csv:") else kind
            async with self.engine.connect() as conn:
                row=(await conn.execute(sa.select(runs.c.status,exports.c.payload_gzip)
                    .outerjoin(exports,sa.and_(exports.c.run_id==runs.c.id,exports.c.kind==export_kind))
                    .where(runs.c.id==key,runs.c.job_kind==job_kind))).one_or_none()
                if row is None: raise NotFound("Run not found")
                if row[0]!="completed" or row[1] is None: raise Conflict("Artifact not available")
                return row[1]
        col={"input":runs.c.input_gzip,"report":runs.c.report_gzip}.get(kind)
        if col is None: raise ValueError("Unknown artifact")
        async with self.engine.connect() as conn:
            row=(await conn.execute(sa.select(runs.c.status,col).where(runs.c.id==key,runs.c.job_kind==job_kind))).one_or_none()
            if row is None: raise NotFound("Run not found")
            if row[1] is None or (kind=="report" and row[0]!="completed"):
                raise Conflict("Artifact not available")
            return row[1]
