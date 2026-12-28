"""Fixed-route proxy to the unprivileged project service; no arbitrary URLs."""
import os
import re

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from app.python_projects import CreateProject, PackageAction, NAME
from app.python_project_files import FileWrite, FileAction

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
