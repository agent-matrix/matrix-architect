from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ..authorized import CompileScope
from ..compiler import CompileError, compile_plan

router = APIRouter()


class CompileRequest(BaseModel):
    plan: dict


@router.post("/compile")
def compile_v2(req: CompileRequest, request: Request) -> dict:
    profiles = request.headers.getlist("X-Matrix-Profile")
    try:
        if not profiles:
            return compile_plan(req.plan)
        if profiles != ["hello-v1"]:
            raise HTTPException(status_code=406, detail="unsupported compiler profile")
        scope = getattr(request.state, "compile_scope", None)
        if not isinstance(scope, CompileScope):
            raise HTTPException(status_code=403, detail="authenticated scope required")
        return scope.compile(req.plan)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="plan outside approval") from exc
    except CompileError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
