"""Fixed-route proxy to the unprivileged project service; no arbitrary URLs."""
import os
import re

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from app.python_projects import CreateProject, PackageAction, NAME
from app.python_project_files import FileWrite, FileAction
from app.project_archive import read_body, MAX_ARCHIVE

router = APIRouter(prefix="/api/python-projects", tags=["python-projects"])


async def forward(method, suffix="", body=None, params=None):
    base = os.environ.get("PYTHON_PROJECTS_URL")
    if not base:
        raise HTTPException(503, "Python project service not configured")
    try:
        async with httpx.AsyncClient(timeout=12 if suffix.endswith("/dependency-tree") else 5, trust_env=False) as client:
            response = await client.request(method, base + "/projects" + suffix,
                                            json=body.model_dump() if body else None, params=params)
        return Response(response.content, status_code=response.status_code, media_type="application/json")
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Python project service unavailable") from exc


def project_path(name):
    if not re.fullmatch(NAME, name):
        raise HTTPException(404, "Project not found")
    return "/" + name


@router.get("")
async def list_projects():
    return await forward("GET")


@router.post("")
async def create_project(body: CreateProject):
    return await forward("POST", body=body)


@router.get("/{name}")
async def get_project(name: str):
    return await forward("GET", project_path(name))


@router.post("/{name}/packages")
async def packages(name: str, body: PackageAction):
    return await forward("POST", project_path(name) + "/packages", body)


@router.get("/{name}/tree")
async def tree(name: str):
    return await forward("GET", project_path(name) + "/tree")


@router.get("/{name}/file")
async def get_file(name: str, path: str):
    return await forward("GET", project_path(name) + "/file", params={"path": path})


@router.put("/{name}/file")
async def save_file(name: str, body: FileWrite):
    return await forward("PUT", project_path(name) + "/file", body)


@router.post("/{name}/files")
async def modify_files(name: str, body: FileAction):
    return await forward("POST", project_path(name) + "/files", body)


@router.get("/{name}/environment")
async def environment(name: str):
    return await forward("GET", project_path(name) + "/environment")


@router.get("/{name}/dependency-tree")
async def dependency_tree(name: str):
    return await forward("GET", project_path(name) + "/dependency-tree")


# Project build control travels via the existing private broker manager socket.
# No Docker Engine access or workspace mounts are added to the backend.
from app.project_snapshot import CheckProject, SnapshotId, ProjectSnapshot, validate_snapshot, strategy_wrapper
from app.strategies.isolated.manager_client import manager_request, ManagerError
from app.strategies.models import PythonDraft
from app.models.market import Timeframe
from fastapi import Request
import asyncio


class ConnectProject(SnapshotId):
    signal_timeframe: Timeframe = Timeframe.M5


async def project_control(request, message):
    try:
        result=await asyncio.to_thread(manager_request,request.app.state.strategy_service.manager_socket,message)
        return result["job"]
    except ManagerError as exc:
        raise HTTPException(exc.status,str(exc)) from exc


@router.post("/{name}/check",status_code=202)
async def check_project(request:Request,name:str,body:CheckProject):
    suffix=project_path(name)
    response=await forward("POST",suffix+"/snapshot",body)
    if response.status_code!=200:
        return response
    try:
        snap=ProjectSnapshot.model_validate_json(response.body)
        validate_snapshot(snap)
    except (ValueError,TypeError,KeyError) as exc:
        raise HTTPException(422,"Invalid project snapshot: "+str(exc)[:300]) from exc
    return await project_control(request,{"op":"project_check","name":name,"snapshot":snap.model_dump()})


@router.get("/{name}/checks")
async def checks(request:Request,name:str):
    project_path(name)
    return await project_control(request,{"op":"project_status","name":name})


@router.post("/{name}/test",status_code=202)
async def test_project(request:Request,name:str,body:SnapshotId):
    project_path(name)
    return await project_control(request,{"op":"project_test","name":name,"snapshot":body.snapshot})


@router.post("/{name}/connect",status_code=201)
async def connect_project(request:Request,name:str,body:ConnectProject):
    project_path(name)
    record=await project_control(request,{"op":"project_approve","name":name,"snapshot":body.snapshot})
    draft=PythonDraft(kind="python",name=name+" · "+body.snapshot[:8],
                      description=f"Published Python {record['python']} project snapshot {body.snapshot}",
                      source=strategy_wrapper(record["module"],record["class_name"]),
                      environment_image=record["image_id"],signal_timeframe=body.signal_timeframe,engine=record.get("engine","sdk"),
                      project_snapshot=body.snapshot,project_module=record["module"],project_class=record["class_name"])
    return await request.app.state.strategy_service.store.create(draft)

@router.get("/{name}/archive")
async def archive_export(name: str):
    suffix = project_path(name)
    base = os.environ.get("PYTHON_PROJECTS_URL")
    if not base:
        raise HTTPException(503, "Python project service not configured")
    try:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            response = await client.get(base + "/projects" + suffix + "/archive")
        if response.status_code != 200:
            return Response(response.content, status_code=response.status_code, media_type="application/json")
        if len(response.content) > MAX_ARCHIVE or response.headers.get("content-type") != "application/zip":
            raise HTTPException(502, "Invalid archive response")
        return Response(response.content, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Python project service unavailable") from exc


@router.post("/import")
async def archive_import(request: Request):
    raw = await read_body(request)
    base = os.environ.get("PYTHON_PROJECTS_URL")
    if not base:
        raise HTTPException(503, "Python project service not configured")
    try:
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            response = await client.post(base + "/projects/import", content=raw,
                                         headers={"Content-Type": "application/zip"})
        return Response(response.content, status_code=response.status_code, media_type="application/json")
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Python project service unavailable") from exc
