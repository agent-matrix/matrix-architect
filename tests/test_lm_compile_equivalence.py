"""Regression checks for deterministic, scoped compilation."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from matrix_architect.api.routes_compile import router
from matrix_architect.authorized import CompileScope, digest
from matrix_architect.compiler import CompileError, compile_plan

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
PLAN = {
    "plan_id": "p1",
    "schema_version": "2.0",
    "goal": "Check hello offline",
    "strategy": "one isolated tool call",
    "uncertainty": 0,
    "steps": [
        {
            "step_id": "s1",
            "objective": "Invoke hello with {}",
            "depends_on": [],
            "capability": "mcp.hello.read",
            "risk": "low",
            "success_criteria": ["Exact text Hello, stdio World!"],
            "verifiers": ["isolated-stdio-oracle"],
        }
    ],
}


def test_cycles_cannot_compile():
    plan = deepcopy(PLAN)
    plan["steps"][0]["depends_on"] = ["s1"]
    with pytest.raises(CompileError):
        compile_plan(plan)


def scope_for(plan, records):
    record = {
        "tenant": "tenant",
        "workspace": "workspace",
        "version": "v1",
        "revoked": False,
        "issued": NOW.isoformat(),
        "plan_digest": digest(plan),
        "grant": {
            "grant_id": "g1",
            "plan_id": "p1",
            "decision": "require_sandbox",
            "allowed_capabilities": ["mcp.hello.read"],
            "expires_at": (NOW + timedelta(seconds=60)).isoformat(),
        },
    }
    return CompileScope(
        "tenant",
        "workspace",
        "v1",
        "g1",
        Mock(return_value=record),
        records.append,
        Mock(return_value=NOW),
    )


def test_compile_is_stable_and_ready_ties_use_declaration_order():
    plan = deepcopy(PLAN)
    template = plan["steps"][0]
    plan["steps"] = [
        dict(template, step_id=s, depends_on=d, rollback="discard")
        for s, d in [("third", ["first"]), ("first", []), ("second", [])]
    ]
    records = []
    scope = scope_for(plan, records)
    graph = scope.compile(plan)
    assert graph == scope.compile(deepcopy(plan))
    assert records[0] == records[1]
    assert [n["node_id"] for n in graph["nodes"]] == ["first", "third", "second"]
    assert graph["nodes"][1]["depends_on"] == ["first"]
    assert graph["nodes"][1]["rollback"] == "discard"
    assert scope.verify(plan, graph, records[0]) == digest(graph)


@pytest.mark.parametrize(
    "change",
    [
        {"step_id": " "},
        {"depends_on": ["unknown"]},
        {"success_criteria": [""]},
        {"verifiers": [" "]},
        {"verifiers": []},
        {"unexpected": False},
        {"risk": "unsafe"},
        {"allowed_paths": [""]},
    ],
)
def test_bad_plan_fails_before_binding_is_saved(change):
    plan = deepcopy(PLAN)
    plan["steps"][0].update(change)
    records = []
    with pytest.raises(CompileError):
        scope_for(plan, records).compile(plan)
    assert not records


@pytest.mark.parametrize("change", [{"allowed_paths": ["src/"]}, {"verifiers": ["different"]}])
def test_same_graph_id_cannot_reuse_permission(change):
    records = []
    scope = scope_for(PLAN, records)
    before = scope.compile(PLAN)
    updated = deepcopy(PLAN)
    updated["steps"][0].update(change)
    with pytest.raises(PermissionError):
        scope.compile(updated)
    new_scope = scope_for(updated, records)
    after = new_scope.compile(updated)
    assert before["graph_id"] == after["graph_id"]
    assert records[0] != records[1]
    assert records[1]["allowed_paths"]["s1"] == change.get("allowed_paths", [])
    with pytest.raises(CompileError):
        new_scope.verify(updated, after, records[0])


@pytest.mark.parametrize(
    "field", ["objective", "proof", "risk", "rollback", "depends_on", "capability", "extra", "gate"]
)
def test_worker_rechecks_semantics_before_scheduling(field):
    records = []
    scope = scope_for(PLAN, records)
    graph = scope.compile(PLAN)
    node = graph["nodes"][0]
    if field == "extra":
        graph["nodes"].append(dict(node, node_id="extra"))
    elif field == "proof":
        node["proof"]["verifiers"] = ["self"]
    elif field == "gate":
        graph["execution_policy"]["verification_required"] = False
    else:
        node[field] = {"risk": "high", "depends_on": ["self"]}.get(field, "changed")
    with pytest.raises(CompileError):
        scope.verify(PLAN, graph, records[0])


def test_duplicates_cycles_nonfinite_and_missing_grant():
    for deps in ([], ["s1", "s1"], ["s2"]):
        plan = deepcopy(PLAN)
        step = plan["steps"][0]
        if not deps:
            plan["steps"].append(deepcopy(step))
        else:
            plan["steps"].append(dict(step, step_id="s2", depends_on=deps))
        with pytest.raises(CompileError):
            scope_for(plan, []).compile(plan)
    with pytest.raises(CompileError):
        digest({"estimate": float("inf")})
    scope = scope_for(PLAN, [])
    scope.resolve.return_value = {}
    with pytest.raises(PermissionError):
        scope.compile(PLAN)


@pytest.mark.parametrize(
    "change", [{"revoked": True}, {"workspace": "else"}, {"tenant": "else"}, {"version": "old"}]
)
def test_revocation_or_scope_change_after_compile(change):
    records = []
    scope = scope_for(PLAN, records)
    graph = scope.compile(PLAN)
    scope.resolve.return_value.update(change)
    with pytest.raises(PermissionError):
        scope.verify(PLAN, graph, records[0])


def test_expiry_and_forbidden():
    scope = scope_for(PLAN, [])
    scope.clock.return_value += timedelta(seconds=60)
    with pytest.raises(PermissionError):
        scope.compile(PLAN)
    scope = scope_for(PLAN, [])
    scope.resolve.return_value["grant"]["forbidden_capabilities"] = ["mcp.hello.read"]
    with pytest.raises(PermissionError):
        scope.compile(PLAN)


def test_http_requires_trusted_scope():
    app = FastAPI()
    app.include_router(router, prefix="/v2")
    client = TestClient(app)
    assert client.post("/v2/compile", json={"plan": PLAN}).json() == compile_plan(PLAN)
    assert (
        client.post(
            "/v2/compile", json={"plan": PLAN}, headers={"X-Matrix-Profile": "hello-v1"}
        ).status_code
        == 403
    )


def test_os_transport_guardian_and_driver_projection(tmp_path):
    pytest.importorskip("matrix_os")
    pytest.importorskip("guardian")
    from guardian.grant_binding import GrantAuthority
    from matrix_os.adapters import HttpArchitect, HttpHiveDriver
    from matrix_os.util import digest as os_digest

    authority = GrantAuthority(
        tmp_path / "guardian.db",
        "tenant",
        "workspace",
        "v1",
        Mock(return_value=False),
        Mock(return_value=True),
        Mock(return_value=NOW),
        require_review=False,
    )
    grant = authority.evaluate(PLAN)
    records = []
    scope = CompileScope(
        "tenant",
        "workspace",
        "v1",
        grant["grant_id"],
        authority.inspect,
        records.append,
        authority.clock,
    )
    app = FastAPI()

    @app.middleware("http")
    async def trusted(request, call_next):
        request.state.compile_scope = scope
        return await call_next(request)

    app.include_router(router, prefix="/v2")
    client = TestClient(app, headers={"X-Matrix-Profile": "hello-v1"})

    def send(url, payload, **_kwargs):
        response = client.post(url, json=payload)
        response.raise_for_status()
        return response.json()

    with patch("matrix_os.adapters.http.post_json", side_effect=send):
        graph = HttpArchitect("arch", "http://testserver").compile(PLAN)
    assert records[0]["plan_digest"] == os_digest(PLAN)
    assert graph["nodes"][0]["proof"]["verifiers"] == PLAN["steps"][0]["verifiers"]
    assert graph["nodes"][0]["rollback"] is None
    with patch("matrix_os.adapters.http.post_json") as post:
        HttpHiveDriver("driver", "http://driver.invalid").submit(
            work_graph=graph, policy_grant=grant, budget_grant={"grant_id": "b1", "max_mxu": 1}
        )
    forwarded = post.call_args.args[1]["work_graph"]
    assert scope.verify(PLAN, forwarded, records[0]) == os_digest(graph)
    authority.revoke(grant["grant_id"])
    with pytest.raises(PermissionError):
        scope.verify(PLAN, forwarded, records[0])
