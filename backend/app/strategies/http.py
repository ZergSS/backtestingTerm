"""HTTP boundary for the local versioned strategy service."""
import asyncio
import gzip
import json
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from app.backtest.reporting import CSV_KINDS, json_chunks, report_preview
from app.strategies.models import (OptimizationRequest, PythonSyntaxRequest, ReviseStrategy, SaveCandidate, RunRequest, StrategyDraft,
                                  python_syntax_diagnostic)
from app.strategies.store import Conflict, NotFound, QueueFull
from app.strategies.isolated.manager_protocol import EnvironmentBuildRequest
from app.strategies.isolated.manager_client import ManagerError,manager_request

from app.replay.python_runtime import replay_python_available

router=APIRouter(prefix="/api",tags=["strategy-workbench"])


def service(request:Request):
    return request.app.state.strategy_service


async def call(operation):
    try:
        return await operation
    except NotFound as exc:
        raise HTTPException(404,str(exc)) from exc
    except Conflict as exc:
        raise HTTPException(409,str(exc)) from exc
    except QueueFull as exc:
        raise HTTPException(429,str(exc)) from exc
    except (SQLAlchemyError,OSError) as exc:
        raise HTTPException(503,"Strategy database unavailable; apply migrations and check PostgreSQL") from exc


@router.get("/strategies")
async def strategies(request:Request,limit:int=Query(100,ge=1,le=100),offset:int=Query(0,ge=0),archived:bool=False):
    return await call(service(request).store.list_strategies(limit,offset,archived=archived))


@router.post("/strategies",status_code=201)
async def create_strategy(request:Request,body:StrategyDraft):
    return await call(service(request).store.create(body))


@router.post("/strategies/python/validate")
async def validate_python(body:PythonSyntaxRequest):
    diagnostic=await asyncio.to_thread(python_syntax_diagnostic,body.source)
    return {"valid":diagnostic is None,"diagnostics":[diagnostic] if diagnostic else []}


@router.get("/strategies/capabilities")
async def capabilities(request:Request):
    runner=service(request)
    status={"python_configured":runner.broker_socket is not None,
            "python_enabled":runner.python_available(), "python_replay_enabled":replay_python_available(runner),
            "python_parallel_limit":runner.parallel_limit}
    if runner.broker_health is not None:
        status["python_error"]=runner.broker_health_error()
    return status


@router.get("/strategies/environments")
async def python_environments(request:Request):
    return [p.model_dump(mode="json") for p in service(request).environments()]


@router.get("/strategies/environments/build")
async def environment_build_status(request:Request):
    try:
        result=await asyncio.to_thread(manager_request,service(request).manager_socket,{"op":"status"})
        job=result.get("job")
        return {"available":True,"job":job if not job or job.get("kind")!="project" else None}
    except ManagerError:
        return {"available":False,"job":None}


@router.post("/strategies/environments/build",status_code=202)
async def environment_build(request:Request,body:EnvironmentBuildRequest):
    try:
        return await asyncio.to_thread(manager_request,service(request).manager_socket,
            {"op":"build","request":body.model_dump(mode="json")})
    except ManagerError as exc:
        raise HTTPException(exc.status,str(exc)) from exc


@router.get("/strategies/{key}")
async def get_strategy(request:Request,key:str):
    return await call(service(request).store.get(key))


@router.put("/strategies/{key}")
async def revise_strategy(request:Request,key:str,body:ReviseStrategy):
    return await call(service(request).store.revise(key,body.expected_revision,body.draft))


@router.delete("/strategies/{key}",status_code=204)
async def archive_strategy(request:Request,key:str):
    await call(service(request).store.archive(key))
    return Response(status_code=204)


@router.post("/strategies/{key}/restore",status_code=204)
async def restore_strategy(request:Request,key:str):
    await call(service(request).store.restore(key))
    return Response(status_code=204)


@router.delete("/strategies/{key}/permanent",status_code=204)
async def purge_strategy(request:Request,key:str):
    await call(service(request).store.purge(key))
    return Response(status_code=204)


@router.get("/strategies/{key}/revisions")
async def revisions(request:Request,key:str,limit:int=Query(100,ge=1,le=100),offset:int=Query(0,ge=0)):
    return await call(service(request).store.list_revisions(key,limit,offset))


@router.get("/strategies/{key}/revisions/{version}/parameters")
async def parameter_hints(request:Request,key:str,version:int):
    from app.strategies.parameter_hints import numeric_hints
    row=await call(service(request).store.get(key,version))
    return await asyncio.to_thread(numeric_hints,row["draft"])


@router.get("/strategies/{key}/revisions/{version}")
async def get_revision(request:Request,key:str,version:int):
    return await call(service(request).store.get(key,version))


@router.get("/backtests")
async def list_backtests(request:Request,strategy_id:str|None=None,
                        limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    return await call(service(request).store.list_runs(strategy_id,limit,offset))


@router.post("/backtests",status_code=202)
async def start_backtest(request:Request,body:RunRequest):
    return await call(service(request).enqueue(body))


@router.get("/backtests/{key}")
async def get_backtest(request:Request,key:str):
    return await call(service(request).store.get_run(key))


@router.post("/backtests/{key}/cancel")
async def cancel_backtest(request:Request,key:str):
    return await call(service(request).cancel(key))


def unpack_stream(packed):
    with gzip.GzipFile(fileobj=BytesIO(packed),mode="rb") as stream:
        while chunk:=stream.read(256*1024):
            yield chunk


@router.get("/backtests/{key}/preview")
async def get_preview(request:Request,key:str):
    # Older completed runs (prior to preview artifacts) are still readable.
    store=service(request).store
    try:
        packed=await store.artifact(key,"preview")
    except Conflict:
        full=await call(store.artifact(key,"report"))
        data=await asyncio.to_thread(lambda:b"".join(json_chunks(report_preview(json.loads(gzip.decompress(full))))))
        return Response(data,media_type="application/json",headers={"Cache-Control":"no-store"})
    except NotFound as exc:
        raise HTTPException(404,str(exc)) from exc
    except (SQLAlchemyError,OSError) as exc:
        raise HTTPException(503,"Strategy database unavailable; apply migrations and check PostgreSQL") from exc
    return StreamingResponse(unpack_stream(packed),media_type="application/json",headers={"Cache-Control":"no-store"})


@router.get("/backtests/{key}/report")
async def get_report(request:Request,key:str):
    packed=await call(service(request).store.artifact(key,"report"))
    return StreamingResponse(unpack_stream(packed),media_type="application/json",
                             headers={"Cache-Control":"no-store"})


@router.get("/backtests/{key}/export/{kind}")
async def export_backtest(request:Request,key:str,kind:str):
    if kind not in ("report","input",*CSV_KINDS):
        raise HTTPException(422,"Unsupported export kind")
    artifact=kind if kind in ("report","input") else "csv:"+kind
    packed=await call(service(request).store.artifact(key,artifact))
    extension="json" if kind in ("report","input") else "csv"
    return StreamingResponse(unpack_stream(packed),
        media_type="application/json" if extension=="json" else "text/csv; charset=utf-8",
        headers={"Content-Disposition":f'attachment; filename="backtest-{kind}.{extension}"',
                 "Cache-Control":"no-store"})


def optimization_job(row):
    # The shared persistence counter represents trials for optimization jobs.
    row=dict(row)
    row["processed_trials"]=row.pop("processed_bars")
    row["total_trials"]=row.pop("total_bars")
    done,total=row["processed_trials"],row["total_trials"]
    elapsed=row["research_elapsed_ms"]
    # Remaining active computation, not a predicted wall-clock finish time.
    row["eta_seconds"]=(round(elapsed*(total-done)/done/1000)
        if row["resumable"] and done and total is not None and total>=done
        and row["status"] in ("running","paused","queued") else None)
    return row


@router.post("/optimizations",status_code=202)
async def start_optimization(request:Request,body:OptimizationRequest):
    return optimization_job(await call(service(request).enqueue_optimization(body)))


@router.get("/optimizations")
async def list_optimizations(request:Request,strategy_id:str|None=None,
                             limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    rows=await call(service(request).store.list_runs(strategy_id,limit,offset,kind="optimization"))
    return [optimization_job(row) for row in rows]


@router.get("/optimizations/{key}")
async def get_optimization(request:Request,key:str):
    return optimization_job(await call(service(request).store.get_run(key,kind="optimization")))


@router.post("/optimizations/{key}/cancel")
async def cancel_optimization(request:Request,key:str):
    return optimization_job(await call(service(request).cancel(key,kind="optimization")))


@router.post("/optimizations/{key}/pause")
async def pause_optimization(request:Request,key:str):
    return optimization_job(await call(service(request).pause(key)))


@router.post("/optimizations/{key}/resume")
async def resume_optimization(request:Request,key:str):
    return optimization_job(await call(service(request).resume(key)))


@router.get("/optimizations/{key}/checkpoint")
async def optimization_checkpoint(request:Request,key:str,limit:int=Query(20,ge=1,le=100),
                                  offset:int=Query(0,ge=0)):
    return await call(service(request).store.recent_trials(key,limit,offset))


@router.get("/optimizations/{key}/report")
async def get_optimization_report(request:Request,key:str):
    packed=await call(service(request).store.artifact(key,"report",job_kind="optimization"))
    return StreamingResponse(unpack_stream(packed),media_type="application/json",
                             headers={"Cache-Control":"no-store"})


@router.get("/optimizations/{key}/export/{kind}")
async def export_optimization(request:Request,key:str,kind:str):
    if kind in ("trials-csv","trials-xlsx"):
        from app.strategies.research_export import research_export
        report=await call(service(request).optimization_result(key))
        data=await asyncio.to_thread(research_export,report,kind)
        extension="csv" if kind=="trials-csv" else "xlsx"
        media="text/csv" if extension=="csv" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(data,media_type=media,headers={
            "Content-Disposition":f'attachment; filename="optimization-trials.{extension}"',"Cache-Control":"no-store"})
    if kind in ("walk-forward","oos-curve","walk-forward-summary"):
        from app.strategies.walk_forward_analytics import analytics_csv
        result=await call(service(request).optimization_result(key))
        wf=result.walk_forward_result
        if wf is None or wf.analytics is None:
            raise HTTPException(409,"Walk-Forward analytics unavailable; run a new research job")
        data=await asyncio.to_thread(analytics_csv,wf,kind)
        return Response(data,media_type="text/csv",headers={
            "Content-Disposition":f'attachment; filename="{kind}.csv"',"Cache-Control":"no-store"})
    if kind not in ("report","input"):
        raise HTTPException(422,"Unsupported optimization export kind")
    packed=await call(service(request).store.artifact(key,kind,job_kind="optimization"))
    return StreamingResponse(unpack_stream(packed),media_type="application/json",
                             headers={"Content-Disposition":f'attachment; filename="optimization-{kind}.json"',
                                      "Cache-Control":"no-store"})


@router.post("/optimizations/{key}/trials/{index}/backtest",status_code=202)
async def backtest_candidate(request:Request,key:str,index:int,segment:Literal["training","holdout"]="training",window:int|None=Query(None,ge=0,le=15)):
    return await call(service(request).enqueue_candidate(key,index,segment,window))


@router.post("/optimizations/{key}/trials/{index}/save",status_code=201)
async def save_candidate(request:Request,key:str,index:int,body:SaveCandidate,window:int|None=Query(None,ge=0,le=15)):
    return await call(service(request).save_candidate(key,index,body.expected_revision,window,body.source_revision))
