"""Compile and recheck a scoped graph without extending WorkGraph v1."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from importlib.resources import files

from jsonschema import Draft202012Validator

from .compiler import CompileError, compile_plan


def digest(value: object) -> str:
    """Match the OS digest for JSON input. Reject non-finite numbers."""
    try:
        payload = json.dumps(value, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise CompileError("expected finite JSON") from exc
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


@lru_cache(maxsize=2)
def _schema(name: str) -> Draft202012Validator:
    resource = files("matrix_architect").joinpath("contracts", name + ".schema.json")
    schema = json.loads(resource.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _validate(name: str, record: dict) -> None:
    if not _schema(name).is_valid(record):
        raise CompileError(f"invalid {name} record")


def _checked_plan(plan: dict) -> None:
    _validate("plan-ir-v2", plan)
    for step in plan["steps"]:
        fields = [
            step["step_id"],
            step["objective"],
            step["capability"],
            *step["success_criteria"],
            *step["verifiers"],
            *step.get("allowed_paths", []),
        ]
        if not all(value.strip() for value in fields):
            raise CompileError("empty step, proof or scope")


@dataclass(frozen=True)
class CompileScope:
    """Use a trusted Guardian lookup and binding store scoped to this request."""

    tenant: str
    workspace: str
    version: str
    grant_id: str
    resolve: Callable[[str], dict]
    remember: Callable[[dict], None]
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def _approval(self, plan: dict) -> dict:
        record = self.resolve(self.grant_id)
        try:
            grant = record["grant"]
            expires = datetime.fromisoformat(grant["expires_at"])
            issued = datetime.fromisoformat(record["issued"])
            allowed = grant["allowed_capabilities"]
            caps = {step["capability"] for step in plan["steps"]}
            valid = (
                all(
                    field.strip()
                    for field in (self.tenant, self.workspace, self.version, self.grant_id)
                )
                and record["tenant"] == self.tenant
                and record["workspace"] == self.workspace
                and record["version"] == self.version
                and record["revoked"] is False
                and record["plan_digest"] == digest(plan)
                and grant["grant_id"] == self.grant_id
                and grant["plan_id"] == plan["plan_id"]
                and grant["decision"] in {"allow", "allow_with_limits", "require_sandbox"}
                and issued.utcoffset() is not None
                and expires.utcoffset() is not None
                and issued <= self.clock() < expires
                and isinstance(allowed, list)
                and caps <= set(allowed)
                and not caps.intersection(grant.get("forbidden_capabilities", []))
            )
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise PermissionError("missing or malformed policy binding") from exc
        if not valid:
            raise PermissionError("plan outside current approval")
        return grant

    def _compile(self, plan: dict) -> tuple[dict, dict]:
        _checked_plan(plan)
        grant = self._approval(plan)
        graph = compile_plan(plan)
        _validate("work-graph-v1", graph)
        binding = {
            "tenant_id": self.tenant,
            "workspace_id": self.workspace,
            "policy_ref": self.grant_id,
            "policy_version": self.version,
            "policy_digest": digest(grant),
            "plan_digest": digest(plan),
            "graph_digest": digest(graph),
            "allowed_paths": {
                s["step_id"]: list(s.get("allowed_paths", [])) for s in plan["steps"]
            },
        }
        return graph, binding

    def compile(self, plan: dict) -> dict:
        """Store the permission record before returning a strict wire graph."""
        graph, binding = self._compile(deepcopy(plan))
        self.remember(binding)
        return graph

    def verify(self, plan: dict, graph: dict, binding: dict) -> str:
        """Resolve approval again and recompile immediately before dispatch."""
        _validate("work-graph-v1", graph)
        expected, current = self._compile(deepcopy(plan))
        if digest(graph) != digest(expected) or digest(binding) != digest(current):
            raise CompileError("graph or permissions changed since compilation")
        return current["graph_digest"]
