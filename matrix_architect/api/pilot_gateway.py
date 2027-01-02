"""Opt-in loopback gateway for the hello-v1 authorized compile.

Nothing here is active unless ``MATRIX_PILOT_TOKEN`` is set. The policy record
is always read from Guardian's authenticated audit route. A caller supplies
only the grant ID as a lookup key. Bindings are kept in a private SQLite file.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..authorized import CompileScope, digest
from ..compiler import CompileError

PROFILE = "hello-v1"
LOOPBACK = frozenset({"127.0.0.1", "::1"})
PREFIX = "/v2/pilot/"
COMPILE = "/v2/compile"
GRANT = re.compile(r"pg_[0-9a-f]{32}")
NAMES = (
    "MATRIX_PILOT_DB",
    "MATRIX_PILOT_TENANT",
    "MATRIX_PILOT_WORKSPACE",
    "MATRIX_PILOT_POLICY_VERSION",
    "MATRIX_PILOT_GUARDIAN_URL",
)


class Bindings:
    """Durable permission records. Exact replays are accepted, changes are refused."""

    def __init__(self, path: Path, scope: tuple[str, str, str]):
        self.path, self.scope = path, scope
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS compile_bindings(
                tenant TEXT, workspace TEXT, version TEXT, grant_id TEXT, data TEXT NOT NULL,
                PRIMARY KEY (tenant, workspace, version, grant_id))"""
            )

    def remember(self, binding: dict) -> None:
        key = (*self.scope, binding["policy_ref"])
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT data FROM compile_bindings WHERE tenant=? AND workspace=? AND version=?"
                " AND grant_id=?",
                key,
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO compile_bindings VALUES (?,?,?,?,?)", (*key, json.dumps(binding))
                )
            elif digest(json.loads(row[0])) != digest(binding):
                raise PermissionError("binding already recorded with other permissions")

    def read(self, grant_id: str) -> dict:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            row = db.execute(
                "SELECT data FROM compile_bindings WHERE tenant=? AND workspace=? AND version=?"
                " AND grant_id=?",
                (*self.scope, grant_id),
            ).fetchone()
        if row is None:
            raise PermissionError("no binding for this grant")
        return json.loads(row[0])


def guardian_reader(base: str, token: str):
    """Read one grant record from Guardian. Any failure means no approval."""

    def resolve(grant_id: str) -> dict:
        request = urllib.request.Request(
            f"{base.rstrip('/')}/v1/pilot/grants/{grant_id}",
            headers={"Authorization": f"Bearer {token}", "X-Matrix-Profile": PROFILE},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                record = json.loads(response.read(65536))
        except (OSError, ValueError) as exc:
            raise PermissionError("policy record unavailable") from exc
        if not isinstance(record, dict):
            raise PermissionError("policy record unavailable")
        return record

    return resolve


def settings(env=None):
    """Return the gateway settings, or None when the pilot is off."""
    env = dict(os.environ if env is None else env)
    token = env.get("MATRIX_PILOT_TOKEN", "")
    if not token:
        return None
    if len(token) < 32:
        raise RuntimeError("MATRIX_PILOT_TOKEN must have at least 32 characters")
    values = {}
    for name in NAMES:
        values[name] = env.get(name, "").strip()
        if not values[name]:
            raise RuntimeError(f"{name} is required when MATRIX_PILOT_TOKEN is set")
    values["token"] = token
    values["guardian_token"] = env.get("MATRIX_PILOT_GUARDIAN_TOKEN", token)
    return values


class VerifyRequest(BaseModel):
    plan: dict
    graph: dict


def _scope(request: Request) -> CompileScope:
    scope = getattr(request.state, "compile_scope", None)
    if not isinstance(scope, CompileScope):
        raise HTTPException(status_code=403, detail="authenticated scope required")
    return scope


router = APIRouter(prefix=PREFIX.rstrip("/"), tags=["pilot"])


@router.get("/binding")
def binding(request: Request) -> dict:
    """Return the recorded permissions for the grant named by the caller."""
    try:
        return request.state.compile_bindings.read(_scope(request).grant_id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="no binding") from exc


@router.post("/verify")
def verify(body: VerifyRequest, request: Request) -> dict:
    """Resolve approval again and recompile immediately before dispatch."""
    scope = _scope(request)
    try:
        stored = request.state.compile_bindings.read(scope.grant_id)
        return {"graph_digest": scope.verify(body.plan, body.graph, stored)}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="plan outside approval") from exc
    except (CompileError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="graph or permissions changed") from exc


def install(app: FastAPI, env=None, resolve=None) -> bool:
    """Attach the gateway when configured. Return whether it is active."""
    values = settings(env)
    if values is None:
        return False
    scope = (
        values["MATRIX_PILOT_TENANT"],
        values["MATRIX_PILOT_WORKSPACE"],
        values["MATRIX_PILOT_POLICY_VERSION"],
    )
    bindings = Bindings(Path(values["MATRIX_PILOT_DB"]), scope)
    resolve = resolve or guardian_reader(
        values["MATRIX_PILOT_GUARDIAN_URL"], values["guardian_token"]
    )
    token = values["token"]

    @app.middleware("http")
    async def trusted(request: Request, call_next):
        path = request.url.path
        pilot = path.startswith(PREFIX)
        profiles = request.headers.getlist("X-Matrix-Profile")
        if pilot or (path == COMPILE and profiles):
            supplied = request.headers.get("Authorization", "")
            client = request.client.host if request.client else ""
            if client not in LOOPBACK or not hmac.compare_digest(
                supplied.encode(), f"Bearer {token}".encode()
            ):
                return JSONResponse({"detail": "pilot authentication required"}, status_code=401)
            if profiles != [PROFILE]:
                return JSONResponse({"detail": "unsupported compiler profile"}, status_code=406)
            grants = request.headers.getlist("X-Matrix-Policy-Grant")
            if len(grants) != 1 or not GRANT.fullmatch(grants[0]):
                return JSONResponse({"detail": "policy grant required"}, status_code=400)
            request.state.compile_bindings = bindings
            request.state.compile_scope = CompileScope(
                *scope, grants[0], resolve, bindings.remember
            )
        return await call_next(request)

    app.include_router(router)
    return True
