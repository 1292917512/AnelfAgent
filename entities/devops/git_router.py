"""工作台项目 Git 接口；命令在 FastAPI 同步路由线程池中执行。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, TypeVar

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from . import git_changes, project_git
from .git_changes import CommitFile, Patch, Preview, RestoreResult, RestoreTarget
from .project_git import Commit, GitError, Repository

_T = TypeVar("_T")
_Oid = Annotated[str, Query(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
_Path = Annotated[str, Query(min_length=1, max_length=4096)]


class RestoreRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    target: RestoreTarget
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


def _respond(call: Callable[[], _T]) -> _T:
    try:
        return call()
    except GitError as exc:
        raise HTTPException(exc.status, detail=exc.code) from exc
    except OSError as exc:
        raise HTTPException(409, detail="fileUnavailable") from exc


def git_router(root: Path) -> APIRouter:
    router = APIRouter(prefix="/git")

    @router.get("/status")
    def status() -> Repository:
        return _respond(lambda: project_git.repository(root))

    @router.post("/fetch")
    def fetch() -> Repository:
        return _respond(lambda: project_git.fetch_upstream(root))

    @router.get("/history")
    def history(base: _Oid, tip: _Oid, offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
                limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[Commit]:
        return _respond(lambda: project_git.history(root, base, tip, offset, limit))

    @router.get("/preview")
    def preview(path: _Path) -> Preview:
        return _respond(lambda: git_changes.preview(root, path))

    @router.post("/restore")
    def restore(body: RestoreRequest) -> RestoreResult:
        return _respond(lambda: git_changes.restore(root, body.path, body.target, body.version))

    @router.get("/commit/files")
    def files(oid: _Oid) -> list[CommitFile]:
        return _respond(lambda: git_changes.commit_files(root, oid))

    @router.get("/commit/patch")
    def patch(oid: _Oid, path: _Path) -> Patch:
        return _respond(lambda: git_changes.commit_patch(root, oid, path))

    return router
