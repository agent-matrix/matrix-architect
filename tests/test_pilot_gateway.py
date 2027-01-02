"""The opt-in loopback gateway for the authorized hello compile."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from matrix_architect.api.pilot_gateway import install, settings
from matrix_architect.api.routes_compile import router
from matrix_architect.authorized import digest
from matrix_architect.compiler import compile_plan

TOKEN = "t" * 40
GRANT = "pg_" + "a" * 32
PROFILE = {"X-Matrix-Profile": "hello-v1"}
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Matrix-Policy-Grant": GRANT, **PROFILE}
PLAN = {
    "schema_version": "2.0",
    "plan_id": "p1",
    "goal": "Check hello",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "objective": "Invoke hello with {}",
            "capability": "mcp.hello.read",
            "risk": "low",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}


def env(tmp_path):
    return {
        "MATRIX_PILOT_TOKEN": TOKEN,
        "MATRIX_PILOT_DB": str(tmp_path / "compile.db"),
        "MATRIX_PILOT_TENANT": "tenant",
        "MATRIX_PILOT_WORKSPACE": "work",
        "MATRIX_PILOT_POLICY_VERSION": "v1",
        "MATRIX_PILOT_GUARDIAN_URL": "http://127.0.0.1:9",
    }


def record(**changes):
    now = datetime.now(UTC)
    grant = {
        "grant_id": GRANT,
        "plan_id": "p1",
        "decision": "require_sandbox",
        "allowed_capabilities": ["mcp.hello.read"],
        "expires_at": (now + timedelta(seconds=60)).isoformat(),
    }
    base = {
        "grant": grant,
        "issued": now.isoformat(),
        "plan_digest": digest(PLAN),
        "tenant": "tenant",
        "workspace": "work",
        "version": "v1",
        "revoked": False,
    }
    return dict(base, **changes)


def client_for(values, ledger=None, host="127.0.0.1"):
    app = FastAPI()
    app.include_router(router, prefix="/v2")
    active = install(app, values, resolve=None if ledger is None else ledger.__getitem__)
    return TestClient(app, client=(host, 50000)), active


def test_off_by_default():
    client, active = client_for({})
    assert active is False
    assert client.post("/v2/compile", json={"plan": PLAN}).json() == compile_plan(PLAN)
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=PROFILE).status_code == 403
    assert client.get("/v2/pilot/binding", headers=AUTH).status_code == 404


def test_settings_fail_loudly(tmp_path):
    with pytest.raises(RuntimeError):
        settings({"MATRIX_PILOT_TOKEN": "short"})
    values = env(tmp_path)
    del values["MATRIX_PILOT_GUARDIAN_URL"]
    with pytest.raises(RuntimeError):
        settings(values)


def test_requires_token_loopback_and_grant(tmp_path):
    client, active = client_for(env(tmp_path), {GRANT: record()})
    assert active is True
    assert client.post("/v2/compile", json={"plan": PLAN}).status_code == 200  # legacy
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=PROFILE).status_code == 401
    wrong = dict(AUTH, Authorization="Bearer " + "x" * 40)
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=wrong).status_code == 401
    no_grant = {k: v for k, v in AUTH.items() if k != "X-Matrix-Policy-Grant"}
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=no_grant).status_code == 400
    odd = dict(AUTH, **{"X-Matrix-Policy-Grant": "pg_../other"})
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=odd).status_code == 400
    remote, _ = client_for(env(tmp_path), {GRANT: record()}, host="10.0.0.9")
    assert remote.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).status_code == 401


def test_compile_remembers_and_verifies(tmp_path):
    ledger = {GRANT: record()}
    client, _ = client_for(env(tmp_path), ledger)
    graph = client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).json()
    assert graph == compile_plan(PLAN)
    stored = client.get("/v2/pilot/binding", headers=AUTH).json()
    assert stored["graph_digest"] == digest(graph)
    assert stored["policy_ref"] == GRANT
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).json() == graph  # replay
    body = {"plan": PLAN, "graph": graph}
    assert client.post("/v2/pilot/verify", json=body, headers=AUTH).json() == {
        "graph_digest": digest(graph)
    }
    tampered = dict(graph, goal="other")
    body = {"plan": PLAN, "graph": tampered}
    assert client.post("/v2/pilot/verify", json=body, headers=AUTH).status_code == 409
    # A revoked grant stops both verification and a fresh compile.
    ledger[GRANT] = record(revoked=True)
    body = {"plan": PLAN, "graph": graph}
    assert client.post("/v2/pilot/verify", json=body, headers=AUTH).status_code == 403
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).status_code == 403


def test_refuses_other_scope_plan_or_unreachable_guardian(tmp_path):
    client, _ = client_for(env(tmp_path), {GRANT: record(tenant="other")})
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).status_code == 403
    client, _ = client_for(env(tmp_path), {GRANT: record(plan_digest="sha256:0")})
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).status_code == 403
    # No resolver override: Guardian is unreachable, so nothing is approved.
    client, _ = client_for(env(tmp_path))
    assert client.post("/v2/compile", json={"plan": PLAN}, headers=AUTH).status_code == 403
    assert client.get("/v2/pilot/binding", headers=AUTH).status_code == 404
